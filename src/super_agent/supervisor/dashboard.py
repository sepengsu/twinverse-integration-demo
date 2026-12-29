"""웹 UI, 비동기 작업 시작, 기관 연결 확인, 실시간 기록을 제공합니다."""

from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from super_agent.supervisor import aarb
from super_agent.supervisor.work_api import Workshop
from super_agent.supervisor.client import ClientMessage, ClientSession, STAGES
from super_agent.supervisor.workflow import SharedTaskState, WorkflowRequest
from agent_shared.config import KAFKA_ROLES, AppConfig
from super_agent.site.check import check as check_visit
from super_agent.supervisor.registry import CapabilityRegistry
from super_agent.supervisor.executor import SupervisorWorkflowExecutor
from super_agent.supervisor.telemetry import _redact


WEB_ROOT = Path(__file__).resolve().parents[2] / "ui"


def validation_details(exc: ValidationError) -> dict[str, Any]:
    """어느 칸이 왜 틀렸는지 화면에 한 줄로 보여 줄 수 있게 풉니다."""
    details = json.loads(exc.json(include_url=False))
    lines = [": ".join(filter(None, [".".join(map(str, item["loc"])), item["msg"].removeprefix("Value error, ")])) for item in details]
    return {"message": "; ".join(lines), "details": details}


