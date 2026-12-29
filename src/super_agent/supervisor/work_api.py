"""가공 작업실의 대화별 수명 주기와 명시적인 G-code 등록을 관리합니다."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agent_shared.config import AppConfig
from super_agent.supervisor import aarb
from super_agent.supervisor.agent import PRACTICE, Work
from super_agent.supervisor.executor import SupervisorWorkflowExecutor


def reply(data: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})


class Workshop:
    def __init__(self, config: AppConfig, executor: SupervisorWorkflowExecutor) -> None:
        self.config, self.executor = config, executor
        self.sessions: OrderedDict[str, Work] = OrderedDict()
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.limit = min(32, executor.trace_store.max_workflows)

    def routes(self) -> list[Route]:
        root = "/dashboard/api/work"
        return [
            Route(root, self.handle, methods=["POST"]),
            Route(root + "/{session:str}", self.handle, methods=["GET"]),
            Route(root + "/{session:str}/{action:str}", self.handle, methods=["POST"]),
        ]

    def turns(self, workflows: dict) -> dict:
        """대시보드의 기관별 작업을 사용자가 보낸 하나의 지시로 묶습니다."""
        result = {}
        for work in self.sessions.values():
            number, text = 0, ""
            for line in work.lines:
                if line["who"] == "user":
                    number, text = number + 1, line["text"]
                elif line.get("task_id") in workflows:
                    result[line["task_id"]] = {"session": work.id, "number": number, "text": text}
        return result

    def status(self, work: Work, have: str | None = None) -> dict[str, Any]:
        plan = work.plan
        plan_id = plan and plan["plan_id"]
        return {
            "id": work.id, "revision": work.revision, "busy": work.busy, "uploading": work.uploading,
            "lines": work.lines, "table": work.table, "uploads": work.uploads,
            "plan_id": plan_id, "plan": None if plan_id == have else plan,
            "reviewed": bool(plan_id and work.reviewed == plan_id and work.plan_revision == work.revision), "offer": work.offer,
            "practice": bool(work.cau and work.cau["from"] == PRACTICE),
            "model": work.llm.model if work.llm.ready else "",
            "aarb": aarb.ready(self.config.unist), "has_cau": work.has_cau,
        }

    async def handle(self, request: Request) -> JSONResponse:
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            return reply({"error": "cross_origin_request"}, 403)
        sid = request.path_params.get("session")
        if not sid:
            old = None
            if len(self.sessions) >= self.limit:
                key = next((k for k, w in self.sessions.items() if not w.busy and not w.uploading), None)
                if key is None:
                    return reply({"message": "작업실에 진행 중인 요청이 많습니다."}, 429)
                old = self.sessions.pop(key)
            work = Work(self.config, self.executor)
            self.sessions[work.id] = work
            if old and old.llm.client:
                await old.llm.client.aclose()
            return reply(self.status(work), 201)
        if request.method == "POST":
            try:
                given = await request.json()
                if not isinstance(given, dict):
                    raise ValueError
            except ValueError:
                return reply({"message": "요청 형식을 확인하세요."}, 400)
        work = self.sessions.get(sid)
        if not work:
            return reply({"message": "작업실 대화가 만료되었습니다."}, 404)
        self.sessions.move_to_end(sid)
        if request.method == "GET":
            return reply(self.status(work, request.query_params.get("have")))
        action = request.path_params["action"]
        if action == "picture":
            if work.llm.ready:
                work.show(given.get("plan_id"), given.get("images"))
            return reply({"id": sid}, 202)
        if action == "cancel":
            self.cancel(sid)
            return reply({"id": sid}, 202)
        if work.busy or work.uploading:
            return reply({"message": "이전 요청을 처리하고 있습니다."}, 409)
        if action == "upload":
            return await self.upload(work, given)
        if action != "say":
            return reply({"message": "지원하지 않는 요청입니다."}, 400)
        text = given.get("text")
        if not isinstance(text, str) or not (0 < len(text.strip()) <= 2000):
            return reply({"message": "지시를 2,000자 이내로 입력하세요."}, 422)
        if type(given.get("revision")) is not int or given["revision"] != work.revision:
            return reply({"message": "진행 상태가 변경되었습니다. 대화를 다시 확인하세요."}, 409)
        work.busy = True
        task = asyncio.create_task(work.turn(text.strip()), name=sid)
        self.tasks[sid] = task

        def finished(done: asyncio.Task[None]) -> None:
            if self.tasks.get(sid) is done:
                self.tasks.pop(sid)
                work.busy = False

        task.add_done_callback(finished)
        return reply({"id": sid, "busy": True}, 202)

    def cancel(self, sid: str) -> None:
        task = self.tasks.get(sid)
        if task and not task.cancelling():
            task.cancel()

    async def upload(self, work: Work, given: dict) -> JSONResponse:
        # 클라이언트는 파일 내용을 보낼 수 없습니다. 검토한 서버 결과만 사용합니다.
        plan, lifted = work.plan, given.get("lifted")
        if not plan or not plan["possible"] or type(lifted) is not bool or given.get("confirm") is not True:
            return reply({"message": "파일을 선택하고 등록을 확인하세요."}, 400)
        if work.plan_revision != work.revision or given.get("plan_id") != plan["plan_id"]:
            return reply({"message": "계획이 변경되었습니다. 다시 확인하세요."}, 409)
        if reason := work.why_not_upload(lifted):
            return reply({"message": reason}, 409)
        work.uploading, work.offer = True, None
        name, kind = plan["names"]["lifted" if lifted else "real"], "시험용" if lifted else "가공용"
        try:
            result = await aarb.upload(self.config.unist, name, plan["lifted_gcode" if lifted else "gcode"], "milling")
            work.uploads.append({"plan_id": work.reviewed, "lifted": lifted, "name": name})
            # UNIST Agent가 답한 것이 아니므로 UNIST의 말로 보이지 않게 합니다.
            after = "공구가 판에 닿지 않고 잘 지나가면 말씀해 주세요. 가공용도 올려 드리겠습니다." if lifted else "실제 스핀들은 현장에서 켜고 꺼 주시고, 이상이 보이면 바로 멈춰 주세요."
            work.lines.append({"who": "supervisor", "by": "규칙", "text": f"{kind} G-code를 UNIST 시스템에 올렸고, 보낸 그대로 도착한 것도 확인했습니다. 이제 UNIST Agent가 이어서 처리합니다. {after}"})
            work.memory.append({"role": "user", "content": f"[화면에서 온 자료] 사용자가 {kind} G-code를 UNIST에 올렸고, 올라간 내용이 보낸 것과 같습니다."})
            return reply(result)
        except aarb.UploadError as exc:
            return reply({"message": str(exc)}, 502)
        finally:
            work.uploading = False

    async def close(self) -> None:
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for work in self.sessions.values():
            if work.llm.client:
                await work.llm.client.aclose()
