"""중앙대 LLM Agent의 답을 공통 공정계획으로 바꾸는 시험."""

from __future__ import annotations

import json
import threading
import unittest
from typing import Any
from unittest.mock import patch

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from agent_shared.config import CauLlmConfig
from cau.backend import CauBackendError
from cau.cau_http_server import make_server
from cau.contracts import ProcessPlanningRequest
from cau.llm_adapter import LlmCauBackend, read_conditions, table_rows
from tests.site_support import free_port, serve


REQUEST = ProcessPlanningRequest(
    request_id="R", global_task_id="T", part_id="part", material="AL6061",
    constraints={"goal": "평면 다듬질 조건을 추천해 주세요.", "equipment_limits": {"max_feed_mm_min": 600, "max_spindle_rpm": 18000}},
)
GOOD = {"spindle_speed_rpm": 6000.0, "feed_rate_mm_min": 480.0}


class TableTests(unittest.TestCase):
    def read(self, table: Any) -> list[dict[str, float]]:
        return [read_conditions(row) for row in table_rows(table)]

    def test_common_table_shapes(self) -> None:
        for table in (
            [{"Spindle speed (rpm)": 6000, "Feed rate (mm/min)": 480}],
            {"spindle_speed_rpm": [6000], "feed_rate_mm_min": [480]},
            {"columns": ["RPM", "Vf"], "rows": [["6,000", "480 mm/min"]]},
            {"headers": ["RPM", "Vf"], "data": [["6000", "480"]]},
            [["n [rev/min]", "feed (mm/min)"], [6000, 480]],
            json.dumps([{"회전수(rpm)": "6000", "이송속도(mm/min)": "480"}]),
            "| 스핀들 회전수 | 이송속도 |\n|---|:---:|\n| 6000 rpm | 480 mm/min |",
        ):
            self.assertEqual(self.read(table), [GOOD], table)

    def test_other_units_are_not_read_as_feed_per_minute(self) -> None:
        for feed in ({"feed (mm/tooth)": 0.05}, {"feed": 0.05}, {"f": 0.1}, {"Feed rate": "0.05 mm/rev"}, {"feed rate (m/min)": 0.48},
                     {"feed rate (mm/min)": "400~600"}, {"feed rate (mm/min)": "480 or 500"}, {"cutting speed (m/min)": 120}, {"feed rate": True}):
            self.assertEqual(self.read([{"rpm": 6000, **feed}]), [{}], feed)

    def test_unreadable_tables_are_empty(self) -> None:
        for table in (None, "", "조건을 찾지 못했습니다.", "[broken", 3, [], {}, [1, 2]):
            self.assertEqual([row for row in self.read(table) if row], [], table)


class LlmBackendTests(unittest.IsolatedAsyncioTestCase):
    async def ask(self, answer: Any, status: int = 200) -> tuple[Any, dict[str, Any]]:
        """answer로 답하는 중앙대 Agent를 켜고 공정계획을 요청합니다."""
        seen: dict[str, Any] = {}

        async def reply(request: Any) -> JSONResponse:
            seen.update(await request.json())
            return JSONResponse(answer, status_code=status)

        port = free_port()
        async with serve(Starlette(routes=[Route("/", reply, methods=["POST"])]), port):
            return await LlmCauBackend(CauLlmConfig(target=f"http://127.0.0.1:{port}")).create_process_plan(REQUEST), seen

    async def test_first_row_inside_the_limits_is_used(self) -> None:
        plan, seen = await self.ask({"messages": ["추천 조건입니다."], "metadata": {}, "table": [{"rpm": 9000, "Vf": 1200}, {"rpm": 6000, "Vf": 480}]})
        values = plan.operations[0].parameters
        self.assertEqual((values["spindle_speed_rpm"], values["feed_rate_mm_min"], values["candidates"]), (6000, 480, 2))
        self.assertEqual((values["source"], plan.deterministic), ("중앙대 LLM Agent", False))
        self.assertEqual(seen["thread_id"], "T")
        self.assertIn("600 mm/min 이하", seen["message"])
        self.assertIn("AL6061", seen["message"])

    async def test_unusable_answers_say_why(self) -> None:
        for answer, status, reason in (
            ({"messages": [], "table": [{"날당 이송": 0.05, "rpm": 6000}]}, 200, "받은 열: 날당 이송, rpm"),
            ({"messages": ["모르겠습니다."]}, 200, "표 없음"),
            (["목록"], 200, "messages, metadata, table이 든 JSON"),
            ({"error": "API key missing"}, 500, "500 오류로 답했습니다.*API key missing"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(CauBackendError, reason):
                await self.ask(answer, status)

    async def test_small_server_for_cau_environment(self) -> None:
        """중앙대 PC에서 켜는 cau_http_server.py가 LangChain 메시지와 pandas 표를 그대로 넘겨주는지 봅니다."""
        class Message:
            type, content = "ai", "추천 조건입니다."

        class Table:
            columns = ["rpm", "Vf"]

            def to_dict(self, _: str) -> list[dict[str, Any]]:
                return [{"rpm": 6000, "Vf": 480}]

        async def agent(thread_id: str, message: str) -> dict[str, Any]:
            if thread_id == "BAD":
                raise RuntimeError("API key missing")
            return {"messages": [Message()], "metadata": {"model": object()}, "table": Table()}

        with make_server(agent, 0) as server, patch("traceback.print_exc"):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            backend = LlmCauBackend(CauLlmConfig(target=f"http://127.0.0.1:{server.server_address[1]}"))
            plans = [await backend.create_process_plan(REQUEST) for _ in range(2)]
            with self.assertRaisesRegex(CauBackendError, "API key missing"):
                await backend.create_process_plan(REQUEST.model_copy(update={"global_task_id": "BAD"}))
            server.shutdown()
        self.assertEqual([plan.operations[0].parameters["feed_rate_mm_min"] for plan in plans], [480, 480])
        self.assertEqual(plans[0].operations[0].description, "추천 조건입니다.")


if __name__ == "__main__":
    unittest.main()
