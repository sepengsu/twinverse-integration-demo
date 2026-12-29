"""중앙대 PC에서 기존 Supervisor를 직접 호출하는 Twinverse A2A/Kafka 워커.

1. 중앙대 프로젝트 루트에서 이 파일과 site.env를 같은 폴더에 둡니다.
2. site.env의 CAU_ENTRYPOINT와 KAFKA_BOOTSTRAP_SERVERS를 설정합니다.
3. 중앙대 Supervisor를 실행하는 Python 환경에서 아래 명령을 사용합니다.
   python -m pip install a2a-sdk==1.1.2 aiokafka==0.14.0 python-dotenv==1.2.3
   python cau_connector.py --check
   python cau_connector.py

기본 호출은 supervisor.ask(thread_id=..., message=...)입니다.
이미 실행 중인 비동기 앱에 등록할 때는 await serve(ask)를 별도 태스크로 실행합니다.
반환 형식은 {"answer": "질문", "result": None} 또는 {"answer": "추천 이유", "result": 공정조건_사전}입니다.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import OrderedDict
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import importlib
import inspect
import json
import logging
import math
import os
from pathlib import Path
import re
import ssl
import time

from a2a.server.agent_execution import AgentExecutor
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import a2a_pb2 as a2a
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.errors import KafkaError
from dotenv import dotenv_values
from google.protobuf.json_format import MessageToDict, ParseDict, ParseError
from google.protobuf.struct_pb2 import Value

AGENT, SKILL = "cau_process", "process_planning"
ENV = Path(__file__).resolve().with_name("site.env")
REQUEST, REPLY = "a2a.cau_process.request", "a2a.supervisor.reply"
LOG = logging.getLogger("cau_connector")
RPM, FEED = "spindle_speed_rpm", "feed_rate_mm_min"
LIMITS = {
    "max_spindle_rpm": "스핀들 상한(rpm)", "max_feed_mm_min": "이송속도 상한(mm/min)",
    "max_ra_um": "Ra 상한(µm)", "min_mrr_mm3_min": "MRR 하한(mm³/min)",
    "max_depth_mm": "절입 깊이 상한(mm)", "max_chip_load_mm_tooth": "날당 이송량 상한(mm/날)",
}


def settings(path):
    values = {**dotenv_values(path, encoding="utf-8-sig"), **os.environ}
    broker = (values.get("KAFKA_BOOTSTRAP_SERVERS") or "").strip()
    if not broker or "://" in broker:
        raise ValueError("site.env의 KAFKA_BOOTSTRAP_SERVERS에 호스트:포트를 입력하세요.")
    opts = {"bootstrap_servers": broker, "request_timeout_ms": 15000}
    protocol = values.get("KAFKA_SECURITY_PROTOCOL", "PLAINTEXT").upper()
    if protocol in ("SSL", "SASL_SSL"):
        opts.update(security_protocol=protocol, ssl_context=ssl.create_default_context(
            cafile=values.get("KAFKA_CA_FILE") or None))
        if protocol == "SASL_SSL":
            mechanism = values.get("KAFKA_SASL_MECHANISM", "SCRAM-SHA-512")
            if mechanism not in ("SCRAM-SHA-256", "SCRAM-SHA-512", "PLAIN"):
                raise ValueError("지원하는 SASL 방식은 SCRAM-SHA-256, SCRAM-SHA-512, PLAIN입니다.")
            if not values.get("KAFKA_USERNAME") or not values.get("KAFKA_PASSWORD"):
                raise ValueError("KAFKA_USERNAME과 KAFKA_PASSWORD 환경 변수를 설정하세요.")
            opts.update(sasl_mechanism=mechanism, sasl_plain_username=values["KAFKA_USERNAME"],
                        sasl_plain_password=values["KAFKA_PASSWORD"])
    elif protocol != "PLAINTEXT":
        raise ValueError("지원하는 Kafka 연결 방식은 PLAINTEXT, SSL, SASL_SSL입니다.")
    return opts, (values.get("CAU_ENTRYPOINT") or "supervisor:ask").strip()


def load_ask(entry):
    """[연결 1] site.env에서 지정한 함수의 경로와 인자를 확인합니다."""
    module, sep, attr = entry.partition(":")
    if not sep or not module or not attr:
        raise ValueError("CAU_ENTRYPOINT 형식은 supervisor:ask 입니다.")
    fn = importlib.import_module(module)
    for key in attr.split("."):
        fn = getattr(fn, key)
    inspect.signature(fn).bind(thread_id="check", message="check")
    return fn


class InvalidRequest(ValueError):
    pass


class InvalidAnswer(ValueError):
    pass


def prompt(p):
    """[연결 2] 입력 원문은 constraints.goal입니다. 아래에서는 요청의 부가 조건을 덧붙입니다."""
    rules = p.get("constraints", {})
    if not isinstance(rules, dict) or not isinstance(rules.get("equipment_limits", {}), dict):
        raise InvalidRequest("constraints와 equipment_limits는 객체여야 합니다.")
    limits = rules.get("equipment_limits", {})
    goal = str(rules.get("goal") or "가공 조건을 추천해 주세요.")
    lines = [goal, f"부품: {p.get('part_id', 'Part_A')}"]
    if p.get("material"):
        lines.append(f"재질: {p['material']}")
    lines.append("조건이 부족하면 추가 질문을 해 주세요. 확정할 때 스핀들 회전수(rpm)와 이송속도(mm/min)를 알려 주세요.")
    if rules.get("operation") == "slot_milling":
        lines.append("엔드밀 지름(tool_diameter_mm)과 회당 절입 깊이(step_down_mm)도 있으면 mm 단위로 알려 주세요.")
    if rules.get("objective"):
        lines.append(f"우선 기준: {rules['objective']}")
    if rules.get("reset_constraints") is True:
        lines.append("조건 초기화")
    for source in (rules, limits):
        for key in LIMITS.keys() & source.keys():
            value = source[key]
            if type(value) not in (int, float) or not 0 <= value < math.inf:
                raise InvalidRequest(f"{key}에 유효한 수치가 필요합니다.")
    lines.extend(f"{title}: {rules[k]:g}" for k, title in LIMITS.items() if k in rules)
    bounds = [f"{label} {limits[k]:g} {unit} 이하" for k, label, unit in (
        ("max_spindle_rpm", "스핀들", "rpm"), ("max_feed_mm_min", "이송", "mm/min"),
        ("max_depth_mm", "절입 깊이", "mm"), ("max_chip_load_mm_tooth", "날당 이송량", "mm/날"),
    ) if k in limits]
    if bounds:
        lines.append("장비 한계: " + ", ".join(bounds))
    return goal if rules.get("follow_up") is True else "\n".join(lines)


def rows(table):
    if hasattr(table, "columns") and hasattr(table, "to_dict"):
        table = table.to_dict("records")
    if isinstance(table, str):
        try:
            table = json.loads(table)
        except ValueError:
            table = [[c.strip() for c in line.strip().strip("|").split("|")]
                     for line in table.splitlines() if "|" in line]
    if isinstance(table, Mapping):
        header = table.get("columns") or table.get("headers")
        body = table.get("rows", table.get("data"))
        if isinstance(body, list):
            table = [dict(zip(header, r)) if header and isinstance(r, (tuple, list)) else r for r in body]
        elif table and all(isinstance(v, list) for v in table.values()):
            table = [dict(zip(table, values)) for values in zip(*table.values())]
        else:
            table = [table]
    if not isinstance(table, (list, tuple)) or not table:
        return []
    if isinstance(table[0], (list, tuple)):
        table = [dict(zip(table[0], r)) for r in table[1:] if isinstance(r, (list, tuple))]
    return [r for r in table if isinstance(r, Mapping)]


def conditions(row):
    """단위가 다른 날당 이송량, 범위, 무한대 등은 사용하지 않습니다."""
    found = {}
    for label, raw in row.items():
        name = re.sub(r"[\s_]", "", str(label).lower())
        field = re.fullmatch(r"([a-z가-힣]+)(?:[(\[]([^)\]]+)[)\]])?", name)
        numeric = re.fullmatch(r"(\+?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)([a-z/]+)?",
                               re.sub(r"\s+", "", str(raw).lower()))
        if not field or not numeric:
            continue
        key, unit = field.groups()
        value, suffix = numeric.groups()
        if key in ("spindlespeedrpm", "spindlespeed", "spindle", "rpm", "주축회전수", "스핀들회전수", "회전수", "s", "n"):
            target, units = RPM, ("rpm", "rev/min", "r/min")
        elif key in ("feedratemmmin", "feedrate", "feedspeed", "tablefeed", "vf", "이송속도", "feed", "이송", "f"):
            target, units = FEED, ("mm/min", "mmpermin")
        elif key in ("tooldiametermm", "tooldiameter", "cutterdiameter", "공구직경", "공구지름", "엔드밀지름", "엔드밀직경"):
            target, units = "tool_diameter_mm", ("mm",)
        elif key in ("stepdownmm", "stepdown", "axialdepthmm", "depthofcut", "ap", "절입깊이", "회당절입", "축방향절입"):
            target, units = "step_down_mm", ("mm",)
        else:
            continue
        if any(u and u not in units for u in (unit, suffix)):
            continue
        if not (unit or suffix) and key in ("s", "n", "feed", "이송", "f"):
            continue
        n = float(value.replace(",", ""))
        if 0 < n < math.inf:
            found.setdefault(target, n)
    return found if RPM in found and FEED in found else None


def answer_text(answer):
    """최종 사용자용 답변만 전달합니다. 이전 대화, 시스템·도구 메시지는 보내지 않습니다."""
    def content(item):
        if isinstance(item, str):
            return item.strip()
        if isinstance(item, Mapping):
            role = item.get("role") or item.get("type")
            text = item.get("content")
        else:
            role = getattr(item, "role", None) or getattr(item, "type", None)
            text = getattr(item, "content", None)
        if role and str(role).lower() not in {"assistant", "ai", "agent", "model", "aimessage"}:
            return ""
        return text.strip() if isinstance(text, str) else ""

    for key in ("answer", "text"):
        if text := content(answer.get(key)):
            return text
    messages = answer.get("messages") or []
    if not isinstance(messages, (list, tuple)):
        messages = [messages]
    return next((text for m in reversed(messages) if (text := content(m))), "")


def cau_adapter(reply):
    """중앙대의 answer와 result를 기존 A2A 응답용 텍스트, 조건 행, 부가 정보로 변환합니다."""
    text, result = reply.get("answer"), reply["result"]
    if not isinstance(text, str) or not text.strip():
        raise InvalidAnswer("answer에 답변 또는 추가 질문이 필요합니다.")
    if result is None:
        return text.strip(), [], {"needs_input": True}
    if not isinstance(result, Mapping):
        raise InvalidAnswer("result는 공정조건 객체 또는 null이어야 합니다.")
    row = result.get("conditions", result)
    if not isinstance(row, Mapping) or any(item.get("demo") is True for item in (result, row)):
        raise InvalidAnswer("실제 공정조건 객체가 필요합니다.")
    values = {k: row[k] for k in (RPM, FEED, "tool_diameter_mm", "step_down_mm") if k in row}
    if RPM not in values or FEED not in values:
        raise InvalidAnswer("result에 spindle_speed_rpm과 feed_rate_mm_min이 함께 필요합니다.")
    if any(type(v) not in (int, float) or not 0 < v < math.inf for v in values.values()):
        raise InvalidAnswer("공정조건은 단위를 뺀 양수여야 합니다.")
    info = {k: result[k] for k in ("material", "operation") if isinstance(result.get(k), str)}
    return text.strip(), [values], info


def make_plan(p, answer):
    """[연결 3] Supervisor 반환값을 메인 PC가 읽을 process_plan으로 변환합니다."""
    if hasattr(answer, "model_dump"):
        answer = answer.model_dump()
    if isinstance(answer, str):
        answer = {"answer": answer}
    if not isinstance(answer, Mapping):
        raise InvalidAnswer("중앙대 함수는 답변 문자열이나 사전을 반환해야 합니다.")
    meta = answer.get("metadata") or {}
    if not isinstance(meta, Mapping):
        raise InvalidAnswer("metadata는 사전이어야 합니다.")
    if meta.get("demo") is True or answer.get("demo") is True:
        raise InvalidAnswer("합성 데이터를 실제 공정계획으로 전달할 수 없습니다.")

    rules = p.get("constraints", {})
    limits = rules.get("equipment_limits", {})
    if "result" in answer:
        text, options, info = cau_adapter(answer)
    else:
        # 기존 표 형식과 6단계 시나리오의 텍스트 응답도 지원합니다.
        text, candidates, info = answer_text(answer), rows(answer.get("table")), {}
        if not candidates and (RPM in answer or FEED in answer):
            candidates = [{k: answer[k] for k in (RPM, FEED, "tool_diameter_mm", "step_down_mm") if k in answer}]
        selected = meta.get("selected")
        if selected is not None and any("candidate" in r for r in candidates):
            candidates = [r for r in candidates if "candidate" in r and str(r["candidate"]) == str(selected)]
            if not candidates:
                raise InvalidAnswer("metadata.selected에 해당하는 후보가 table에 없습니다.")
        options = [v for row in candidates if (v := conditions(row))]
        if not options and (candidates or not text):
            raise InvalidAnswer("답변 텍스트 또는 같은 행에 있는 spindle_speed_rpm과 feed_rate_mm_min이 필요합니다.")

    # 순서와 재시도는 메인 Client가 관리합니다. 여기서는 로컬 호출 횟수로 단계를 추측하지 않습니다.
    # 1·2회차의 텍스트 답변에는 임의의 수치를 만들지 않습니다. 3회차 수치는 메인에서 재검증합니다.
    chosen = None
    if options:
        bounds = {RPM: "max_spindle_rpm", FEED: "max_feed_mm_min"}
        chosen = next((v for v in options if all(
            v[k] <= min(limits.get(bound, math.inf), rules.get(bound, math.inf))
            for k, bound in bounds.items())), None)
        if chosen is None:
            raise InvalidAnswer("요청한 회전수 및 이송속도 한계 안에 드는 후보가 없습니다.")

    part = p.get("part_id") or "Part_A"
    machine = p.get("requested_machine_id") or rules.get("machine_id") or "Machine_01"
    operations = []
    if chosen:
        operations.append({
            "operation_id": "OP-001", "name": "machining", "sequence": 1,
            "part_id": part, "resource_id": machine, "description": text[:500],
            "estimated_duration_seconds": 0,
            "parameters": {**chosen, "candidates": len(options), "source": "중앙대 Supervisor"},
        })
    return {
        "schema_version": "1.0", "artifact_type": "process_plan", "request_id": p["request_id"],
        "global_task_id": p["global_task_id"], "plan_id": "PP-" + p["global_task_id"],
        "part_id": part, "machine_id": machine, "deterministic": False, "operations": operations,
        "cau_report": {
            "thread_id": p.get("thread_id") or p["global_task_id"],
            "messages": [{"role": "assistant", "content": text}] if text else [],
            "metadata": info, "table": {"rows": [chosen] if chosen else []},
        },
    }


def agent_card():
    return a2a.AgentCard(
        name="cau-process-agent", description="중앙대 Supervisor 공정 조건 추천", version="1.0",
        supported_interfaces=[a2a.AgentInterface(
            url="kafka:///" + REQUEST, protocol_binding="Kafka+JSON",
            protocol_version=PROTOCOL_VERSION_CURRENT)],
        capabilities=a2a.AgentCapabilities(streaming=False),
        default_input_modes=["application/json"], default_output_modes=["application/json"],
        skills=[a2a.AgentSkill(id=SKILL, name="공정 계획", description="가공 조건을 추천합니다.",
                               tags=["manufacturing", "planning"])])


class Planner(AgentExecutor):
    """공식 A2A SDK가 요청을 받아 이 실행기를 호출합니다."""

    def __init__(self, ask, pool):
        self.ask, self.pool = ask, pool
        self.lock = asyncio.Lock()

    async def invoke(self, thread_id, message):
        """[연결 4] 중앙대 함수를 직접 호출합니다. 동기 함수와 비동기 함수를 지원합니다."""
        async with self.lock:
            def call():
                return self.ask(thread_id=thread_id, message=message)

            if inspect.iscoroutinefunction(self.ask):
                return await call()
            result = await asyncio.get_running_loop().run_in_executor(self.pool, call)
            return await result if inspect.isawaitable(result) else result

    async def execute(self, context, event_queue):
        task = a2a.Task(id=context.task_id, context_id=context.context_id)
        task.status.state = a2a.TaskState.TASK_STATE_SUBMITTED
        task.status.timestamp.GetCurrentTime()
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        payload = MessageToDict(context.message.parts[0].data)

        def text(value):
            return updater.new_agent_message([a2a.Part(text=value)], metadata={"source": AGENT})

        async def artifact(data, name, artifact_id):
            await updater.add_artifact(
                [a2a.Part(data=ParseDict(data, Value()))], name=name, artifact_id=artifact_id,
                metadata={key: payload[key] for key in ("global_task_id", "request_id", "capability")},
                last_chunk=True)

        try:
            if payload["capability"] != SKILL:
                await updater.reject(text("지원하는 기능은 process_planning입니다."))
                return
            thread = payload.get("thread_id") or payload["global_task_id"]
            if not isinstance(thread, str) or not thread.strip() or len(thread) > 128:
                raise InvalidRequest("thread_id를 확인하세요.")
            message = prompt(payload)
            await updater.start_work()
            answer = await asyncio.wait_for(self.invoke(thread, message), timeout=180)
            plan = make_plan(payload, answer)
            await artifact(plan, "process_plan", plan["plan_id"])
            await updater.complete()
            return
        except InvalidRequest as exc:
            code, reason = "invalid_input", str(exc)
        except InvalidAnswer as exc:
            code, reason = "invalid_answer", str(exc)
        except asyncio.TimeoutError:
            code, reason = "timeout", "중앙대 Supervisor 응답 시간이 초과되었습니다."
        except Exception as exc:
            LOG.error("중앙대 함수 오류 (%s)", type(exc).__name__)
            code, reason = "backend_failed", "중앙대 함수 실행 중 오류가 발생했습니다."
        await artifact({"schema_version": "1.0", "artifact_type": "error", "error_code": code,
                        "message": reason, "details": [], "capability": SKILL,
                        "global_task_id": payload["global_task_id"], "request_id": payload["request_id"]},
                       "error", "error-" + code)
        if code == "invalid_input":
            await updater.requires_input(text(reason))
        else:
            await updater.failed(text(reason))

    async def cancel(self, context, event_queue):
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.cancel(updater.new_agent_message([a2a.Part(text="중앙대 작업 취소")]))


def request_message(req):
    msg = ParseDict(req["task"]["message"], a2a.Message())
    if (msg.role != a2a.Role.ROLE_USER or not msg.message_id or not msg.parts
            or msg.parts[0].WhichOneof("content") != "data" or msg.task_id):
        raise InvalidRequest("A2A Message 형식을 확인하세요.")
    payload = MessageToDict(msg.parts[0].data)
    if not isinstance(payload, dict) or any(
            payload.get(k) != req[k] for k in ("request_id", "global_task_id", "capability")):
        raise InvalidRequest("A2A 요청 식별자가 일치하지 않습니다.")
    return msg


def read_envelope(raw):
    try:
        req = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(req, dict) or req.get("schema_version", "1.0") != "1.0":
        return None
    if (req.get("source_agent") != "supervisor" or req.get("target_agent") != AGENT
            or req.get("reply_topic") != REPLY or req.get("operation") not in (None, "cancel", "ping")):
        return None
    if any(not isinstance(req.get(k), str) or not req[k] for k in
           ("request_id", "global_task_id", "correlation_id", "capability")):
        return None
    return req


class Worker:
    def __init__(self, producer, planner):
        self.producer, self.planner = producer, planner
        self.card = agent_card()
        self.active = {}
        self.recent = OrderedDict()

    async def reply(self, req, **fields):
        envelope = {k: req[k] for k in ("request_id", "global_task_id", "correlation_id")}
        envelope.update(schema_version="1.0", source_agent=AGENT, **fields)
        raw = json.dumps(envelope, ensure_ascii=False, allow_nan=False).encode("utf-8")
        await asyncio.wait_for(self.producer.send_and_wait(
            REPLY, raw, key=req["global_task_id"].encode("utf-8")), 15)

    async def process(self, req, cancel):
        try:
            message = request_message(req)
        except (KeyError, TypeError, ParseError, ValueError):
            task = a2a.Task(id=req["correlation_id"], context_id=req["global_task_id"])
            task.status.state = a2a.TaskState.TASK_STATE_REJECTED
            task.status.timestamp.GetCurrentTime()
            return MessageToDict(task)
        ctx = ServerCallContext()
        handler = DefaultRequestHandlerV2(agent_executor=self.planner, task_store=InMemoryTaskStore(),
                                          agent_card=self.card)
        try:
            task = await handler.on_message_send(a2a.SendMessageRequest(
                message=message, configuration=a2a.SendMessageConfiguration(
                    return_immediately=True, history_length=0)), ctx)
            last_state, sent = None, 0.0
            while task.status.state in (a2a.TaskState.TASK_STATE_SUBMITTED, a2a.TaskState.TASK_STATE_WORKING):
                if task.status.state != last_state or time.monotonic() - sent >= 10:
                    await self.reply(req, task=MessageToDict(task))
                    last_state, sent = task.status.state, time.monotonic()
                if cancel.is_set():
                    cancel.clear()
                    await handler.on_cancel_task(a2a.CancelTaskRequest(id=task.id), ctx)
                else:
                    await asyncio.sleep(0.15)
                task = await handler.on_get_task(a2a.GetTaskRequest(id=task.id, history_length=0), ctx)
            return MessageToDict(task)
        finally:
            await handler.aclose()

    async def finish(self, key, req, cancel):
        try:
            try:
                final = await self.process(req, cancel)
            except Exception as exc:
                LOG.error("A2A 처리 오류 (%s)", type(exc).__name__)
                task = a2a.Task(id=req["correlation_id"], context_id=req["global_task_id"])
                task.status.state = a2a.TaskState.TASK_STATE_FAILED
                task.status.timestamp.GetCurrentTime()
                final = MessageToDict(task)
            self.recent[key] = final
            if len(self.recent) > 128:
                self.recent.popitem(last=False)
            await self.reply(req, task=final)
            LOG.info("처리 결과 %s", final["status"]["state"])
        except Exception as exc:
            LOG.error("Kafka 응답 실패 (%s)", type(exc).__name__)
        finally:
            self.active.pop(key, None)

    async def receive(self, raw):
        req = read_envelope(raw)
        if req is None:
            return
        key = (req["global_task_id"], req["request_id"], req["correlation_id"])
        if req.get("operation") == "ping":
            health = {"agent": self.card.name, "status": "ok", "capabilities": [SKILL], "backend": "local_supervisor"}
            await self.reply(req, task={}, agent={"card": MessageToDict(self.card), "health": health})
        elif req.get("operation") == "cancel":
            if key in self.active:
                self.active[key][0].set()
        elif key in self.recent:
            await self.reply(req, task=self.recent[key])
        elif key not in self.active:
            cancel = asyncio.Event()
            self.active[key] = (cancel, asyncio.create_task(self.finish(key, req, cancel)))

    async def close(self):
        tasks = [task for _, task in self.active.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def listen(opts, planner):
    producer = AIOKafkaProducer(**opts, enable_idempotence=True)
    consumer = AIOKafkaConsumer(REQUEST, **opts, group_id=None, auto_offset_reset="latest",
                                enable_auto_commit=False)
    worker = Worker(producer, planner)
    try:
        await producer.start()
        await consumer.start()
        for part in consumer.assignment():
            await consumer.position(part)
        LOG.info("준비 완료   %s  ->  %s", REQUEST, REPLY)
        async for record in consumer:
            await worker.receive(record.value)
    finally:
        await worker.close()
        await consumer.stop()
        await producer.stop()


async def serve(ask=None, env_file=ENV):
    """이미 실행 중인 비동기 앱에서는 serve(기존함수)를 백그라운드 task로 등록할 수 있습니다."""
    opts, entry = settings(env_file)
    if ask is None:
        ask = load_ask(entry)
    else:
        inspect.signature(ask).bind(thread_id="check", message="check")
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cau-supervisor")
    planner = Planner(ask, pool)
    try:
        while True:
            try:
                await listen(opts, planner)
            except (KafkaError, OSError, asyncio.TimeoutError) as exc:
                LOG.warning("Kafka 연결을 확인하세요 (%s). 5초 후 재시도합니다.", type(exc).__name__)
                await asyncio.sleep(5)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def main():
    parser = argparse.ArgumentParser(description="중앙대 공정계획 A2A/Kafka 연결")
    parser.add_argument("--env-file", type=Path, default=ENV, help="기본값은 이 파일 옆의 site.env")
    parser.add_argument("--check", action="store_true", help="설정, 모듈 import, 함수 인자를 확인하고 종료")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    LOG.setLevel(logging.INFO)
    try:
        _, entry = settings(args.env_file)
        fn = load_ask(entry)
        LOG.info("함수 확인 완료   %s", entry)
        if args.check:
            print("설정과 함수 인자를 확인했습니다. Kafka 접속 및 함수 호출은 생략했습니다.")
            return
        asyncio.run(serve(fn, args.env_file))
    except KeyboardInterrupt:
        pass
    except ModuleNotFoundError as exc:
        raise SystemExit(f"모듈 {exc.name!r}을 찾지 못했습니다. 실행 환경과 CAU_ENTRYPOINT를 확인하세요.") from None
    except (TypeError, AttributeError) as exc:
        raise SystemExit(f"함수를 확인하세요. ask(thread_id=..., message=...) 형태가 필요합니다. {exc}") from None
    except (ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
