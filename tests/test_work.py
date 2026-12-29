"""대화로 일하는 Supervisor 시험. 외부 기관과 LLM은 로컬 대역으로, SKKU는 Kafka 워커로 시험합니다."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import json
import tempfile
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from super_agent.supervisor import agent
from super_agent.supervisor.kafka_a2a_client import _signature
from super_agent.supervisor.rules import read_wishes
from tests.site_support import free_port, serve
from tests.test_kafka_transport import mixed_site, unist_example
from tools.cau_connector import InvalidAnswer, make_plan


PICTURE = "data:image/jpeg;base64," + base64.b64encode(b"picture").decode()


class Desk:
    """화면이 하는 일을 대신합니다. camera가 참이면 새 결과가 나올 때마다 3D 그림을 찍어 보냅니다."""

    def __init__(self, client: httpx.AsyncClient, camera: bool = True) -> None:
        self.client, self.camera, self.seen = client, camera, ""

    async def create(self):
        data = (await self.client.post("/dashboard/api/work")).raise_for_status().json()
        self.path = "/dashboard/api/work/" + data["id"]

    async def say(self, text: str) -> dict[str, Any]:
        revision = (await self.client.get(self.path)).json()["revision"]
        response = await self.client.post(self.path + "/say", json={"text": text, "revision": revision})
        assert response.status_code == 202, response.text
        return await self.settle()

    async def click(self, yes: bool, wait: float | None = None) -> dict[str, Any]:
        """UNIST에 보낼지 묻는 확인 창에서 고릅니다. wait를 주면 끝나기를 기다리지 않고 그 시간 뒤의 화면을 봅니다."""
        offer = (await self.client.get(self.path)).json()["offer"]
        (await self.client.post(self.path + "/confirm", json={"id": offer["id"], "yes": yes})).raise_for_status()
        if wait is None:
            return await self.settle()
        await asyncio.sleep(wait)
        return (await self.client.get(self.path)).json()

    async def settle(self) -> dict[str, Any]:
        """일이 끝나거나 확인 창이 뜰 때까지 기다립니다."""
        async with asyncio.timeout(50):
            while True:
                state = (await self.client.get(self.path)).json()
                if self.camera and state["model"] and state["plan_id"] and state["plan_id"] != self.seen and state["plan"]["possible"]:
                    self.seen = state["plan_id"]
                    await self.client.post(self.path + "/picture", json={"plan_id": "SLOT-OLD", "images": [PICTURE]})
                    await self.client.post(self.path + "/picture", json={"plan_id": self.seen, "images": [PICTURE, PICTURE]})
                if not state["busy"] or state["offer"]:
                    return state
                await asyncio.sleep(0.04)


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
async def desk(answers: list[dict[str, Any]] | None = None, cau: dict[str, Any] | None = None, camera: bool = True, blind: bool = False, *, cau_ask=None, **options: Any) -> AsyncIterator[tuple[Desk, list[dict[str, Any]]]]:
    """answers를 주면 LLM 대역이 차례로 그 답을 합니다. 없으면 LLM 없이 규칙으로 움직입니다. cau는 중앙대 Agent가 할 답이고, blind는 그림을 못 읽는 LLM입니다."""
    asked: list[dict[str, Any]] = []

    async def complete(request: Request) -> Response:
        body = await request.json()
        if blind and pictures(body):
            return JSONResponse({"error": "No endpoints found that support image input"}, status_code=404)
        if body["messages"][-1]["role"] == "assistant":  # Claude Sonnet 5.6이 이렇게 거절합니다.
            return JSONResponse({"error": "The conversation must end with a user message."}, status_code=400)
        asked.append({**body, "authorization": request.headers["authorization"]})
        return JSONResponse({"choices": [{"message": {"role": "assistant", **answers.pop(0)}}]}) if answers else JSONResponse({"error": "busy"}, status_code=503)

    def process(payload):
        if cau:
            return make_plan(payload, cau)
        plan = make_plan({**payload, "constraints": {}}, {
            "spindle_speed_rpm": 12000, "feed_rate_mm_min": 800,
            "tool_diameter_mm": 6, "step_down_mm": 0.2,
        })
        plan["deterministic"] = True
        return plan

    port = free_port()
    llm = {"supervisor_agent_url": f"http://127.0.0.1:{port}", "keys": {"openrouter": "test-key"},
           "work_llm_enabled": answers is not None, "supervisor_agent_model": "openrouter:test-model"}
    helpers = Starlette(routes=[Route("/chat/completions", complete, methods=["POST"])])
    async with serve(helpers, port), mixed_site(process=process, cau_ask=cau_ask, llm=llm, **options) as client:
        with patch.object(agent, "PICTURE_WAIT", 5.0 if camera else 0.1):
            work = Desk(client, camera)
            await work.create()
            yield work, asked


CAU = {"spindle_speed_rpm": 6000, "feed_rate_mm_min": 480, "tool_diameter_mm": 6}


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
            "홈을 앞뒤로 길게 2개": {"slot_count": 2, "direction": "x"},
            "고정 구멍 앞뒤로 하나씩, 홈 2개": {"slot_count": 2},
            "구멍을 사이에 두고 앞뒤에 홈을 하나씩": {},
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

    async def test_cau_followups_resume_the_same_job(self):
        calls = []
        questions = ["판재의 재질을 알려 주세요.", "현재 공구를 그대로 쓸까요?"]
        answer = "확정한 조건입니다. " + "상세 설명 " * 100 + "마지막 문장입니다."
        values = {"spindle_speed_rpm": 4500, "feed_rate_mm_min": 420, "tool_diameter_mm": 6, "step_down_mm": 0.2}

        async def ask(*, thread_id, message):
            calls.append((thread_id, message))
            if len(calls) <= len(questions):
                return {"answer": questions[len(calls) - 1], "result": None}
            return {"answer": answer, "result": {"material": "AL6061", "conditions": values}}

        async with desk(cau_ask=ask) as (work, _):
            for text, question in zip(("슬롯 4개, 깊이 2 mm", "AL6061"), questions):
                state = await work.say(text)
                self.assertEqual(called(state), ["cau_process"])
                self.assertIsNone(state["plan_id"])
                self.assertFalse(state["reviewed"])
                self.assertTrue(state["lines"][-1]["needs_input"])
                self.assertEqual(state["lines"][-1]["text"], question)
            state = await work.say("네")
            self.assertEqual(called(state), ["cau_process", "skku_robot"])
            self.assertEqual(latest(state)[0]["text"], answer)
            self.assertEqual({thread for thread, _ in calls}, {state["id"]})
            self.assertEqual([text for _, text in calls[1:]], ["AL6061", "네"])
            ids = [line["task_id"] for line in state["lines"] if line.get("agent") == "cau_process"]
            self.assertEqual(len(set(ids)), 3)
            job = state["plan"]["input"]
            self.assertEqual((job["slot_count"], job["depth_mm"]), (4, 2))
            self.assertEqual({k: job[k] for k in values}, values)
            self.assertEqual({sources(state)[k] for k in values}, {"중앙대"})

    def test_explicit_result_never_uses_old_conditions(self):
        packet = {"request_id": "r", "global_task_id": "t", "constraints": {"equipment_limits": {"max_feed_mm_min": 600}}}
        row = {"spindle_speed_rpm": 4500, "feed_rate_mm_min": 420}
        reply = {"answer": "재질은 무엇인가요?", "result": None, "table": [row], "progress": "비공개"}
        plan = make_plan(packet, reply)
        self.assertFalse(plan["operations"])
        self.assertTrue(plan["cau_report"]["metadata"]["needs_input"])
        self.assertNotIn("비공개", str(plan))
        for bad in ("", {}, {"conditions": []}, {"conditions": {"spindle_speed_rpm": 1}},
                    {**row, "feed_rate_mm_min": 601}, {**row, "demo": True}, {**row, "tool_diameter_mm": False},
                    {**row, "step_down_mm": -1}, {**row, "spindle_speed_rpm": float("nan")}):
            with self.subTest(result=bad), self.assertRaises(InvalidAnswer):
                make_plan(packet, {**reply, "result": bad})
        with self.assertRaises(InvalidAnswer):
            make_plan(packet, {"answer": " ", "result": None})

    async def test_uses_the_table_of_the_real_cau_agent(self) -> None:
        table = [{"조건": "A", "공구 직경(mm)": 8, "회전수(rpm)": 9000, "이송속도(mm/min)": 480, "절입 깊이(mm)": 0.4}]
        async with desk(cau={"messages": [{"content": "8 mm 공구를 추천합니다."}], "metadata": {}, "table": table}) as (work, _):
            state = await work.say("슬롯 2개, 깊이 1 mm")
        job, who = state["plan"]["input"], sources(state)
        self.assertEqual((job["tool_diameter_mm"], job["spindle_speed_rpm"], job["feed_rate_mm_min"], job["step_down_mm"]), (8, 9000, 480, 0.4))
        self.assertEqual({who[key] for key in ("tool_diameter_mm", "spindle_speed_rpm", "feed_rate_mm_min", "step_down_mm")}, {"중앙대"})
        self.assertNotIn("연습용", state["lines"][-1]["text"])
        self.assertIn("공구가 8 mm인지 확인", state["lines"][-1]["text"])

    def test_connector_uses_only_one_selected_row_and_checks_units(self):
        packet = {"request_id": "r", "global_task_id": "t"}
        row = {"spindle_speed_rpm": 4500, "feed_rate_mm_min": 420, "tool_diameter_mm": 7, "step_down_mm": 0.3}
        alt = {**row, "tool_diameter_mm": 9, "candidate": "B"}
        plan = make_plan(packet, {"metadata": {"selected": "A"}, "table": {"rows": [alt, {**row, "candidate": "A"}]}})
        params = plan["operations"][0]["parameters"]
        self.assertEqual({k: params[k] for k in row}, row)
        invalid = make_plan(packet, {**row, "tool_diameter_mm": "6 cm", "step_down_mm": "0.3 inch"})
        self.assertNotIn("tool_diameter_mm", invalid["operations"][0]["parameters"])
        self.assertNotIn("step_down_mm", invalid["operations"][0]["parameters"])

    async def test_connector_without_diameter_prompts_and_accepts_followup(self):
        async with desk(cau={"spindle_speed_rpm": 6000, "feed_rate_mm_min": 480}) as (work, _):
            result = await work.say("슬롯 3개")
            self.assertIsNone(result["plan"])
            self.assertIn("엔드밀", result["lines"][-1]["text"])
            result = await work.say("6 mm 엔드밀")
            self.assertTrue(result["reviewed"])
            self.assertEqual(result["plan"]["input"]["tool_diameter_mm"], 6)

    async def test_synthetic_conditions_make_no_gcode(self) -> None:
        with self.assertRaises(ValueError):
            make_plan({}, {"metadata": {"demo": True}})

    async def test_asks_before_changing_what_the_user_decided(self) -> None:
        async with desk() as (work, _):
            long = await work.say("슬롯 3개, 길이 120 mm, 깊이 1 mm")
            self.assertFalse(long["plan"]["possible"])
            self.assertIn("105 mm", long["lines"][-1]["text"])
            self.assertTrue(long["lines"][-1]["text"].endswith("진행할까요?"))
            agreed = await work.say("이 값으로 진행")
            self.assertEqual((agreed["plan"]["possible"], agreed["plan"]["input"]["length_mm"]), (True, 105))
            again = await work.say("길이 200")
            self.assertFalse(again["plan"]["possible"])
            other = await work.say("그럼 90으로 해줘")
            self.assertEqual((other["plan"]["possible"], other["plan"]["input"]["length_mm"]), (True, 90))
            vague = await work.say("좀 더 예쁘게")
            self.assertEqual(called(vague), [])
            self.assertIn("숫자로", vague["lines"][-1]["text"])

    async def test_separate_sessions_busy_revision_origin_and_history(self) -> None:
        async with desk() as (work, _):
            second = Desk(work.client)
            await second.create()
            given = {"text": "슬롯 3개", "revision": 0}
            url = work.path + "/say"
            self.assertEqual((await work.client.post(url, json=given)).status_code, 202)
            self.assertEqual((await work.client.post(url, json=given)).status_code, 409)
            self.assertEqual((await work.client.post(url, json=given, headers={"Origin": "https://other.invalid"})).status_code, 403)
            async with asyncio.timeout(45):
                while (await work.client.get(work.path)).json()["busy"]:
                    await asyncio.sleep(.05)
            self.assertEqual((await work.client.post(url, json=given)).status_code, 409)
            untouched = (await work.client.get(second.path)).json()
            self.assertEqual((untouched["lines"], untouched["plan"], untouched["table"]), ([], None, []))
            snap = (await work.client.get("/dashboard/api/snapshot")).json()
            self.assertEqual(len(snap["work_turns"]), 2)
            self.assertEqual({t["number"] for t in snap["work_turns"].values()}, {1})
            self.assertFalse(snap["client_turns"])


class LlmTests(unittest.IsolatedAsyncioTestCase):
    async def test_question_blocks_parallel_tools_until_the_user_replies(self):
        replies = iter([{"answer": "재질은요?", "result": None}, {"answer": "조건 확정", "result": {
            "spindle_speed_rpm": 4500, "feed_rate_mm_min": 420, "tool_diameter_mm": 6, "step_down_mm": 0.2,
        }}])
        combined = use("make_gcode", slot_count=3, depth_mm=1)
        combined["tool_calls"].extend(use("ask_cau", question="공정조건")["tool_calls"])
        answers = [combined, {"content": "재질을 알려 주시겠어요?"}, use("ask_cau", question="AL6061입니다."), use("make_gcode", message="슬롯 3개를 부탁드립니다.", slot_count=3, depth_mm=1),
                   use("judge", ok=True, seen="슬롯 세 개"), {"content": "완료"}]
        async with desk(answers, cau_ask=lambda **kwargs: next(replies)) as (work, asked):
            state = await work.say("6 mm 엔드밀, 4500 rpm, 이송 420 mm/min으로 슬롯 3개")
            self.assertEqual((called(state), len(asked)), (["cau_process"], 2))
            self.assertEqual((state["lines"][-2]["text"], state["lines"][-1]["text"]), ("재질은요?", "재질을 알려 주시겠어요?"))
            state = await work.say("AL6061")
            self.assertEqual(called(state), ["cau_process", "skku_robot"])
            tools = [m for m in asked[1]["messages"] if m["role"] == "tool"]
            self.assertEqual([m["tool_call_id"] for m in tools], ["call-ask_cau", "call-make_gcode"])
            self.assertIn("skipped", json.loads(tools[-1]["content"]))
            self.assertTrue(state["reviewed"])
        # Supervisor가 누구에게 한 말인지 남습니다. 사용자의 답도 Supervisor가 자기 말로 전합니다.
        self.assertEqual([(line["who"], line.get("agent") or line.get("to")) for line in state["lines"]], [
            ("user", None), ("supervisor", "cau_process"), ("agent", "cau_process"), ("supervisor", None),
            ("user", None), ("supervisor", "cau_process"), ("agent", "cau_process"),
            ("supervisor", "skku_robot"), ("agent", "skku_robot"), ("agent", "supervisor"), ("supervisor", None)])
        self.assertEqual([state["lines"][n]["text"] for n in (1, 5, 7)], ["공정조건", "AL6061입니다.", "슬롯 3개를 부탁드립니다."])
        self.assertTrue(state["lines"][8]["text"].startswith("요청하신 슬롯 3개를 만들었습니다."))

    async def test_llm_chooses_agents_and_corrects_itself(self) -> None:
        answers = [use("ask_cau", question="AL6061 방열용 홈", material="AL6061"), use("make_gcode", slot_count=20, depth_mm=2, direction="y", step_down_mm=1.5),
                   use("make_gcode", slot_count=20, depth_mm=2, direction="y"), use("make_gcode", slot_count=5, depth_mm=2, direction="y"), use("judge", ok=True, seen="홈 5개가 고르게 놓임"), {"content": "방열용 홈 5개를 만들었습니다."}]
        async with desk(answers) as (work, asked):
            state = await work.say("AL6061 판재에 방열용 홈을 파줘. 깊이는 2 mm")
        self.assertEqual(called(state), ["cau_process", "skku_robot", "skku_robot"])
        self.assertEqual([line["state"] for line in latest(state)], ["done", "refused", "done", "done"])
        self.assertEqual((state["lines"][-1]["text"], len(state["plan"]["slots"])), ("방열용 홈 5개를 만들었습니다.", 5))
        self.assertEqual(state["plan"]["input"]["step_down_mm"], 0.2)  # LLM이 지어낸 1.5 mm는 쓰지 않습니다.
        # 개수는 LLM이 추론했고 깊이는 사용자가 말했습니다.
        self.assertEqual((sources(state)["slot_count"], sources(state)["depth_mm"]), ("Supervisor", "사용자"))
        # LLM은 중앙대 답과, 왜 안 되는지를 보고 다시 골랐습니다.
        results = [json.loads(item["content"]) for item in asked[-1]["messages"] if item["role"] == "tool"]
        self.assertIn("회당 절입 1.5 mm은 사용자의 말에도 중앙대 답에도 없습니다", results[1]["error"])
        self.assertIn("800", results[3]["notes"][0])  # 이송을 낮춘 것도 LLM에 알립니다.
        self.assertEqual((results[0]["values"]["spindle_speed_rpm"], results[2]["possible"], results[2]["suggestion"]), (12000, False, {"slot_count": 7}))
        self.assertEqual((asked[0]["authorization"], asked[0]["model"]), ("Bearer test-key", "test-model"))
        self.assertNotIn("test-key", json.dumps(state))

    async def test_sees_the_picture_and_makes_it_again_when_it_looks_wrong(self) -> None:
        answers = [use("ask_cau", question="조건"), use("make_gcode", slot_count=2, depth_mm=1), use("judge", ok=False, seen="네 개를 말했는데 그림에는 두 개뿐임"),
                   use("make_gcode", slot_count=4, depth_mm=1), use("judge", ok=True, seen="홈 네 개가 나란함"), {"content": "홈 네 개를 만들었습니다."}]
        async with desk(answers) as (work, asked):
            state = await work.say("홈을 네 줄 파줘")
        self.assertEqual([(line["agent"], line["state"]) for line in latest(state)], [
            ("cau_process", "done"), ("skku_robot", "done"), ("supervisor", "refused"), ("skku_robot", "done"), ("supervisor", "done")])
        self.assertEqual((len(state["plan"]["slots"]), latest(state)[-1]["via"]), (4, "그림, 실측"))
        self.assertEqual((state["lines"][-1]["by"], latest(state)[-1]["by"], latest(state)[-1]["plan_id"]), ("LLM", "LLM", state["plan_id"]))
        # 앞 결과의 그림도 지우지 않아, 결과마다 두 장씩 쌓입니다.
        self.assertEqual([pictures(request) for request in asked], [0, 0, 2, 2, 4, 4])
        look = next(part["text"] for part in asked[2]["messages"][-1]["content"] if part["type"] == "text")
        self.assertIn('"slot_count": 2', look)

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
        self.assertIn("엔드밀", errors[2])


class SendTests(unittest.IsolatedAsyncioTestCase):
    """UNIST에 말과 파일을 함께 보내는 일. UNIST 자리에는 UNIST에 건넨 README의 예제를 그대로 둡니다."""

    MADE = [("ask_cau", {"question": "조건"}), ("make_gcode", {"slot_count": 2, "depth_mm": 1}), ("judge", {"ok": True, "seen": "홈 2개"})]

    @contextlib.asynccontextmanager
    async def site(self, *answers: dict[str, Any], rules: bool = False, work: Any = None, **options: Any) -> AsyncIterator[tuple[Desk, list[dict[str, Any]], list[tuple[str, Path]]]]:
        """홈 2개를 만들어 둔 작업실. 마지막 값은 UNIST가 받은 말과 파일입니다."""
        got: list[tuple[str, Path]] = []

        async def machine(message: str, file: Path) -> str:
            got.append((message, file))
            return await work(file) if work else "시험이 잘 끝났습니다."

        given = None if rules else [*(use(name, **values) for name, values in self.MADE), {"content": "만들었습니다."}, *answers]
        with tempfile.TemporaryDirectory() as folder:
            async with desk(given, **{"cau": CAU, **options}, example=unist_example(folder, machine)) as (room, asked):
                await room.say("슬롯 2개, 깊이 1 mm")
                yield room, asked, got

    async def test_words_and_file_go_together_after_the_click(self) -> None:
        words = "스핀들은 켜지 말고, 첨부한 시험용 G-code를 돌려 주세요."
        for rules in (False, True):
            with self.subTest(rules=rules):
                async with self.site(use("send_to_unist", message=words, real=False), {"content": "가공용도 보낼까요?"}, rules=rules) as (room, asked, got):
                    waiting = await room.say("좋아요. 시험용을 UNIST에 보내 주세요.")
                    plan = waiting["plan"]
                    self.assertEqual((waiting["busy"], waiting["offer"]["filename"], got), (True, plan["names"]["lifted"], []))  # 누르기 전에는 아무것도 나가지 않습니다.
                    after = await room.click(True)
                    message, file = got[0]
                    self.assertEqual((message, file.name, file.read_text(encoding="utf-8")), (waiting["offer"]["message"], plan["names"]["lifted"], plan["lifted_gcode"]))
                    self.assertIn("스핀들은 켜지 말", message)
                    sent, answer = [line for line in after["lines"] if line.get("to") == "unist_task" or line.get("agent") == "unist_task"]
                    self.assertEqual((sent["text"], sent["file"], answer["text"], answer["state"], answer["via"]), (message, file.name, "시험이 잘 끝났습니다.", "done", "Kafka"))
                    self.assertIsNone(after["offer"])
                    if not rules:
                        self.assertIn("시험이 잘 끝났습니다.", asked[-1]["messages"][-1]["content"])  # Supervisor가 UNIST의 답을 읽고 이어 갑니다.

    async def test_message_looks_like_the_readme(self) -> None:
        shown = json.loads(Path("unist/README.md").read_text(encoding="utf-8").split("```json\n")[1].split("```")[0])

        def shape(value: Any) -> Any:
            return {key: shape(item) for key, item in value.items()} if isinstance(value, dict) else [shape(item) for item in value] if isinstance(value, list) else type(value).__name__

        async with self.site(rules=True) as (room, _, _):
            waiting = await room.say("UNIST에 보내서 가공해 주세요.")  # 시험용이라고 말하지 않으면 바로 가공용입니다.
            self.assertFalse(waiting["offer"]["lifted"])
            await room.click(True)
            events = (await room.client.get("/dashboard/api/snapshot")).json()["events"]
        body = next(e["data"]["body"] for e in events if e["kind"] == "kafka_request" and e["target"] == "unist_task")
        self.assertEqual(shape(body), shape(shown))
        for key in ("target_agent", "source_agent", "capability", "reply_topic"):
            self.assertEqual(body[key], shown[key])
        self.assertNotIn("shared-word", json.dumps(events))  # 토큰은 메시지에도 기록에도 남지 않습니다.
        text, data = shown["task"]["message"]["parts"]
        self.assertEqual(shown["signature"], _signature("example", {"request_id": shown["request_id"], "message": text["text"], "file": data["data"]["file"]}))
        self.assertRegex(body["task"]["message"]["parts"][0]["text"], "스핀들을 6,000 rpm으로 켜고, 첨부한 G-code로 가공한 뒤, 끝나면 스핀들을 꺼 주세요")
        self.assertNotIn("확인", body["task"]["message"]["parts"][0]["text"])  # UNIST Agent가 확인할 수 없는 일로 멈추지 않게 합니다.

    async def test_unist_does_only_what_we_signed_and_only_once(self) -> None:
        for token in ("", "other-word"):  # 토큰을 안 적었거나 서로 다를 때
            async with self.site(rules=True, token=token) as (room, _, got):
                await room.say("시험용을 UNIST에 보내 주세요.")
                after = await room.click(True)
                self.assertEqual((after["lines"][-2]["state"], got), ("failed", []))
                self.assertIn("서명이 맞지 않아", after["lines"][-2]["text"])
        done, answers = [], []

        async def machine(message: str, file: Path) -> str:
            done.append(file.name)
            return "가공했습니다."

        async def send(topic: str, raw: bytes) -> None:
            answers.append(json.loads(raw)["task"]["status"]["state"])

        async with self.site(rules=True) as (room, _, _):
            await room.say("시험용을 UNIST에 보내 주세요.")
            await room.click(True)
            events = (await room.client.get("/dashboard/api/snapshot")).json()["events"]
        body = next(e["data"]["body"] for e in events if e["kind"] == "kafka_request" and e["target"] == "unist_task")
        with tempfile.TemporaryDirectory() as folder:
            example = unist_example(folder, machine)
            changed = copy.deepcopy(body)
            changed["task"]["message"]["parts"][1]["data"]["file"]["content"] = "RzIxCg=="
            for each in (changed, body, body):  # 파일을 바꿔치기한 것, 맞는 것, 같은 것을 한 번 더
                await example["receive"](json.dumps(each).encode(), send)
        self.assertEqual((len(done), answers), (1, ["TASK_STATE_REJECTED", "TASK_STATE_WORKING", "TASK_STATE_COMPLETED"]))

    async def test_changed_conditions_cannot_revive_an_old_plan(self) -> None:
        replies = iter([{"answer": "조건 확정", "result": CAU}, {"answer": "조건 확인 실패", "result": {}}])
        async with self.site(rules=True, cau=None, cau_ask=lambda **kw: next(replies)) as (room, _, got):
            changed = await room.say("AL6061 소재 8 mm 엔드밀로 바꿔 줘")
            self.assertEqual((latest(changed)[0]["state"], changed["reviewed"]), ("failed", False))
            state = await room.say("UNIST에 보내 줘")  # 바꾸기 전 공구로 만든 G-code를 보내면 안 됩니다.
            self.assertEqual((state["busy"], state["offer"], got), (False, None, []))
            self.assertIn("검토를 통과한 G-code가 없습니다", state["lines"][-1]["text"])

    async def test_nothing_is_sent_without_the_click(self) -> None:
        async with self.site(use("send_to_unist", message="시험용입니다.", real=False), {"content": "보내지 않았습니다."}) as (room, asked, got):
            await room.say("UNIST에 보내 주세요.")
            wrong = await room.client.post(room.path + "/confirm", json={"id": "old", "yes": True})
            after = await room.click(False)
            self.assertEqual((wrong.status_code, got, after["offer"]), (409, [], None))
            self.assertIn("보내지 않았습니다", asked[-1]["messages"][-1]["content"])
            self.assertEqual((await room.client.post(room.path + "/confirm", json={"id": "old", "yes": True})).status_code, 409)

    async def test_real_machining_names_the_right_spindle_speed(self) -> None:
        wrong, right = (use("send_to_unist", message=f"스핀들을 {speed} rpm으로 켜고 가공한 뒤 꺼 주세요.", real=True) for speed in ("16,000", "6,000"))
        async with self.site(wrong, right, {"content": "가공이 끝났습니다."}) as (room, asked, got):
            waiting = await room.say("가공용을 보내 주세요.")
            self.assertIn("6,000 rpm", asked[-1]["messages"][-1]["content"])
            self.assertEqual((waiting["offer"]["lifted"], waiting["offer"]["message"]), (False, "스핀들을 6,000 rpm으로 켜고 가공한 뒤 꺼 주세요."))
            await room.click(True)
            self.assertIn("Z-1 ", got[0][1].read_text(encoding="utf-8"))

    async def test_waits_quietly_while_unist_is_machining(self) -> None:
        done = asyncio.Event()

        async def slow(file: Path) -> str:
            await done.wait()
            return "가공을 마쳤고 스핀들도 껐습니다."

        # 받았다는 첫 답 뒤에는 소식이 없어도 끊긴 것으로 보지 않습니다.
        async with self.site(rules=True, work=slow, quiet=0.3) as (room, _, _):
            await room.say("시험용을 UNIST에 보내 주세요.")
            during = await room.click(True, wait=1.2)
            self.assertEqual((during["busy"], during["lines"][-1]["state"], during["lines"][-1]["text"]), (True, "working", "부탁하신 내용과 파일을 받았습니다."))
            done.set()
            after = await room.settle()
            self.assertEqual(after["lines"][-2]["text"], "가공을 마쳤고 스핀들도 껐습니다.")

    @staticmethod
    def unist(*answers: tuple[str, str]) -> dict[str, Any]:
        """UNIST가 보내 온 안내서대로 답하는 자리. 모든 답에 장비 상태를 붙이고, 취소는 멈추는 중이라고 먼저 알립니다."""
        async def receive(raw: bytes, send: Any) -> None:
            body = json.loads(raw)
            stopping = [("WORKING", "진행 중인 동작을 멈추는 중입니다."), ("CANCELED", "가공을 멈추고 스핀들을 껐습니다.")]
            for number, (state, text) in enumerate(stopping if body.get("operation") == "cancel" else [("WORKING", "받았습니다."), *answers]):
                task = {"id": "UNIST-" + body["request_id"],
                        "status": {"state": "TASK_STATE_" + state, "message": {"messageId": f"{state}-{number}", "role": "ROLE_AGENT", "parts": [{"text": text}]}},
                        "artifacts": [{"artifactId": "machine_state", "name": "machine_state", "parts": [{"data": {"available": True, "message": "Actual axis values.", "machining_ended": None}}]}]}
                await send(body["reply_topic"], json.dumps({key: body[key] for key in ("correlation_id", "global_task_id", "request_id")} | {"source_agent": "unist_task", "task": task}).encode())
        return {"receive": receive}

    async def test_unist_words_stay_when_the_machine_state_is_attached(self) -> None:
        for state, text, shown in (("COMPLETED", "가공을 마쳤고 스핀들도 껐습니다.", "done"), ("FAILED", "12번째 줄에서 현장 정지됐습니다.", "failed"),
                                   ("INPUT_REQUIRED", "플랫폼에는 6 mm로 되어 있습니다. 2 mm가 맞나요?", "done")):
            made = [use(name, **values) for name, values in self.MADE]
            async with desk([*made, {"content": "만들었습니다."}, use("send_to_unist", message="시험용입니다."), {"content": "알겠습니다."}], cau=CAU, example=self.unist((state, text))) as (room, asked):
                await room.say("슬롯 2개, 깊이 1 mm")
                await room.say("시험용을 UNIST에 보내 주세요.")
                line = (await room.click(True))["lines"][-2]
                self.assertEqual((line["state"], line["text"]), (shown, text))
                told = json.loads(asked[-1]["messages"][-1]["content"])
                self.assertEqual((told["answer"], told["finished"]), (text, state == "COMPLETED"))

    async def test_cancelling_shows_what_unist_says_about_stopping(self) -> None:
        async with desk(None, cau=CAU, example=self.unist()) as (room, _):
            await room.say("슬롯 2개, 깊이 1 mm")
            await room.say("시험용을 UNIST에 보내 주세요.")
            await room.click(True, wait=0.6)
            await room.client.post(room.path + "/cancel", json={})
            after = await room.settle()
            self.assertEqual((after["lines"][-2]["state"], after["lines"][-2]["text"]), ("failed", "가공을 멈추고 스핀들을 껐습니다."))
            events = (await room.client.get("/dashboard/api/snapshot")).json()["workflows"]
            self.assertEqual(events[0]["status"], "canceled")

    async def test_unist_can_say_it_did_not_work(self) -> None:
        async def broken(file: Path) -> str:
            raise RuntimeError("비상정지가 눌려 있습니다")

        async with self.site(use("send_to_unist", message="시험용입니다.", real=False), {"content": "비상정지를 풀어 주세요."}, work=broken) as (room, asked, _):
            await room.say("UNIST에 보내 주세요.")
            after = await room.click(True)
            self.assertEqual((after["lines"][-2]["state"], after["lines"][-2]["text"]), ("failed", "처리하지 못했습니다. 비상정지가 눌려 있습니다"))
            self.assertIn('"finished": false', asked[-1]["messages"][-1]["content"])

    async def test_says_why_it_cannot_be_sent(self) -> None:
        async with self.site(rules=True, cau=None) as (room, _, got):  # 중앙대가 연습용 조건을 줌
            state = await room.say("UNIST에 보내 주세요.")
            self.assertEqual((state["busy"], state["offer"], got), (False, None, []))
            self.assertIn("연습용", state["lines"][-1]["text"])
        answers = [use("ask_cau", question="조건"), use("make_gcode", slot_count=2, depth_mm=1), use("judge", ok=False, seen="지시와 불일치"), {"content": "다릅니다."},
                   use("send_to_unist", message="시험용입니다.", real=False), {"content": "아직 보낼 수 없습니다."}]
        async with desk(answers, cau=CAU) as (room, asked):
            await room.say("슬롯 3개")
            state = await room.say("그래도 보내 주세요.")
            self.assertIsNone(state["offer"])
            self.assertIn("검토를 통과한 G-code가 없습니다", asked[-1]["messages"][-1]["content"])


if __name__ == "__main__":
    unittest.main()