class Dashboard:
    def __init__(self, config: AppConfig, registry: CapabilityRegistry, executor: SupervisorWorkflowExecutor) -> None:
        self.config = config
        self.registry = registry
        self.executor = executor
        self.traces = executor.trace_store
        self.workshop = Workshop(config, executor)
        self.running: dict[str, asyncio.Task[SharedTaskState]] = {}
        self.sessions: OrderedDict[str, ClientSession] = OrderedDict()
        self.cancelling: set[str] = set()
        self.kafka_events = None
        self.hub = None

    async def page(self, _: Request) -> HTMLResponse:
        # 대화 방식은 서버 시작 시 검증한 설정만 사용합니다. 모든 진입 주소가 같은 화면을 엽니다.
        html = (WEB_ROOT / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(html.replace("{{supervisor_mode}}", self.config.supervisor.mode),
                            headers={"Cache-Control": "no-store"})

    async def snapshot(self, _: Request) -> JSONResponse:
        snapshot = self.traces.snapshot()
        # 보관 중인 작업에만 Client가 실제로 표시한 답변을 연결합니다.
        # 입력과 경로 좌표는 이미 작업에 있으므로 대화에 중복해서 싣지 않습니다.
        turns = {}
        for session in self.sessions.values():
            for turn in session.turns:
                task_id = turn["task_id"]
                row = self.traces.workflows.get(task_id)
                if row and row["request"]["thread_id"] == session.id:
                    turns[task_id] = {
                        "step": turn["step"], "title": STAGES[turn["step"] - 1][2],
                        "status": turn["status"], "answer": turn.get("answer"),
                        "metrics": turn.get("metrics", []),
                    }
        snapshot["client_turns"] = turns
        snapshot["work_turns"] = self.workshop.turns(self.traces.workflows)
        snapshot["kafka_events"] = self.kafka_events.snapshot() if self.kafka_events else {"enabled": False}
        return JSONResponse(snapshot, headers={"Cache-Control": "no-store"})

    async def kafka_status(self, _: Request) -> JSONResponse:
        return JSONResponse(self.kafka_events.snapshot(include_records=True) if self.kafka_events else {"enabled":False},
                            headers={"Cache-Control":"no-store"})

    async def agents(self, request: Request) -> JSONResponse:
        async def probe(registration: Any) -> dict[str, Any]:
            agent = self.config.require_agent(registration.agent_id)
            url = registration.endpoint.base_url.rstrip("/")
            parsed = urlsplit(url)
            origin = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
            row: dict[str, Any] = {
                "id": registration.agent_id, "name": registration.name,
                "url": url, "capabilities": registration.capabilities,
                "mode": agent.mode, "enabled": registration.enabled,
                "status": "disabled", "latency_ms": None, "card": None, "error": None,
                "transport": registration.endpoint.transport, "health": None,
            }
            if not registration.enabled:
                return row
            endpoint = registration.endpoint
            if endpoint.transport == "kafka" and self.hub is not None:
                # 기관 PC에는 들어가는 포트가 없으므로 Kafka로 물어봅니다.
                row["url"] = endpoint.request_topic
                try:
                    reply = await self.hub.ping(endpoint)
                    row.update(status="online", **_redact({key: reply[key] for key in ("latency_ms", "card", "health")}))
                except Exception as exc:
                    row.update(status="offline", error=str(exc) or type(exc).__name__)
                return row
            started = time.monotonic()
            try:
                # Client construction loads the system trust store on Windows.
                # Keep the event loop responsive during client construction.
                async with await asyncio.to_thread(httpx.AsyncClient, timeout=2.5) as client:
                    health, card = await asyncio.gather(
                        client.get(f"{origin}/health"),
                        client.get(f"{origin}/.well-known/agent-card.json"),
                    )
                health.raise_for_status()
                card.raise_for_status()
                row.update(status="online", latency_ms=round((time.monotonic() - started) * 1000),
                           card=_redact(card.json()), health=_redact(health.json()))
            except Exception as exc:
                row.update(status="offline", error=str(exc) or type(exc).__name__)
            return row

        async def probe_aarb() -> dict[str, Any] | None:
            # 파일 등록 서버는 UNIST의 Kafka 워커와 독립적으로 점검합니다.
            if self.config.supervisor.mode != "autonomous" or not aarb.ready(self.config.unist):
                return None
            started = time.monotonic()
            try:
                await aarb.check(self.config.unist)
            except aarb.UploadError as exc:
                return {"status": "offline", "error": str(exc)}
            return {"status": "online", "latency_ms": round((time.monotonic() - started) * 1000)}

        aarb_status, *rows = await asyncio.gather(probe_aarb(), *(probe(item) for item in self.registry.registrations()))
        rows.insert(0, {
            "id": "supervisor", "name": self.config.supervisor.name,
            "url": str(request.base_url).rstrip("/"), "capabilities": ["direct_agent_task", "manufacturing_pilot_workflow"],
            "mode": "orchestrator", "enabled": True, "status": "online", "latency_ms": 0,
            "card": None, "error": None,
        })
        site = None
        if "unist_task" in self.config.agents:
            site = self.config.unist.model_dump(mode="json", include={"limits", "robot_id", "scene_id", "allow_machine_run"})
        return JSONResponse({"agents": rows, "site": site, "aarb": aarb_status}, headers={"Cache-Control": "no-store"})

    async def preflight(self, request: Request) -> JSONResponse:
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            return JSONResponse({"error": "cross_origin_request"}, status_code=403)
        if self.hub is None or not all(
            role in self.config.agents and self.config.agents[role].transport == "kafka"
            for role in KAFKA_ROLES
        ):
            return JSONResponse({"message": "CAU, SKKU, UNIST의 Kafka 설정을 확인하세요."}, status_code=409)
        report = await check_visit(self.config, True, self.hub)
        return JSONResponse(report, headers={"Cache-Control": "no-store"})

    async def launch(self, request: Request) -> JSONResponse:
        # 대시보드에서 연 서버 자신에게만 작업을 제출합니다.
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            return JSONResponse({"error": "cross_origin_request"}, status_code=403)
        try:
            workflow = WorkflowRequest.model_validate(await request.json())
            if not workflow.global_task_id or not workflow.goal:
                raise ValueError("작업 ID와 목표를 입력하세요.")
        except ValidationError as exc:
            return JSONResponse({"error": "invalid_workflow_request", **validation_details(exc)}, status_code=422)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"error": "invalid_request", "message": str(exc)}, status_code=400)

        task_id = workflow.global_task_id
        if task_id in self.running or task_id in self.traces.workflows or await self.executor.state_store.get(task_id) is not None:
            return JSONResponse({"error": "workflow_already_exists", "global_task_id": task_id}, status_code=409)
        active_ids = {key for key, row in self.traces.workflows.items() if row["status"] == "working"} | set(self.running)
        if len(active_ids) >= self.traces.max_workflows:
            return JSONResponse({"error": "too_many_active_workflows"}, status_code=429)

        self._start(workflow)
        return JSONResponse({"global_task_id": task_id, "status": "accepted"}, status_code=202)

    def _start(self, workflow: WorkflowRequest, session: ClientSession | None = None) -> None:
        """두 화면에서 시작한 작업이 같은 실행기와 취소 경로를 사용합니다."""
        task_id = workflow.global_task_id
        if session:
            session.begin(workflow)

        async def run() -> SharedTaskState:
            state = await self.executor.run(workflow)
            if session:
                await session.finish(workflow, state, self.executor.llm)
            return state

        def finished(task: asyncio.Task[SharedTaskState]) -> None:
            self.running.pop(task_id, None)
            self.cancelling.discard(task_id)
            try:
                task.result()
            except asyncio.CancelledError:
                if session:
                    session.fail("요청을 취소했습니다. 같은 단계에서 다시 보낼 수 있습니다.")
            except Exception as exc:
                message = str(exc) or type(exc).__name__
                if task_id not in self.traces.workflows:
                    self.traces.fail(task_id, message)
                if session:
                    session.fail(message)

        task = asyncio.create_task(run(), name=f"dashboard-{task_id}")
        self.running[task_id] = task
        task.add_done_callback(finished)

    async def client_api(self, request: Request) -> JSONResponse:
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            return JSONResponse({"error": "cross_origin_request"}, status_code=403)

        session_id = request.path_params.get("session_id")
        message = None
        if request.method == "POST" and session_id:
            try:
                message = ClientMessage.model_validate(await request.json())
            except ValidationError as exc:
                return JSONResponse(validation_details(exc), status_code=422)
            except (TypeError, ValueError):
                return JSONResponse({"message": "입력 형식을 확인하세요."}, status_code=400)

        # 마지막 await 이후에 세션과 버전을 확인하고 즉시 실행 중으로 표시합니다.
        if not session_id:
            if len(self.sessions) >= self.traces.max_workflows:
                old = next((key for key, row in self.sessions.items() if not row.busy), None)
                if old is None:
                    return JSONResponse({"message": "작업이 끝난 뒤 다시 시도하세요."}, status_code=429)
                del self.sessions[old]
            session = ClientSession(self.config.unist)
            self.sessions[session.id] = session
        else:
            if session_id not in self.sessions:
                return JSONResponse({"message": "대화가 만료되었습니다. 새 대화를 시작하세요."}, status_code=404)
            session = self.sessions[session_id]
            self.sessions.move_to_end(session_id)

        if message:
            if len(self.running) >= self.traces.max_workflows:
                return JSONResponse({"message": "작업이 끝난 뒤 다시 시도하세요."}, status_code=429)
            try:
                workflow = session.prepare(message)
            except RuntimeError as exc:
                return JSONResponse({"message": str(exc)}, status_code=409)
            except ValueError as exc:
                return JSONResponse({"message": str(exc)}, status_code=422)
            self._start(workflow, session)

        capabilities = self.registry.capability_index()
        configured = all(agent in capabilities.get(capability, []) for agent, capability, _ in STAGES)
        return JSONResponse({**session.snapshot(), "configured": configured},
                            status_code=202 if message else 200, headers={"Cache-Control": "no-store"})

    async def cancel(self, request: Request) -> JSONResponse:
        """대시보드에서 시작한 작업을 멈춥니다. 상대 Agent에 취소를 보내고 확인을 기다리는 일은 작업 쪽에서 합니다."""
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            return JSONResponse({"error": "cross_origin_request"}, status_code=403)
        task_id = request.path_params["global_task_id"]
        task = self.running.get(task_id)
        if task is None:
            for work in self.workshop.sessions.values():
                if work.active_task == task_id:
                    self.workshop.cancel(work.id)
                    return JSONResponse({"global_task_id": task_id, "status": "canceling"}, status_code=202)
            return JSONResponse({"error": "not_running", "message": "진행 중인 작업이 아닙니다."}, status_code=404)
        # 두 번 눌러도 한 번만 취소합니다. 다시 취소하면 정지 확인을 기다리는 일까지 끊깁니다.
        if task_id not in self.cancelling:
            self.cancelling.add(task_id)
            self.traces.emit(task_id, "cancel_requested", source="user", target="supervisor")
            task.cancel()
        return JSONResponse({"global_task_id": task_id, "status": "canceling"}, status_code=202)

    async def events(self, request: Request) -> StreamingResponse:
        try:
            cursor = max(0, int(request.headers.get("last-event-id") or request.query_params.get("after", "0")))
        except ValueError:
            return JSONResponse({"error": "invalid_cursor"}, status_code=400)

        async def stream():
            nonlocal cursor
            heartbeat = time.monotonic()
            yield "retry: 2000\n\n"
            if cursor > self.traces.cursor:
                # 재시작 후 이벤트 번호가 초기화되므로 이전 커서는 버립니다.
                cursor = 0
                yield 'id: 0\ndata: {"kind": "reset"}\n\n'
            while not await request.is_disconnected():
                for event in self.traces.events_since(cursor):
                    cursor = event["id"]
                    # Payloads are fetched through snapshot so a reconnect can recover a complete view.
                    notice = {key: event[key] for key in ("id", "global_task_id", "kind")}
                    yield f"id: {cursor}\ndata: {json.dumps(notice, ensure_ascii=False)}\n\n"
                if time.monotonic() - heartbeat >= 10:
                    heartbeat = time.monotonic()
                    yield ": heartbeat\n\n"
                await asyncio.sleep(0.10)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    async def close(self) -> None:
        await self.workshop.close()
        tasks = list(self.running.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def routes(self) -> list:
        chat_routes = self.workshop.routes() if self.config.supervisor.mode == "autonomous" else [
            Route("/client/api/sessions", self.client_api, methods=["POST"]),
            Route("/client/api/sessions/{session_id:str}", self.client_api, methods=["GET", "POST"]),
        ]
        return [
            Route("/", self.page),
            Route("/dashboard", self.page),
            Route("/client", self.page),
            Route("/dashboard/work", self.page),
            *chat_routes,
            Route("/dashboard/api/snapshot", self.snapshot),
            Route("/dashboard/api/kafka", self.kafka_status),
            Route("/dashboard/api/agents", self.agents),
            Route("/dashboard/api/preflight", self.preflight, methods=["POST"]),
            Route("/dashboard/api/workflows", self.launch, methods=["POST"]),
            Route("/dashboard/api/workflows/{global_task_id:str}/cancel", self.cancel, methods=["POST"]),
            Route("/dashboard/api/events", self.events),
            Mount("/dashboard/assets", StaticFiles(directory=WEB_ROOT), name="dashboard-assets"),
        ]
