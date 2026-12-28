"""웹 UI, 비동기 작업 시작, 기관 연결 확인, 실시간 기록을 제공합니다."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import mimetypes
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles

from super_agent.supervisor import aarb
from super_agent.supervisor.agent import Work
from super_agent.supervisor.workflow import WorkflowRequest
from agent_shared.config import AppConfig
from super_agent.site.check import check as check_visit
from super_agent.supervisor.registry import CapabilityRegistry
from super_agent.supervisor.executor import SupervisorWorkflowExecutor
from super_agent.supervisor.telemetry import _redact
from super_agent.supervisor.show_camera import ShowCamera
from super_agent.supervisor.unity_preview import UnityPreviewError


WEB_ROOT = Path(__file__).resolve().parents[2] / "ui"
# 일부 Windows에서는 .js가 text/plain으로 등록되어 있어 브라우저가 3D 화면의 모듈을 거절합니다.
mimetypes.add_type("text/javascript", ".js")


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
        self.running: dict[str, asyncio.Task[None]] = {}
        self.cancelling: set[str] = set()
        self.kafka_events = None
        self.hub = None
        self.camera = ShowCamera()
        self.work = Work(config, executor)
        self.work_turn: asyncio.Task[None] | None = None

    async def show(self, request: Request) -> FileResponse | JSONResponse:
        if not self.camera.key or not request.client or request.client.host not in {"127.0.0.1", "::1"}:
            return JSONResponse({"error": "Start the local view with demo.cmd show."}, status_code=404)
        return FileResponse(WEB_ROOT / "show.html", headers={"Cache-Control": "no-cache"})

    async def page(self, _: Request) -> FileResponse:
        return FileResponse(WEB_ROOT / "index.html", headers={"Cache-Control": "no-cache"})

    async def snapshot(self, _: Request) -> JSONResponse:
        return JSONResponse({**self.traces.snapshot(), "unity_runtime": self.executor.unity_previews.health(),
                             "kafka_events":self.kafka_events.snapshot() if self.kafka_events else {"enabled":False}}, headers={"Cache-Control": "no-store"})

    async def kafka_status(self, _: Request) -> JSONResponse:
        return JSONResponse(self.kafka_events.snapshot(include_records=True) if self.kafka_events else {"enabled":False},
                            headers={"Cache-Control":"no-store"})

    @staticmethod
    def _local_runtime(request: Request) -> bool:
        # Unity 브리지는 현재 Supervisor와 같은 PC에서만 호출하도록 제한합니다.
        return request.client is not None and request.client.host in {"127.0.0.1", "::1"} and not request.headers.get("origin")

    async def unity_job(self, request: Request) -> JSONResponse:
        if not self._local_runtime(request):
            return JSONResponse({"error": "local_runtime_required"}, status_code=403)
        self.executor.unity_previews.heartbeat(request.query_params.get("scene", "Unity"))
        return JSONResponse({"job": self.executor.unity_previews.next_job(), "session_id": self.executor.unity_previews.session_id}, headers={"Cache-Control": "no-store"})

    async def unity_report(self, request: Request) -> JSONResponse:
        if not self._local_runtime(request):
            return JSONResponse({"error": "local_runtime_required"}, status_code=403)
        try:
            result = self.executor.unity_previews.report(await request.json())
        except (UnityPreviewError, ValueError, TypeError, AttributeError) as exc:
            return JSONResponse({"error": "invalid_unity_report", "message": str(exc)}, status_code=400)
        self.executor.unity_previews.heartbeat("SKKU_RobotRoom")
        return JSONResponse(result)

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
                # Keep the live camera and control events flowing while that runs.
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

        rows = await asyncio.gather(*(probe(item) for item in self.registry.registrations()))
        rows.insert(0, {
            "id": "supervisor", "name": self.config.supervisor.name,
            "url": str(request.base_url).rstrip("/"), "capabilities": ["direct_agent_task", "manufacturing_pilot_workflow"],
            "mode": "orchestrator", "enabled": True, "status": "online", "latency_ms": 0,
            "card": None, "error": None,
        })
        unist = self.config.unist
        site = {**unist.model_dump(mode="json", include={"limits", "robot_id", "scene_id", "unity_transport"}), "aarb": aarb.ready(unist)} if (
            "unist_task" in self.config.agents or unist.unity_transport == "gcode") else None
        return JSONResponse({"agents": rows, "site": site}, headers={"Cache-Control": "no-store"})

    async def preflight(self, request: Request) -> JSONResponse:
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            return JSONResponse({"error": "cross_origin_request"}, status_code=403)
        if self.hub is None or not all(
            role in self.config.agents and self.config.agents[role].transport == "kafka"
            for role in ("cau_process", "unist_task")
        ):
            return JSONResponse({"message": "방문용 Kafka 설정을 확인하세요."}, status_code=409)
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

        async def execute() -> None:
            # HTTP 응답은 즉시 반환하고, 실제 A2A 호출은 백그라운드 작업에서 진행합니다.
            try:
                await self.executor.run(workflow)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # run()이 이미 남긴 실패 기록을 중복 생성하지 않습니다.
                if task_id not in self.traces.workflows:
                    self.traces.fail(task_id, str(exc) or type(exc).__name__)
            finally:
                self.running.pop(task_id, None)
                self.cancelling.discard(task_id)

        self.running[task_id] = asyncio.create_task(execute(), name=f"dashboard-{task_id}")
        return JSONResponse({"global_task_id": task_id, "status": "accepted"}, status_code=202)

    async def cancel(self, request: Request) -> JSONResponse:
        """대시보드에서 시작한 작업을 멈춥니다. 상대 Agent에 취소를 보내고 확인을 기다리는 일은 작업 쪽에서 합니다."""
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            return JSONResponse({"error": "cross_origin_request"}, status_code=403)
        task_id = request.path_params["global_task_id"]
        task = self.running.get(task_id)
        if task is None:
            return JSONResponse({"error": "not_running", "message": "진행 중인 작업이 아닙니다."}, status_code=404)
        # 두 번 눌러도 한 번만 취소합니다. 다시 취소하면 정지 확인을 기다리는 일까지 끊깁니다.
        if task_id not in self.cancelling:
            self.cancelling.add(task_id)
            self.traces.emit(task_id, "cancel_requested", source="user", target="supervisor")
            task.cancel()
        return JSONResponse({"global_task_id": task_id, "status": "canceling"}, status_code=202)

    async def upload(self, request: Request) -> JSONResponse:
        """사람이 대시보드에서 누를 때만, 끝난 작업의 G-code를 UNIST의 AARB 서버에 올립니다."""
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            return JSONResponse({"error": "cross_origin_request"}, status_code=403)
        task_id, unist = request.path_params["global_task_id"], self.config.unist
        state = await self.executor.state_store.get(task_id)
        text = state.artifacts.get("surface_path", {}).get("gcode") if state else None
        if not text or not aarb.ready(unist):
            return JSONResponse({"error": "nothing_to_upload", "message": "올릴 G-code나 AARB 주소, 토큰이 없습니다."}, status_code=409)
        name = re.sub(r"[^0-9A-Za-z._-]", "_", task_id)[:100] + ".nc"
        return await self._send_to_aarb(task_id, name, text, "grinding")

    async def _send_to_aarb(self, task_id: str, name: str, text: str, process: str) -> JSONResponse:
        unist = self.config.unist
        # 내용이 같은 파일은 서버 목록에 새로 나오지 않아, 파일 이름을 주석 한 줄로 넣습니다.
        text = text.replace("G17\n", f"G17\n({name})\n", 1)
        step = {"capability": "gcode_upload", "data": {"method": "POST", "url": f"{unist.aarb_url}/api/twin/gcode"}}
        self.traces.emit(task_id, "http_request", source="supervisor", target="unist_task", **step)
        try:
            result = await aarb.upload(unist, name, text, process)
        except aarb.UploadError as exc:
            self.traces.emit(task_id, "http_response", source="unist_task", target="supervisor", status="failed",
                             capability="gcode_upload", data={**step["data"], "error": str(exc)})
            return JSONResponse({"error": "upload_failed", "message": str(exc)}, status_code=502)
        self.traces.set_state(await self.executor.state_store.save_artifact(task_id, "aarb_upload", result))
        self.traces.emit(task_id, "http_response", source="unist_task", target="supervisor", status="completed",
                         capability="gcode_upload", data={**step["data"], "body": result})
        self.traces._record(task_id)
        return JSONResponse(result)

    async def work_page(self, _: Request) -> FileResponse:
        return FileResponse(WEB_ROOT / "work.html", headers={"Cache-Control": "no-cache"})

    async def work_state(self, request: Request) -> JSONResponse:
        """대화와 마지막 결과. 화면이 본 뒤로(seen) 바뀐 것이 생길 때까지 20초까지 기다렸다가 답하고, 이미 가진 결과(have)는 다시 보내지 않습니다."""
        work = self.work

        def stamp() -> str:
            now = [work.lines, work.table, work.uploads, work.busy, work.plan and work.plan["plan_id"]]
            return hashlib.sha1(json.dumps(now, default=str).encode()).hexdigest()[:12]

        for _ in range(200):
            if stamp() != request.query_params.get("seen") or await request.is_disconnected():
                break
            await asyncio.sleep(0.1)
        plan = work.plan
        return JSONResponse({
            "stamp": stamp(),
            "id": work.id, "busy": work.busy, "lines": work.lines, "table": work.table, "uploads": work.uploads,
            "plan_id": plan and plan["plan_id"], "plan": None if plan is None or plan["plan_id"] == request.query_params.get("have") else plan,
            "model": work.llm.model if work.llm.ready else "", "aarb": aarb.ready(self.config.unist),
            "via": "Kafka" if any(agent.transport == "kafka" for agent in self.config.agents.values()) else "HTTP",
        }, headers={"Cache-Control": "no-store"})

    async def work_picture(self, request: Request) -> Response:
        """Supervisor가 확인할 때 본 그림(위에서 본 모습)."""
        images = self.work.pictures.get(request.query_params.get("plan", ""))
        return Response(base64.b64decode(images[0].partition(",")[2]), media_type="image/jpeg", headers={"Cache-Control": "max-age=3600"}) if images else Response(status_code=404)

    async def work_action(self, request: Request) -> JSONResponse:
        """say: 지시하기, picture: 화면의 3D 그림 전하기, reset: 새 대화, upload: 마지막 G-code를 사람이 눌러 올리기."""
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            return JSONResponse({"error": "cross_origin_request"}, status_code=403)
        work, action = self.work, request.path_params["action"]
        try:
            given = await request.json()
            text = str(given.get("text", "")).strip()[:2000]
        except (ValueError, AttributeError):
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if action == "picture":
            work.show(str(given.get("plan_id")), given.get("images"))
            return JSONResponse({"id": work.id}, status_code=202)
        if work.busy:
            return JSONResponse({"error": "busy", "message": "앞의 지시를 처리하고 있습니다."}, status_code=409)
        if action == "say" and text:
            work.busy = True
            self.work_turn = asyncio.create_task(work.turn(text), name="work")
        elif action == "reset":
            work.reset()
        elif action == "upload" and work.plan and work.plan["possible"] and aarb.ready(self.config.unist):
            lifted, task_id = given.get("lifted") is not False, work.plan["global_task_id"]
            name = f"{task_id}{'-test' if lifted else ''}.nc"
            response = await self._send_to_aarb(task_id, name, work.plan["lifted_gcode" if lifted else "gcode"], "milling")
            if response.status_code == 200:
                work.uploads.append({"plan_id": work.plan["plan_id"], "lifted": lifted, "name": name})
            return response
        else:
            return JSONResponse({"error": "invalid_action", "message": "지금은 할 수 없습니다."}, status_code=400)
        return JSONResponse({"id": work.id}, status_code=202)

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
        await self.camera.close()
        tasks = [*self.running.values(), *([self.work_turn] if self.work_turn else [])]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.work.llm.client is not None:
            await self.work.llm.client.aclose()

    def routes(self) -> list:
        return [
            Route("/", self.page),
            Route("/dashboard", self.page),
            Route("/dashboard/show", self.show),
            # 가공 작업실은 G-code를 넘기는 구성(.\demo.cmd gcode)에서만 엽니다.
            *([Route("/dashboard/work", self.work_page), Route("/dashboard/api/work", self.work_state),
               Route("/dashboard/api/work/picture", self.work_picture, methods=["GET"]),
               Route("/dashboard/api/work/{action:str}", self.work_action, methods=["POST"])] if self.config.unist.unity_transport == "gcode" else []),
            WebSocketRoute("/dashboard/api/show/camera", self.camera.stream),
            Route("/dashboard/api/snapshot", self.snapshot),
            Route("/dashboard/api/kafka", self.kafka_status),
            Route("/dashboard/api/agents", self.agents),
            Route("/dashboard/api/preflight", self.preflight, methods=["POST"]),
            Route("/dashboard/api/workflows", self.launch, methods=["POST"]),
            Route("/dashboard/api/workflows/{global_task_id:str}/cancel", self.cancel, methods=["POST"]),
            Route("/dashboard/api/workflows/{global_task_id:str}/upload", self.upload, methods=["POST"]),
            Route("/dashboard/api/events", self.events),
            Route("/dashboard/api/unity/job", self.unity_job),
            Route("/dashboard/api/unity/report", self.unity_report, methods=["POST"]),
            Mount("/dashboard/assets", StaticFiles(directory=WEB_ROOT), name="dashboard-assets"),
        ]
