"""가공 작업실의 대화별 수명 주기와, UNIST에 보내기 전의 확인을 관리합니다."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agent_shared.config import AppConfig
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
            for index, line in enumerate(work.lines):
                if line["who"] == "user":
                    number, text = number + 1, line["text"]
                elif line.get("task_id") in workflows:
                    entry = {"session": work.id, "number": number, "text": text}
                    if line.get("agent") == "cau_process" and index + 1 < len(work.lines):
                        next_line = work.lines[index + 1]
                        if next_line.get("by") == "전달":
                            entry["relay"] = next_line["text"]
                    result[line["task_id"]] = entry
        return result

    def status(self, work: Work, have: str | None = None) -> dict[str, Any]:
        plan = work.plan
        plan_id = plan and plan["plan_id"]
        return {
            "id": work.id, "revision": work.revision, "busy": work.busy,
            "lines": [self.so_far(line) for line in work.lines], "table": work.table,
            "plan_id": plan_id, "plan": None if plan_id == have else plan,
            "reviewed": work.review_ready, "offer": work.offer,
            "practice": bool(work.cau and work.cau["from"] == PRACTICE),
            "model": work.llm.model if work.llm.ready else "",
            "has_cau": work.has_cau, "has_unist": work.has_unist, "can_send": work.has_unist and work.has_token,
            "dispatched": sorted(work.dispatched),
        }

    def so_far(self, line: dict[str, Any]) -> dict[str, Any]:
        """UNIST는 가공이 끝나기 전에도 말합니다. 아직 끝나지 않은 줄에 지금까지 온 말을 넣습니다."""
        if line.get("agent") != "unist_task" or line["state"] != "working":
            return line
        said = [event["data"]["message"] for event in self.executor.trace_store.events
                if event["global_task_id"] == line["task_id"] and event["kind"] == "task_progress"]
        return {**line, "text": said[-1]} if said else line

    async def handle(self, request: Request) -> JSONResponse:
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            return reply({"error": "cross_origin_request"}, 403)
        sid = request.path_params.get("session")
        if not sid:
            old = None
            if len(self.sessions) >= self.limit:
                key = next((k for k, w in self.sessions.items() if not w.busy), None)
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
        if action == "confirm":
            # 확인 창의 대답입니다. 화면은 예, 아니요만 보내고, 보낼 말과 파일은 서버에 있는 것을 씁니다.
            if (not work.offer or not work.click or work.click.done() or set(given) != {"id", "yes"}
                    or given["id"] != work.offer["id"] or type(given["yes"]) is not bool):
                return reply({"message": "보낼 내용이 바뀌었습니다. 대화를 다시 확인하세요."}, 409)
            work.offer = None
            work.click.set_result(given["yes"])
            return reply({"id": sid}, 202)
        if work.busy:
            return reply({"message": "이전 요청을 처리하고 있습니다."}, 409)
        if action not in ("say", "offer"):
            return reply({"message": "지원하지 않는 요청입니다."}, 400)
        if type(given.get("revision")) is not int or given["revision"] != work.revision:
            return reply({"message": "진행 상태가 변경되었습니다. 대화를 다시 확인하세요."}, 409)
        kind = None
        if action == "offer":
            # G-code 탭에서는 현재 보고 있는 계획과 파일 종류만 받습니다. 승인은 별도 confirm으로 받습니다.
            kind = given.get("kind")
            if set(given) != {"revision", "plan_id", "kind"} or kind not in ("real", "lifted"):
                return reply({"message": "전송할 파일 종류를 확인하세요."}, 422)
            if not work.plan or given["plan_id"] != work.plan["plan_id"]:
                return reply({"message": "가공 계획이 변경되었습니다. 파일을 다시 확인하세요."}, 409)
            text = ("가공용" if kind == "real" else "시험용") + " G-code를 UNIST에 보내 주세요."
        else:
            text = given.get("text")
            if not isinstance(text, str) or len(text) > 2000 or not text.strip():
                return reply({"message": "지시를 2,000자 이내로 입력하세요."}, 422)
        work.busy = True
        task = asyncio.create_task(work.turn(text, file_kind=kind), name=sid)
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

    async def close(self) -> None:
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for work in self.sessions.values():
            if work.llm.client:
                await work.llm.client.aclose()
