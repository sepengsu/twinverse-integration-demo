"""UNIST Agent의 A2A 서버입니다.

TCP 모드에서는 이 프로세스가 T3 검사, 작업자 승인과 실행 순서를 담당합니다.
같은 PC의 Unity에는 단일 함수 호출과 인자만 보내고, 결과는 A2A Task로 돌려줍니다.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any, cast

from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events.event_queue_v2 import EventQueue
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.routes import create_agent_card_routes, create_rest_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentProvider,
    AgentSkill,
    Message,
    Part,
    Task,
    TaskState,
    TaskStatus,
)
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT, TransportProtocol

from agent_shared.a2a import dict_to_data_part, part_to_data, timestamp_now
from agent_shared.config import AgentConfig, KafkaTransportConfig, UnistSiteConfig, load_config
from agent_shared.kafka_worker import start_worker
from unist.bridge import BridgeError, UnityBridge, UnityJob
from unist.unity_tcp import TcpUnityBridge
from unist.contracts import ErrorArtifact, TaskExecutionRequest, TaskResultArtifact, check_request, result_from_job


logger = logging.getLogger("a2a.unist")
STOP_CONFIRM_SECONDS = 5.0
PROGRESS_SECONDS = 2.0


class Refusal(Exception):
    """실행을 시작하지 않고 돌려보내는 이유. `state`는 A2A Task의 마지막 상태입니다."""

    def __init__(self, code: str, message: str, *, state: str = "rejected", details: list[str] | None = None) -> None:
        super().__init__(message)
        self.code, self.state, self.details = code, state, details or []


class UnistA2AExecutor(AgentExecutor):
    def __init__(self, site: UnistSiteConfig, bridge: UnityBridge) -> None:
        self.site, self.bridge = site, bridge
        self.closing = False

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id, context_id = cast(str, context.task_id), cast(str, context.context_id)
        await event_queue.enqueue_event(Task(
            id=task_id, context_id=context_id,
            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED, timestamp=timestamp_now()),
            history=[context.message] if context.message is not None else [],
        ))
        updater = TaskUpdater(event_queue, task_id, context_id)
        payload: dict[str, Any] = {}
        try:
            payload = _payload(context.message)
            request = _parse(payload)
            self._require_ready(request)
        except Refusal as exc:
            await self._refuse(updater, payload, exc)
            return

        job = UnityJob(request)
        self.bridge.offer(job)
        logger.info("작업 시작: %s (%s, 경로점 %d개)", request.request_id, request.execution_mode, len(request.targets))
        try:
            await self._follow(updater, job)
        except asyncio.CancelledError:
            await self._stop(job, "어댑터가 종료됐습니다." if self.closing else "Supervisor가 작업을 취소했습니다.")
        result = self._result(job)
        logger.info("작업 끝: %s → %s (%s)", request.request_id, result.status, result.message)
        await self._publish_result(updater, result)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        # SDK가 execute()에 먼저 취소 신호를 보냅니다. Unity가 멈춘 것을 확인하고 결과를 남기는 일은
        # execute()가 마무리하므로 여기서는 상태를 바꾸지 않습니다.
        return

    def _require_ready(self, request: TaskExecutionRequest) -> None:
        if isinstance(self.bridge, TcpUnityBridge) and request.execution_mode != "unity_simulation":
            raise Refusal("simulation_only", "TCP 갠트리 에이전트는 Unity 트윈 시뮬레이션만 지원합니다.")
        problems = check_request(request, self.site)
        if problems:
            raise Refusal("out_of_limits", problems[0], details=problems)
        active = self.bridge.active_job
        if active is not None:
            raise Refusal("busy", f"UNIST에서 다른 작업이 진행 중입니다: {active.request.request_id}", state="failed")
        if len(self.bridge.instances) > 1:
            raise Refusal("two_unity", "UNIST PC에서 Unity 두 개가 동시에 Play 중입니다. 하나만 남기고 다시 요청하세요.", state="failed")
        if not self.bridge.connected:
            raise Refusal("unity_not_connected", "UNIST PC의 Unity가 연결돼 있지 않습니다. Unity에서 Play를 누른 뒤 다시 요청하세요.", state="failed")

    async def _follow(self, updater: TaskUpdater, job: UnityJob) -> None:
        """끝날 때까지 Unity의 보고를 A2A 진행 상태로 옮깁니다. Unity가 사라지면 실패로 끝냅니다."""
        sent, sent_at, traced = None, 0.0, 0
        while not job.ended:
            job.changed.clear()
            now = time.monotonic()
            if self.bridge.silent_seconds(job) > self.site.unity_lost_seconds:
                self._lose_unity(job)
                return
            mark = (job.phase, job.message, job.progress, job.tcp_command.get("segment"))
            # 구간 전환은 진행률 주기보다 빨리 알리되 짧은 선분이 연속될 때는 합칩니다.
            segment_changed = sent is not None and mark[3] != sent[3] and now - sent_at >= .25
            if mark != sent and (sent is None or sent[0] != job.phase or segment_changed or now - sent_at >= PROGRESS_SECONDS):
                await updater.start_work(_progress(updater, job, traced))
                sent, sent_at, traced = mark, now, len(job.trace)
            try:
                await asyncio.wait_for(job.changed.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                pass

    async def _stop(self, job: UnityJob, reason: str) -> None:
        """Unity에 정지를 요청하고, 멈췄다는 보고를 잠시 기다립니다."""
        job.stop_reason = job.stop_reason or reason
        deadline = time.monotonic() + STOP_CONFIRM_SECONDS
        while not job.ended and not self.closing and time.monotonic() < deadline:
            job.changed.clear()
            try:
                await asyncio.wait_for(job.changed.wait(), timeout=0.2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                continue
        if not job.ended:
            unsure = " Unity의 정지 확인을 받지 못했습니다. 현장에서 실제 상태를 확인하세요." if self._needs_stop(job) else ""
            if unsure:
                job.values["stop_confirmed"] = False
            job.move_to("stopped", job.stop_reason + unsure)

    def _needs_stop(self, job: UnityJob) -> bool:
        if isinstance(self.bridge, TcpUnityBridge):
            controller = self.bridge.control
            return bool(controller and controller.job is job and controller.owns_motion)
        return job.approved

    def _lose_unity(self, job: UnityJob) -> None:
        seconds = self.site.unity_lost_seconds
        message = f"Unity가 {seconds:.0f}초 넘게 응답하지 않습니다."
        if self._needs_stop(job):
            job.values["stop_confirmed"] = False
            message += " 로봇의 실제 상태를 알 수 없으니 현장에서 확인하세요."
        job.move_to("failed", message)

    def _result(self, job: UnityJob) -> TaskResultArtifact:
        status = {"completed": "completed", "rejected": "rejected_by_operator", "stopped": "stopped"}.get(job.phase, "failed")
        values = dict(job.values)
        confirmed = values.get("stop_confirmed", True)
        machine = "none"
        if job.machine_connected and (job.moved or not confirmed):
            machine = "commanded" if confirmed else "unknown"
        return result_from_job(
            job.request, status=status, message=job.message, executor=job.executor,  # type: ignore[arg-type]
            operator_approved=job.approved, simulation_completed=job.phase == "completed", machine_motion=machine,  # type: ignore[arg-type]
            timestamps=job.timestamps, progress=round(1.0 if job.phase == "completed" else job.progress, 4),
            trace=job.trace, warnings=job.warnings, **values,
        )

    async def _publish_result(self, updater: TaskUpdater, result: TaskResultArtifact) -> None:
        await updater.add_artifact(
            [dict_to_data_part(result.model_dump(mode="json"))], artifact_id=f"result-{result.request_id}", name="task_result",
            metadata={"global_task_id": result.global_task_id, "request_id": result.request_id, "capability": "task_execution"},
            last_chunk=True,
        )
        finish = {
            "completed": updater.complete, "rejected_by_operator": updater.reject, "stopped": updater.cancel, "failed": updater.failed,
        }[result.status]
        await finish(updater.new_agent_message([Part(text=result.message or result.status)], metadata={"source": "unist_task"}))

    async def _refuse(self, updater: TaskUpdater, payload: dict[str, Any], refusal: Refusal) -> None:
        logger.warning("요청을 실행하지 않음: %s (%s)", refusal, refusal.code)
        error = ErrorArtifact(
            request_id=_text(payload, "request_id"), global_task_id=_text(payload, "global_task_id"), capability=_text(payload, "capability"),
            error_code=refusal.code, message=str(refusal), details=refusal.details,
        )
        await updater.add_artifact(
            [dict_to_data_part(error.model_dump(mode="json"))], artifact_id=f"error-{refusal.code}", name="error", last_chunk=True,
        )
        finish = {"rejected": updater.reject, "input_required": updater.requires_input, "failed": updater.failed}[refusal.state]
        await finish(updater.new_agent_message([Part(text=str(refusal))], metadata={"source": "unist_task"}))


def _progress(updater: TaskUpdater, job: UnityJob, traced: int) -> Message:
    """단계와 진행률, 지난번에 보낸 뒤 새로 지나온 점만 싣습니다. 전체 기록은 마지막 결과에 들어갑니다."""
    data = {
        "phase": job.phase, "progress": round(job.progress, 4), "message": job.message, "executor": job.executor,
        "trace_offset": traced, "trace": job.trace[traced:],
    }
    if job.tcp_command:
        data["tcp_command"] = job.tcp_command
    if job.executor == "unity" and job.values.get("origin_tcp_mm") is not None:
        data["origin_tcp_mm"] = job.values["origin_tcp_mm"]
    return updater.new_agent_message([Part(text=job.message), dict_to_data_part(data)], metadata={"source": "unist_task"})


def _payload(message: Message | None) -> dict[str, Any]:
    texts = []
    for part in message.parts if message is not None else []:
        data = part_to_data(part)
        if data is not None:
            return data
        if part.WhichOneof("content") == "text":
            texts.append(part.text)
    try:
        payload = json.loads("\n".join(texts))
    except ValueError as exc:
        raise Refusal("invalid_message", "JSON 데이터가 든 요청이 아닙니다.", state="input_required") from exc
    if not isinstance(payload, dict):
        raise Refusal("invalid_message", "요청 데이터는 JSON 객체여야 합니다.", state="input_required")
    return payload


def _parse(payload: dict[str, Any]) -> TaskExecutionRequest:
    capability = payload.get("capability")
    if capability != "task_execution":
        raise Refusal("unsupported_capability", f"UNIST Agent가 지원하지 않는 capability입니다: {capability}")
    try:
        return TaskExecutionRequest.model_validate(payload)
    except ValidationError as exc:
        details = [f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}" for item in exc.errors()[:10]]
        raise Refusal("invalid_request_schema", "T3 요청 형식이 맞지 않습니다.", state="input_required", details=details) from exc


def _text(payload: dict[str, Any], key: str) -> str | None:
    value = payload.get(key)
    return value[:200] if isinstance(value, str) else None


def build_agent_card(agent: AgentConfig) -> AgentCard:
    return AgentCard(
        name=agent.name,
        description=agent.description,
        supported_interfaces=[AgentInterface(
            url=agent.a2a.interface_url(), protocol_binding=TransportProtocol.HTTP_JSON.value, protocol_version=PROTOCOL_VERSION_CURRENT,
        )],
        provider=AgentProvider(organization="UNIST", url="https://www.unist.ac.kr"),
        version="0.1.0",
        capabilities=AgentCapabilities(streaming=agent.a2a.streaming, push_notifications=False),
        default_input_modes=["application/json"],
        default_output_modes=["application/json"],
        skills=[AgentSkill(
            id="task_execution",
            name="Gantry robot arm path execution",
            description="Check a tool path, wait for local operator approval, run it on the UNIST gantry twin and return the result.",
            tags=["robot", "unity", "digital-twin", "operator-approval"],
            examples=["Run PATH-001 on the UNIST gantry robot twin."],
            input_modes=["application/json"],
            output_modes=["application/json"],
        )],
    )


def create_unist_app(
    agent: AgentConfig | None = None, site: UnistSiteConfig | None = None, kafka: KafkaTransportConfig | None = None,
) -> Starlette:
    if agent is None:
        config = load_config()
        agent, site, kafka = config.require_agent("unist_task"), site or config.unist, kafka or config.kafka
    site = site or UnistSiteConfig()
    tcp = TcpUnityBridge(site) if site.unity_transport == "tcp" else None
    bridge = tcp or UnityBridge(site)
    executor = UnistA2AExecutor(site, bridge)
    card = build_agent_card(agent)
    handler = DefaultRequestHandlerV2(agent_executor=executor, task_store=InMemoryTaskStore(), agent_card=card)

    def health_data() -> dict[str, Any]:
        return {
            "status": "ok", "agent": agent.name, "capabilities": agent.capabilities, "unity": bridge.health(),
            "machine_run_allowed": site.allow_machine_run and tcp is None,
        }

    async def health(_: Request) -> JSONResponse:
        return JSONResponse(health_data())

    # Unity 스크립트가 0.3초마다 물어보고(job), 진행 상황을 알려 오는(report) 창구입니다.
    async def bridge_job(request: Request) -> JSONResponse:
        return JSONResponse(bridge.poll(dict(request.query_params)))

    async def bridge_report(request: Request) -> JSONResponse:
        try:
            return JSONResponse(bridge.report(json.loads(await request.body())))
        except (BridgeError, ValueError) as exc:
            logger.warning("Unity 보고를 받지 않음: %s", exc)
            return JSONResponse({"ok": False, "stop": True, "message": str(exc)}, status_code=409)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        app.state.kafka_worker = None
        if tcp:
            await tcp.start()
        try:
            app.state.kafka_worker = await start_worker("unist_task", agent, kafka, handler, card, health_data)
            yield
        finally:
            executor.closing = True
            if tcp:
                await tcp.close()
            if app.state.kafka_worker is not None:
                await app.state.kafka_worker.close()
            await handler.aclose()

    app = Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            *([] if tcp else [
                Route("/bridge/job", bridge_job, methods=["GET"]),
                Route("/bridge/report", bridge_report, methods=["POST"]),
            ]),
            *create_agent_card_routes(card),
            *create_rest_routes(handler, path_prefix=agent.a2a.path_prefix),
        ],
        lifespan=lifespan,
    )
    app.state.bridge = bridge
    return app


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="UNIST A2A Agent (Unity 갠트리 로봇팔)")
    parser.add_argument("--config", default=None, help="설정 YAML 경로")
    parser.add_argument("--env-file", default=None, help=".env 경로")
    args = parser.parse_args(argv)
    config = load_config(args.config, args.env_file)
    agent = config.require_agent("unist_task")

    import uvicorn

    logging.basicConfig(level=config.supervisor.log_level, format="%(asctime)s %(levelname)s %(message)s")
    uvicorn.run(
        create_unist_app(agent, config.unist, config.kafka), host=agent.a2a.host, port=agent.a2a.port,
        log_level=config.supervisor.log_level.lower(), access_log=False,
    )


if __name__ == "__main__":
    main()
