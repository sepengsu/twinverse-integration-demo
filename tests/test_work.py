"""대화로 일하는 Supervisor 시험. 중앙대와 성균관대 Agent는 실제로 켜고, LLM은 정해진 답을 하는 대역을 씁니다."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import unittest
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import patch

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from super_agent.supervisor import agent
from super_agent.supervisor.rules import read_wishes
from tests.site_support import free_port, serve
from tests.test_gcode import gcode_site


PICTURE = "data:image/jpeg;base64," + base64.b64encode(b"picture").decode()


class Desk:
    """화면이 하는 일을 대신합니다. camera가 참이면 새 결과가 나올 때마다 3D 그림을 찍어 보냅니다."""

    def __init__(self, client: httpx.AsyncClient, camera: bool = True) -> None:
        self.client, self.camera, self.seen = client, camera, ""

    async def say(self, text: str) -> dict[str, Any]:
        response = await self.client.post("/dashboard/api/work/say", json={"text": text})
        assert response.status_code == 202, response.text
        state: dict[str, Any] = {}
        while True:  # 화면처럼, 바뀐 것이 생길 때까지 기다렸다가 받습니다.
            state = (await self.client.get("/dashboard/api/work", params={"seen": state.get("stamp", "")})).json()
            if self.camera and state["model"] and state["plan_id"] and state["plan_id"] != self.seen and state["plan"]["possible"]:
                self.seen = state["plan_id"]
                await self.client.post("/dashboard/api/work/picture", json={"plan_id": "SLOT-OLD", "images": [PICTURE]})  # 지난 결과의 그림은 버립니다.
                await self.client.post("/dashboard/api/work/picture", json={"plan_id": self.seen, "images": [PICTURE, PICTURE]})
            if not state["busy"]:
                return state


def called(state: dict[str, Any]) -> list[str]:
    """마지막 지시 뒤에 부른 Agent."""
    return [line["agent"] for line in latest(state) if line["agent"] != "supervisor"]


def latest(state: dict[str, Any]) -> list[dict[str, Any]]:
    """마지막 지시 뒤에 화면에 남은 일. supervisor는 결과를 확인한 줄입니다."""
    last = max(index for index, line in enumerate(state["lines"]) if line["who"] == "user")
    return [line for line in state["lines"][last:] if line["who"] == "agent"]


def pictures(request: dict[str, Any]) -> int:
    """LLM에 보낸 요청에 든 그림 수"""
    return sum(part["type"] == "image_url" for message in request["messages"] if isinstance(message.get("content"), list) for part in message["content"])


def sources(state: dict[str, Any]) -> dict[str, str]:
    return {row["key"]: row["from"] for row in state["table"]}


@contextlib.asynccontextmanager
async def desk(answers: list[dict[str, Any]] | None = None, cau: dict[str, Any] | None = None, camera: bool = True, blind: bool = False, **unist: Any) -> AsyncIterator[tuple[Desk, list[dict[str, Any]]]]:
    """answers를 주면 LLM 대역이 차례로 그 답을 합니다. 없으면 LLM 없이 규칙으로 움직입니다. cau는 중앙대 Agent가 할 답이고, blind는 그림을 못 읽는 LLM입니다."""
    asked: list[dict[str, Any]] = []

    async def complete(request: Request) -> Response:
        body = await request.json()
        if blind and pictures(body):
            return JSONResponse({"error": "No endpoints found that support image input"}, status_code=404)
        asked.append({**body, "authorization": request.headers["authorization"]})
        return JSONResponse({"choices": [{"message": {"role": "assistant", **answers.pop(0)}}]}) if answers else JSONResponse({"error": "busy"}, status_code=503)

    async def advise(request: Request) -> Response:
        return JSONResponse(cau)

    port = free_port()
    address = f"http://127.0.0.1:{port}"
    changes: dict[str, Any] = {"llm": {"supervisor_agent_url": address, "keys": {"openrouter": "test-key"} if answers is not None else {}}}
    if cau:
        changes["cau"] = {"backend": {"type": "llm"}, "llm": {"target": f"{address}/cau"}}
    helpers = Starlette(routes=[Route("/chat/completions", complete, methods=["POST"]), Route("/cau", advise, methods=["POST"])])
    async with serve(helpers, port), gcode_site(unist, **changes) as client:
        with patch.object(agent, "PICTURE_WAIT", 5.0 if camera else 0.1):
            yield Desk(client, camera), asked


def use(name: str, **given: Any) -> dict[str, Any]:
    return {"content": None, "tool_calls": [{"id": f"call-{name}", "type": "function", "function": {"name": name, "arguments": json.dumps(given)}}]}


class RuleTests(unittest.IsolatedAsyncioTestCase):
    def test_reads_numbers_from_korean(self) -> None:
        for text, expected in {
            "6 mm 엔드밀로 슬롯 세 개, 깊이 1 mm": {"tool_diameter_mm": 6, "slot_count": 3, "depth_mm": 1},
            "D8 공구로 두 줄, 0.5미리 깊이, 가로로": {"tool_diameter_mm": 8, "slot_count": 2, "depth_mm": 0.5, "direction": "y"},
            "절입 깊이 0.2로 하고 슬롯 깊이는 2mm": {"step_down_mm": 0.2, "depth_mm": 2},
            "12,000 rpm에 F480, 슬롯 폭 10mm, 간격 15로": {"spindle_speed_rpm": 12000, "feed_rate_mm_min": 480, "slot_width_mm": 10, "pitch_mm": 15},
            "AL6061 판재에 방열용 홈을 파줘": {},
        }.items():
            with self.subTest(text=text):
                self.assertEqual(read_wishes(text), expected)

    async def test_picks_only_the_agents_each_instruction_needs(self) -> None:
        async with desk() as (work, _):
            first = await work.say("6 mm 엔드밀로 슬롯 3개 파줘")
            check = latest(first)[-1]
            self.assertEqual((check["agent"], check["state"], check["picture"]), ("supervisor", "done", None))
            self.assertEqual((check["values"][0], check["via"], check["by"]), (["슬롯", "3개"], "실측", "규칙"))
            self.assertEqual(called(first), ["cau_process", "skku_robot"])
            self.assertTrue(first["plan"]["possible"])
            who = sources(first)
            self.assertEqual((who["tool_diameter_mm"], who["slot_count"], who["depth_mm"], who["spindle_speed_rpm"], who["length_mm"]),
                             ("사용자", "사용자", "Supervisor", "연습용", "성균관대"))
            # 연습용 숫자의 이송 800은 UNIST 상한 600으로 낮춥니다.
            feed = next(row for row in first["table"] if row["key"] == "feed_rate_mm_min")
            self.assertEqual(feed["value"], "600 mm/min")
            self.assertIn("800", feed["note"])
            self.assertIn("공정조건은 연습용", first["lines"][-1]["text"])
            self.assertIn("임의로 정한 값: 깊이", first["lines"][-1]["text"])

            more = await work.say("5개로 늘려줘")
            self.assertEqual((called(more), len(more["plan"]["slots"]), more["plan"]["input"]["tool_diameter_mm"]), (["skku_robot"], 5, 6))
            material = await work.say("재질을 SUS304로 바꾸면?")
            self.assertEqual(called(material), ["cau_process", "skku_robot"])

    async def test_uses_the_table_of_the_real_cau_agent(self) -> None:
        table = [{"조건": "A", "공구 직경(mm)": 8, "회전수(rpm)": 9000, "이송속도(mm/min)": 480, "절입 깊이(mm)": 0.4}]
        async with desk(cau={"messages": [{"content": "8 mm 공구를 추천합니다."}], "metadata": {}, "table": table}) as (work, _):
            state = await work.say("슬롯 2개, 깊이 1 mm")
        job, who = state["plan"]["input"], sources(state)
        self.assertEqual((job["tool_diameter_mm"], job["spindle_speed_rpm"], job["feed_rate_mm_min"], job["step_down_mm"]), (8, 9000, 480, 0.4))
        self.assertEqual({who[key] for key in ("tool_diameter_mm", "spindle_speed_rpm", "feed_rate_mm_min", "step_down_mm")}, {"중앙대"})
        self.assertNotIn("연습용", state["lines"][-1]["text"])
        self.assertIn("공구 설정을 8 mm로", state["lines"][-1]["text"])

    async def test_synthetic_conditions_make_no_gcode(self) -> None:
        async with gcode_site(cau={"backend": {"type": "demo"}}) as client:
            state = await Desk(client).say("슬롯 3개, 깊이 1 mm")
        self.assertEqual((called(state), state["plan"]), (["cau_process"], None))
        self.assertIn("합성 조건", state["lines"][-1]["text"])

    async def test_asks_before_changing_what_the_user_decided(self) -> None:
        async with desk() as (work, _):
            long = await work.say("슬롯 3개, 길이 120 mm, 깊이 1 mm")
            self.assertFalse(long["plan"]["possible"])
            self.assertIn("99 mm", long["lines"][-1]["text"])
            self.assertTrue(long["lines"][-1]["text"].endswith("진행할까요?"))
            agreed = await work.say("이 값으로 진행")
            self.assertEqual((agreed["plan"]["possible"], agreed["plan"]["input"]["length_mm"]), (True, 99))
            again = await work.say("길이 200")
            self.assertFalse(again["plan"]["possible"])
            other = await work.say("그럼 90으로 해줘")
            self.assertEqual((other["plan"]["possible"], other["plan"]["input"]["length_mm"]), (True, 90))
            vague = await work.say("좀 더 예쁘게")
            self.assertEqual(called(vague), [])
            self.assertIn("숫자로", vague["lines"][-1]["text"])

    async def test_page_waits_until_something_changes(self) -> None:
        async with desk() as (work, _):
            now = (await work.client.get("/dashboard/api/work")).json()
            waiting = asyncio.create_task(work.client.get("/dashboard/api/work", params={"seen": now["stamp"]}))
            await asyncio.sleep(0.5)
            self.assertFalse(waiting.done())
            await work.client.post("/dashboard/api/work/say", json={"text": "슬롯 2개"})
            changed = (await waiting).json()
            self.assertNotEqual(changed["stamp"], now["stamp"])
            self.assertEqual(changed["lines"][0]["text"], "슬롯 2개")

    async def test_reset_forgets_and_only_one_instruction_at_a_time(self) -> None:
        async with desk() as (work, _):
            await work.client.post("/dashboard/api/work/say", json={"text": "슬롯 3개"})
            busy = await work.client.post("/dashboard/api/work/say", json={"text": "슬롯 4개"})
            foreign = await work.client.post("/dashboard/api/work/reset", json={}, headers={"Origin": "https://unrelated.example"})
            self.assertEqual((busy.status_code, foreign.status_code), (409, 403))
            while (await work.client.get("/dashboard/api/work")).json()["busy"]:
                pass
            self.assertEqual((await work.client.post("/dashboard/api/work/reset", json={})).status_code, 202)
            state = (await work.client.get("/dashboard/api/work")).json()
            self.assertEqual((state["lines"], state["plan"], state["table"]), ([], None, []))


class LlmTests(unittest.IsolatedAsyncioTestCase):
    async def test_llm_chooses_agents_and_corrects_itself(self) -> None:
        answers = [use("ask_cau", question="AL6061 방열용 홈", material="AL6061"), use("make_gcode", slot_count=20, depth_mm=2, direction="y"),
                   use("make_gcode", slot_count=5, depth_mm=2, direction="y"), use("judge", ok=True, seen="홈 5개가 고르게 놓임"), {"content": "방열용 홈 5개를 만들었습니다."}]
        async with desk(answers) as (work, asked):
            state = await work.say("AL6061 판재에 방열용 홈을 파줘. 깊이는 2 mm")
        self.assertEqual(called(state), ["cau_process", "skku_robot", "skku_robot"])
        self.assertEqual([line["state"] for line in latest(state)], ["done", "refused", "done", "done"])
        self.assertEqual((state["lines"][-1]["text"], len(state["plan"]["slots"])), ("방열용 홈 5개를 만들었습니다.", 5))
        # 개수는 LLM이 추론했고 깊이는 사용자가 말했습니다.
        self.assertEqual((sources(state)["slot_count"], sources(state)["depth_mm"]), ("Supervisor", "사용자"))
        # LLM은 중앙대 답과, 왜 안 되는지를 보고 다시 골랐습니다.
        results = [json.loads(item["content"]) for item in asked[-1]["messages"] if item["role"] == "tool"]
        self.assertIn("800", results[2]["notes"][0])  # 이송을 낮춘 것도 LLM에 알립니다.
        self.assertEqual((results[0]["values"]["spindle_speed_rpm"], results[1]["possible"], results[1]["suggestion"]), (12000, False, {"slot_count": 7}))
        self.assertEqual((asked[0]["authorization"], asked[0]["model"]), ("Bearer test-key", "anthropic/claude-sonnet-5.6"))
        self.assertNotIn("test-key", json.dumps(state))

    async def test_sees_the_picture_and_makes_it_again_when_it_looks_wrong(self) -> None:
        answers = [use("ask_cau", question="조건"), use("make_gcode", slot_count=2, depth_mm=1), use("judge", ok=False, seen="네 개를 말했는데 그림에는 두 개뿐임"),
                   use("make_gcode", slot_count=4, depth_mm=1), use("judge", ok=True, seen="홈 네 개가 나란함"), {"content": "홈 네 개를 만들었습니다."}]
        async with desk(answers) as (work, asked):
            state = await work.say("홈을 네 줄 파줘")
            shown = await work.client.get("/dashboard/api/work/picture", params={"plan": latest(state)[-1]["picture"]})
            missing = await work.client.get("/dashboard/api/work/picture", params={"plan": "SLOT-OLD"})
        self.assertEqual([(line["agent"], line["state"]) for line in latest(state)], [
            ("cau_process", "done"), ("skku_robot", "done"), ("supervisor", "refused"), ("skku_robot", "done"), ("supervisor", "done")])
        self.assertEqual((len(state["plan"]["slots"]), latest(state)[-1]["via"]), (4, "그림, 실측"))
        self.assertEqual((state["lines"][-1]["by"], latest(state)[-1]["by"], latest(state)[-1]["plan_id"]), ("LLM", "LLM", state["plan_id"]))
        # 만들기 전에는 그림이 없고, 만든 뒤에는 지금 결과의 그림 두 장만 보냅니다.
        self.assertEqual([pictures(request) for request in asked], [0, 0, 2, 2, 2, 2])
        look = next(part["text"] for part in asked[2]["messages"][-1]["content"] if part["type"] == "text")
        self.assertIn('"slot_count": 2', look)
        self.assertEqual((shown.content, shown.headers["content-type"], missing.status_code), (b"picture", "image/jpeg", 404))

    async def test_an_answer_without_checking_is_sent_back_once(self) -> None:
        answers = [use("ask_cau", question="조건"), use("make_gcode", slot_count=3, depth_mm=1), {"content": "다 됐습니다."}, use("judge", ok=True, seen="맞음"), {"content": "확인했습니다."}]
        async with desk(answers) as (work, asked):
            state = await work.say("슬롯 3개")
        self.assertEqual((state["lines"][-1]["text"], latest(state)[-1]["title"]), ("확인했습니다.", "검토"))
        self.assertIn("아직 결과를 확인하지 않았습니다", asked[3]["messages"][-1]["content"])

    async def test_checks_by_numbers_when_there_is_no_picture(self) -> None:
        for given in ({"camera": False}, {"blind": True}):
            answers = [use("ask_cau", question="조건"), use("make_gcode", slot_count=3, depth_mm=1), use("judge", ok=True, seen="잰 값이 맞음"), {"content": "됐습니다."}]
            with self.subTest(given):
                async with desk(answers, **given) as (work, asked):
                    state = await work.say("슬롯 3개")
                self.assertEqual((latest(state)[-1]["via"], latest(state)[-1]["picture"], state["lines"][-1]["text"]), ("실측", None, "됐습니다."))
                self.assertEqual(sum(map(pictures, asked)), 0)
                self.assertEqual(any("그림을 읽지 못하는 모델" in line["text"] for line in state["lines"]), "blind" in given)

    async def test_rules_take_over_when_the_llm_stops_answering(self) -> None:
        async with desk([use("ask_cau", question="조건")]) as (work, _):
            state = await work.say("슬롯 4개, 깊이 1 mm")
        self.assertEqual(called(state), ["cau_process", "skku_robot"])
        self.assertIn("503", next(line["text"] for line in state["lines"] if line["who"] == "note"))
        self.assertEqual(state["lines"][-1]["by"], "규칙")
        self.assertEqual((state["plan"]["possible"], len(state["plan"]["slots"])), (True, 4))

    async def test_wrong_tool_input_goes_back_to_the_llm(self) -> None:
        answers = [use("make_gcode", slot_count=3, depth_mm=1, colour="red"), use("fly"), use("make_gcode", slot_count=3, depth_mm=1), {"content": "중앙대에 먼저 묻겠습니다."}]
        async with desk(answers) as (work, asked):
            await work.say("슬롯")
        errors = [json.loads(item["content"])["error"] for item in asked[-1]["messages"] if item["role"] == "tool"]
        self.assertIn("colour", errors[0])
        self.assertIn("fly", errors[1])
        self.assertIn("회전수: 값 없음", errors[2])


class UploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_person_uploads_the_lifted_file_first(self) -> None:
        stored: list[bytes] = []
        listed: list[dict[str, Any]] = []

        async def put(request: Request) -> Response:
            stored.append(await request.body())
            return JSONResponse({})

        async def register(request: Request) -> Response:
            listed.append(await request.json())
            return JSONResponse({"programId": "Program_1"})

        port = free_port()
        server = Starlette(routes=[Route("/api/twin/blobs", put, methods=["POST"]), Route("/api/twin/gcode", register, methods=["POST"]),
                                   Route("/api/twin/blobs/{sha}", lambda request: Response(stored[-1]))])
        async with serve(server, port), desk(aarb_url=f"http://127.0.0.1:{port}", aarb_token="secret-word") as (work, _):
            self.assertEqual((await work.client.post("/dashboard/api/work/upload", json={})).status_code, 400)
            state = await work.say("슬롯 2개, 깊이 1 mm")
            self.assertEqual(listed, [])  # 말만으로는 올라가지 않습니다.
            for given in ({}, {"lifted": False}):
                self.assertEqual((await work.client.post("/dashboard/api/work/upload", json=given)).status_code, 200)
            after = (await work.client.get("/dashboard/api/work")).json()
        self.assertEqual([(item["lifted"], item["plan_id"]) for item in after["uploads"]], [(True, state["plan_id"]), (False, state["plan_id"])])
        self.assertEqual((listed[0]["process"], listed[0]["file"]["name"].endswith("-test.nc")), ("milling", True))
        self.assertNotIn(b"Z-", stored[0])
        self.assertIn(b"Z-1.", stored[1])
        self.assertNotIn("secret-word", json.dumps(after))


if __name__ == "__main__":
    unittest.main()
