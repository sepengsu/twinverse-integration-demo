"""세 기관 모두 A2A/Kafka로 호출합니다. SKKU는 배포 패키지의 실행기를 사용합니다."""

import asyncio
import contextlib
import os
import unittest
import uuid
from unittest.mock import patch

import httpx
from pydantic import SecretStr
from aiokafka.admin import AIOKafkaAdminClient, NewTopic

from agent_shared.config import load_config
from agent_shared.kafka_contracts import KafkaRequestEnvelope
from agent_shared.kafka_link import KafkaLink
from agent_shared.kafka_worker import start_worker
from skku.app import build_handler
from skku.runtime.kafka_link import KafkaLink as SkkuLink
from skku.runtime.kafka_worker import start_worker as start_skku
from super_agent.supervisor.app import create_supervisor_app
from tests.site_support import contract_handler, free_port, serve, until
from tests.test_path_execution import SMALL, visit
from tools import cau_connector


@contextlib.asynccontextmanager
async def mixed_site(broker="", *, process=None, cau_ask=None, llm=None, unist=None, receiver=None, token="", quiet=None, supervisor_mode="autonomous"):
    """실제 브로커가 없으면 KafkaLink의 바이트 전송만 메모리에서 대체합니다."""
    config = load_config("config/unist_visit.yaml", "site.env.example", site_mode="aws")
    config.kafka.bootstrap_servers = broker or "test.invalid:9092"
    config.llm = type(config.llm).model_validate(llm or {})
    config.unist = type(config.unist).model_validate(unist or {})
    config.kafka.unist_token = SecretStr(token)
    if quiet:
        config.kafka.idle_reply_timeout_seconds = quiet
    config.supervisor.mode = supervisor_mode
    config.supervisor.record_dir = None
    config.supervisor.port = free_port()
    roles = ("cau_process", "skku_robot", "unist_task")
    receivers = {}
    connector = None

    class Producer:
        async def send_and_wait(self, topic, body, *, key):
            receivers[topic](body)

    async def start(link):
        receivers[link.topic] = link.receive
        link._ready.set()

    async def send(link, topic, key, body):
        if topic != config.kafka.reply_topic:
            message = KafkaRequestEnvelope.model_validate_json(body)
            assert message.global_task_id == key
        if connector and topic == cau_connector.REQUEST:
            return await connector.receive(body)
        receivers[topic](body)

    async with contextlib.AsyncExitStack() as stack:
        if broker:
            prefix = f"a2a.test-{uuid.uuid4().hex[:10]}"
            config.kafka.reply_topic = prefix + ".supervisor.reply"
            topics = [config.kafka.reply_topic]
            for role in roles:
                config.agents[role].kafka_request_topic = f"{prefix}.{role}.request"
                topics.append(config.agents[role].kafka_request_topic)
            admin = AIOKafkaAdminClient(**config.kafka.client_options())
            await admin.start()
            stack.push_async_callback(admin.close)
            await admin.create_topics([NewTopic(t, num_partitions=1, replication_factor=1) for t in topics])
            # Windows에서 실행 중인 Kafka가 열린 로그 파일을 삭제하다 종료될 수 있습니다.
            # 폐기할 로컬 테스트 브로커인 경우에만 디렉터리 정리를 종료 후로 미룹니다.
            disposable = os.getenv("KAFKA_TEST_DISPOSABLE") == "1" and broker.startswith("127.0.0.1:") and "," not in broker
            if not disposable:
                stack.push_async_callback(admin.delete_topics, topics)
        else:
            for link in (KafkaLink, SkkuLink):
                stack.enter_context(patch.object(link, "start", start))
                stack.enter_context(patch.object(link, "send", send))

        for role in roles:
            if role == "cau_process" and cau_ask is not None and not broker:
                connector = cau_connector.Worker(Producer(), cau_connector.Planner(cau_ask, None))
                stack.push_async_callback(connector.close)
                continue
            agent = config.require_agent(role)
            if role == "unist_task" and receiver:
                receiver.reply_topic = config.kafka.reply_topic
                topic = agent.request_topic(role)
                if broker:
                    ready = asyncio.Event()
                    service = asyncio.create_task(receiver.serve(broker, topic, ready))

                    async def stop_receiver():
                        service.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await service

                    stack.push_async_callback(stop_receiver)
                    await asyncio.wait_for(ready.wait(), timeout=30)
                else:
                    async def answer(topic, raw):
                        receivers[topic](raw)

                    receivers[topic] = lambda raw: asyncio.create_task(receiver.receive(raw, answer))
                continue
            if role == "skku_robot":
                handler, card, health = build_handler(agent)
                launch = start_skku
            else:
                card, handler = contract_handler(agent, process)
                health = lambda: {"status": "ok"}
                launch = start_worker
            stack.push_async_callback(handler.aclose)
            worker = await launch(role, agent, config.kafka, handler, card, health)
            stack.push_async_callback(worker.close)
            await until(lambda: worker.link.connected, timeout=30)
        app = create_supervisor_app(config)
        await stack.enter_async_context(serve(app, config.supervisor.port))
        await until(lambda: app.state.dashboard.hub.link.connected, timeout=30)
        client = await stack.enter_async_context(httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{config.supervisor.port}", timeout=45, trust_env=False,
        ))
        yield client


