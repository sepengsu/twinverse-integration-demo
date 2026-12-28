"""실제 Kafka로 주고받는 시험. KAFKA_TEST_BOOTSTRAP(예: 127.0.0.1:29092)이 있을 때만 돕니다."""

from __future__ import annotations

import asyncio
import json
import os
import unittest
import uuid
from typing import Any
from unittest.mock import patch

from aiokafka import AIOKafkaConsumer

from agent_shared.config import KafkaTransportConfig
from agent_shared.kafka_contracts import KafkaRequestEnvelope
from super_agent.site.run import topics_ready
from super_agent.supervisor.a2a_client import A2AClientError
from super_agent.supervisor.kafka_a2a_client import KafkaA2AClient, KafkaRequestReply
from tests.test_gcode import gcode_site, make
from tests.site_support import endpoint, free_port, never, payload, unist_agent, unist_site, until
from tests.test_path_execution import SMALL, visit, whole_site
from tests.test_work import Desk


BOOTSTRAP = os.environ.get("KAFKA_TEST_BOOTSTRAP", "")


@unittest.skipUnless(BOOTSTRAP, "KAFKA_TEST_BOOTSTRAP이 없습니다.")
class KafkaTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.prefix = f"a2a.test-{uuid.uuid4().hex[:10]}"
        self.kafka = KafkaTransportConfig(bootstrap_servers=BOOTSTRAP, reply_topic=f"{self.prefix}.supervisor.reply", first_reply_timeout_seconds=15)
        self.topic = f"{self.prefix}.unist_task.request"
        names = [self.kafka.reply_topic, *(f"{self.prefix}.{name}.request" for name in ("cau_process", "skku_robot", "unist_task"))]
        with patch("builtins.input", return_value="y"):
            self.assertTrue(await topics_ready(self.kafka, names))

    async def test_gcode_agents_talk_only_over_kafka(self) -> None:
        async with gcode_site(topics=self.prefix, kafka={"bootstrap_servers": BOOTSTRAP, "first_reply_timeout_seconds": 15}) as client:
            for _ in range(100):  # 두 기관이 Kafka에 붙을 때까지 기다립니다.
                rows = (await client.get("/dashboard/api/agents")).json()["agents"]
                if all(row["status"] == "online" for row in rows):
                    break
                await asyncio.sleep(.2)
            body = await make(client, {"lift_mm": 0})
            events = (await client.get("/dashboard/api/snapshot")).json()["events"]
        self.assertEqual(body["status"], "completed", body["errors"])
        self.assertTrue(body["artifacts"]["surface_path"]["gcode"].startswith("%"))
        sent = [(event["kind"], event["source"], event["target"]) for event in events if event["kind"].startswith(("kafka_", "http_"))]
        self.assertEqual(sent, [("kafka_request", "supervisor", "cau_process"), ("kafka_reply", "cau_process", "supervisor"),
                                ("kafka_request", "supervisor", "skku_robot"), ("kafka_reply", "skku_robot", "supervisor")])

    async def test_conversation_reaches_both_agents_over_kafka(self) -> None:
        async with gcode_site(topics=self.prefix, kafka={"bootstrap_servers": BOOTSTRAP, "first_reply_timeout_seconds": 15}) as client:
            for _ in range(100):
                if all(row["status"] == "online" for row in (await client.get("/dashboard/api/agents")).json()["agents"]):
                    break
                await asyncio.sleep(.2)
            state = await Desk(client).say("6 mm 엔드밀로 슬롯 3개, 깊이 1 mm")
            events = (await client.get("/dashboard/api/snapshot")).json()["events"]
        self.assertTrue(state["plan"]["possible"], state["lines"])
        self.assertEqual([line["via"] for line in state["lines"] if line["who"] == "agent"], ["Kafka", "Kafka", "실측"])
        self.assertEqual([event["target"] for event in events if event["kind"] == "kafka_request"], ["cau_process", "skku_robot"])
        self.assertFalse([event for event in events if event["kind"].startswith("http_")])

    def unist(self, **options: Any) -> Any:
        return unist_site(kafka=self.kafka, transport="kafka", kafka_request_topic=self.topic, **options)

    async def client(self) -> KafkaA2AClient:
        hub = KafkaRequestReply(self.kafka)
        await hub.link.start()
        self.addAsyncCleanup(hub.link.close)
        await until(lambda: hub.link.connected, timeout=30)
        return KafkaA2AClient(endpoint(unist_agent(free_port(), transport="kafka", kafka_request_topic=self.topic)), hub)

    async def test_cau_rule_demo_remembers_bounds_over_kafka_without_unist_job(self) -> None:
        async with whole_site(topics=self.prefix, kafka={"bootstrap_servers": BOOTSTRAP},
                              cau={"backend": {"type": "demo"}}, unity=False) as (client, app, _, _):
            agents = (await client.get("/dashboard/api/agents")).json()["agents"]
            self.assertEqual(next(a for a in agents if a["id"] == "cau_process")["status"], "online")
            prompts = ["Ra 0.7 µm 이하에서 생산성을 최대로 해줘", "그 조건 그대로 다시 추천해줘",
                       "날당 이송량 0.015 이하로 바꿔줘"]
            for index, (goal, candidate) in enumerate(zip(prompts, "BBA")):
                body = (await client.post("/workflow", json={
                    "global_task_id": f"CAU-{index}", "thread_id": "test-cau", "workflow_mode": "direct",
                    "agent_id": "cau_process", "capability": "process_planning", "part_id": "specimen", "goal": goal,
                })).raise_for_status().json()
                self.assertEqual(body["status"], "completed", body["errors"])
                report = body["artifacts"]["process_plan"]["cau_report"]
                self.assertEqual(report["metadata"]["selected"], candidate)
                self.assertEqual(report["metadata"]["applied_limits"]["max_ra_um"], .7)
            self.assertIsNone(app.state.bridge.job)
            events = (await client.get("/dashboard/api/snapshot")).json()["events"]
            self.assertEqual(sum(e["kind"] == "kafka_request" for e in events), 3)
            self.assertEqual(sum(e["kind"] == "kafka_reply" for e in events), 3)
            self.assertFalse([e for e in events if e["kind"].startswith("http_")])

    async def test_whole_workflow_over_kafka(self) -> None:
        async with whole_site(topics=self.prefix, kafka={"bootstrap_servers": BOOTSTRAP}) as (client, unist_app, _, _):
            await until(lambda: unist_app.state.kafka_worker.link.connected, timeout=30)
            agents = (await client.get("/dashboard/api/agents")).json()["agents"]
            body = (await client.post("/workflow", json=visit("TASK-K", input=SMALL))).json()
            events = (await client.get("/dashboard/api/snapshot")).json()["events"]
        self.assertEqual(body["status"], "completed", body["errors"])
        self.assertEqual({row["id"]: row["status"] for row in agents}, dict.fromkeys(("supervisor", "cau_process", "skku_robot", "unist_task"), "online"))
        self.assertTrue(agents[3]["health"]["unity"]["connected"])
        requests, replies = ([event["data"] for event in events if event["kind"] == kind] for kind in ("kafka_request", "kafka_reply"))
        self.assertEqual([item["topic"].rsplit(".", 2)[1] for item in requests], ["cau_process", "skku_robot", "unist_task"])
        self.assertEqual({item["body"]["global_task_id"] for item in requests + replies}, {"TASK-K"})
        self.assertEqual([item["body"]["correlation_id"] for item in requests], [item["body"]["correlation_id"] for item in replies])
        self.assertFalse([event for event in events if event["kind"].startswith("http_")])

    async def test_cancel_reaches_unity_and_returns_result(self) -> None:
        client = await self.client()
        async with self.unist(decide=never) as (_, app):
            await until(lambda: app.state.kafka_worker.link.connected, timeout=30)
            task = asyncio.create_task(client.send_structured_message(payload()))
            await until(lambda: app.state.bridge.job and app.state.bridge.job.phase == "waiting_approval")
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(client.cancel_result.state, "canceled")
        self.assertEqual(client.cancel_result.artifact_data("task_result")["status"], "stopped")

    async def test_requests_sent_while_unist_was_off_are_not_executed(self) -> None:
        self.kafka.first_reply_timeout_seconds = 2
        client = await self.client()
        with self.assertRaisesRegex(A2AClientError, "UNIST PC에서 2초 안에 답이 없습니다"):
            await client.send_structured_message(payload(request_id="REQ-LATE"))
        async with self.unist() as (_, app):
            await until(lambda: app.state.kafka_worker.link.connected, timeout=30)
            # 못 읽는 메시지가 끼어도 다음 요청은 처리합니다.
            await client.hub.link.send(self.topic, "k", b"{not json")
            result = await client.send_structured_message(payload(request_id="REQ-NOW"))
            self.assertEqual(app.state.bridge.job.request.request_id, "REQ-NOW")
        self.assertEqual(result.state, "completed")

    async def test_program_closed_while_working_is_reported(self) -> None:
        self.kafka.idle_reply_timeout_seconds = 2
        client = await self.client()
        with patch("agent_shared.kafka_worker.HEARTBEAT_SECONDS", 0.5):
            async with self.unist(decide=never) as (_, app):
                await until(lambda: app.state.kafka_worker.link.connected, timeout=30)
                task = asyncio.create_task(client.send_structured_message(payload()))
                await until(lambda: app.state.bridge.job and app.state.bridge.job.phase == "waiting_approval")
                await asyncio.sleep(3)
                self.assertFalse(task.done())  # 승인을 기다리는 동안에는 끊긴 것으로 보지 않습니다.
        with self.assertRaisesRegex(A2AClientError, "소식이 2초 동안 끊겼습니다"):
            await task

    async def test_silent_agent_and_message_format(self) -> None:
        self.kafka.first_reply_timeout_seconds = 2
        client = await self.client()
        with self.assertRaisesRegex(A2AClientError, "답이 없습니다"):
            await client.send_structured_message(payload())
        with self.assertRaisesRegex(A2AClientError, "UNIST PC에서 답이 없습니다"):
            await client.hub.ping(client.endpoint, timeout=1)
        consumer = AIOKafkaConsumer(self.topic, bootstrap_servers=BOOTSTRAP, auto_offset_reset="earliest")
        await consumer.start()
        try:
            sent = json.loads((await asyncio.wait_for(consumer.getone(), 10)).value)
        finally:
            await consumer.stop()
        # 11/3 구상안 봉투 예시의 필드와 같아야 합니다.
        self.assertEqual(set(sent), {"schema_version", "request_id", "global_task_id", "correlation_id", "source_agent",
                                     "target_agent", "capability", "reply_topic", "task"})
        self.assertEqual(sent["task"]["message"]["parts"][0]["data"]["path_id"], "PATH-001")
        KafkaRequestEnvelope.model_validate(sent)


if __name__ == "__main__":
    unittest.main()