class CauConnectorTests(unittest.IsolatedAsyncioTestCase):
    def test_prompt_forwards_only_the_original_goal(self):
        goal = "  너비 3mm 깊이 0.1mm 슬롯입니다.\n가능한 머신이 있을까요?  "
        constraints = {
            "goal": goal, "operation": "slot_milling", "objective": "정밀도", "reset_constraints": True,
            "max_ra_um": 0.7, "equipment_limits": {"max_spindle_rpm": 18000, "max_feed_mm_min": 600},
        }
        for follow_up in (False, True):
            payload = {"part_id": "판재", "material": "AL6061", "constraints": {**constraints, "follow_up": follow_up}}
            self.assertEqual(cau_connector.prompt(payload), goal)

    def test_prompt_never_invents_a_goal_and_still_checks_limits(self):
        for constraints in ({}, {"goal": " \n"}, {"goal": 42}, {"goal": "질문", "equipment_limits": {"max_feed_mm_min": -1}}):
            with self.subTest(constraints=constraints), self.assertRaises(cau_connector.InvalidRequest):
                cau_connector.prompt({"constraints": constraints})

    async def test_embedded_worker_reuses_the_app_session(self):
        supervisor = object()
        requests = []

        async def run_agent(data, app):
            self.assertIs(app, supervisor)
            requests.append(data)
            return {"content": "공구 지름을 알려 주세요." if len(requests) == 1 else "확인했습니다."}

        async def listen(opts, planner):
            self.assertEqual(opts["bootstrap_servers"], "test.invalid:9092")
            self.assertEqual(await planner.invoke("chat1", "조건 추천"), "공구 지름을 알려 주세요.")
            self.assertEqual(await planner.invoke("chat1", "6 mm"), "확인했습니다.")
            raise asyncio.CancelledError

        # 예전 환경 변수가 남아 있어도 CAU 앱이 넘긴 함수를 사용합니다.
        env = {"KAFKA_BOOTSTRAP_SERVERS": "test.invalid:9092", "CAU_ENTRYPOINT": "unused_module:ask"}
        with patch.dict(os.environ, env, clear=True), patch.object(cau_connector, "listen", listen):
            with self.assertRaises(asyncio.CancelledError):
                await cau_connector.serve_run_agent(run_agent, supervisor)
        self.assertEqual(requests, [
            {"session_id": "chat1", "message": "조건 추천"},
            {"session_id": "chat1", "message": "6 mm"},
        ])

    async def test_serve_kafka_rejects_wrong_callback_before_connecting(self):
        with patch.object(cau_connector, "listen") as listen:
            with self.assertRaisesRegex(TypeError, "thread_id"):
                await cau_connector.serve_kafka(lambda message: message)
            listen.assert_not_called()


class KafkaTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_workflow(self):
        async with mixed_site() as client:
            await self.verify_workflow(client)

    @unittest.skipUnless(os.getenv("KAFKA_TEST_BOOTSTRAP"), "테스트용 Kafka 브로커가 필요합니다.")
    async def test_real_broker(self):
        async with mixed_site(os.environ["KAFKA_TEST_BOOTSTRAP"]) as client:
            await self.verify_workflow(client)

    async def verify_workflow(self, client):
        rows = (await client.get("/dashboard/api/agents")).json()["agents"]
        self.assertTrue(all(row["status"] == "online" for row in rows), rows)
        result = (await client.post("/workflow", json=visit("TASK-K", input=SMALL))).raise_for_status().json()
        self.assertEqual(result["status"], "completed", result["errors"])
        artifacts = result["artifacts"]
        self.assertEqual(artifacts["machining_conditions"]["feed_rate_mm_min"], 600)
        self.assertEqual(artifacts["task_result"]["path_id"], artifacts["surface_path"]["path_id"])
        events = (await client.get("/dashboard/api/snapshot")).json()["events"]
        requests = [e["data"]["body"] for e in events if e["kind"] == "kafka_request"]
        replies = [e["data"]["body"] for e in events if e["kind"] == "kafka_reply"]
        self.assertEqual([m["target_agent"] for m in requests], ["cau_process", "skku_robot", "unist_task"])
        self.assertEqual({m["global_task_id"] for m in requests + replies}, {"TASK-K"})
        for req in requests:
            self.assertIn("message", req["task"])
            self.assertTrue(any(r["correlation_id"] == req["correlation_id"] and
                                r["source_agent"] == req["target_agent"] for r in replies))
        self.assertFalse(any(e["kind"] == "http_request" for e in events))

    async def test_question_stops_chained_workflows_before_skku(self):
        messages = []

        def ask(*, thread_id, message):
            messages.append(message)
            return {"answer": "재질은요?", "result": None}

        async with mixed_site(cau_ask=ask) as client:
            for mode in ("process_then_robot", "process_path_execution"):
                body = visit("Q-" + mode, workflow_mode=mode)
                state = (await client.post("/workflow", json=body)).raise_for_status().json()
                self.assertEqual(state["status"], "input_required", state)
                self.assertEqual(messages[-1], body["goal"])
                self.assertEqual(set(state["artifacts"]), {"process_plan"})
                self.assertTrue(state["artifacts"]["process_plan"]["cau_report"]["metadata"]["needs_input"])
            events = (await client.get("/dashboard/api/snapshot")).json()["events"]
            self.assertEqual([e["target"] for e in events if e["kind"] == "delegation_started"], ["cau_process"] * 2)

    async def test_question_keeps_the_same_scenario_step(self):
        calls = []

        def ask(*, thread_id, message):
            calls.append((thread_id, message))
            if len(calls) == 1:
                return {"answer": "재질은 무엇인가요?", "result": None}
            return {"answer": "조건을 확인했습니다.", "result": {"spindle_speed_rpm": 4500, "feed_rate_mm_min": 420}}

        async with mixed_site(supervisor_mode="scenario", cau_ask=ask) as client:
            session = (await client.post("/client/api/sessions")).json()
            url = "/client/api/sessions/" + session["id"]
            inputs = ["  조건 추천\n부탁해요  ", " AL6061\n", "조정", "확정"]
            for i, text in enumerate(inputs):
                reply = await client.post(url, json={"revision": i, "text": text})
                self.assertEqual(reply.status_code, 202, reply.text)
                async with asyncio.timeout(20):
                    while (session := (await client.get(url)).json())["busy"]:
                        await asyncio.sleep(.02)
                self.assertEqual(session["completed"], i, session["turns"][-1])
            self.assertTrue(session["turns"][0]["needs_input"])
            self.assertEqual([turn["step"] for turn in session["turns"]], [1, 1, 2, 3])
            self.assertEqual([message for _, message in calls], inputs)
            self.assertEqual([turn["text"] for turn in session["turns"]], inputs)
            self.assertEqual({thread for thread, _ in calls}, {session["id"]})

    async def test_client_six_calls(self):
        async with mixed_site(supervisor_mode="scenario") as client:
            session = (await client.post("/client/api/sessions")).json()
            url = "/client/api/sessions/" + session["id"]
            for i in range(6):
                reply = await client.post(url, json={"revision": i, "text": f"입력 {i + 1}"})
                self.assertEqual(reply.status_code, 202, reply.text)
                async with asyncio.timeout(20):
                    while (session := (await client.get(url)).json())["busy"]:
                        await asyncio.sleep(.02)
                self.assertEqual(session["completed"], i + 1, session["turns"][-1])
            events = (await client.get("/dashboard/api/snapshot")).json()["events"]
            self.assertEqual([e["target"] for e in events if e["kind"] == "delegation_started"],
                             ["cau_process"] * 3 + ["skku_robot"] * 2 + ["unist_task"])
            self.assertEqual(sum(e["kind"] == "kafka_request" for e in events), 6)
