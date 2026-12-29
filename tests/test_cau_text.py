"""중앙대 커넥터의 문자열 응답을 Supervisor가 해석하고 검증하는 경로."""

import asyncio
import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from agent_shared.config import LlmConfig
from super_agent.supervisor.cau_text import FEED, RPM, STEP, TOOL, decide
from super_agent.supervisor.llm import Llm, LlmError
from tests.test_kafka_transport import mixed_site
from tests.test_path_execution import SMALL, visit
from tests.test_work import called, desk, latest, sources, use


ANSWER = "최종 추천은 6 mm 엔드밀, 4,500 rpm, 420 mm/min입니다. 회당 절입 깊이는 0.25 mm입니다."
VALUES = {TOOL: 6, RPM: 4500, FEED: 420, STEP: .25}
QUOTES = {TOOL: "6 mm", RPM: "4,500 rpm", FEED: "420 mm/min", STEP: "0.25 mm"}
LLM = {"supervisor_agent_url": "http://127.0.0.1:1", "keys": {"openrouter": "test-key"},
       "work_llm_enabled": True, "supervisor_agent_model": "openrouter:test"}


def positions(text: str) -> list[tuple[float, float, float]]:
    """G-code를 UNIST처럼 읽습니다. 적지 않은 축은 앞의 값을 이어 씁니다."""
    at, found = {}, []
    for line in text.splitlines():
        if line.startswith("G01"):
            at.update({name: float(value) for name, value in re.findall(r"([XYZ])(-?[\d.]+)", line)})
            found.append((at["X"], at["Y"], at["Z"]))
    return found


def evidence(key, value=None, quote=None, source="cau"):
    return {"field": key, "source": source, "value": value or VALUES[key], "quote": quote or QUOTES[key]}


def apply(*items, **options):
    return use("decide_cau", action="apply", conditions=items or [evidence(k) for k in VALUES], **options)


def review():
    return [use("judge", ok=True, seen="슬롯 확인"), {"content": "완료"}]


class DecisionTests(unittest.IsolatedAsyncioTestCase):
    async def interpret(self, message, **context):
        llm = SimpleNamespace(ready=True, ask=AsyncMock(return_value=message))
        return await decide(llm, mode="slots", cau=ANSWER, history=[], **context)

    async def test_rejects_invented_or_misquoted_values_and_invalid_calls(self):
        for msg in [
            apply(evidence(RPM, 4100)), apply(evidence(FEED, 500, "500 mm/min")),
            apply(evidence(RPM, 500, "500 rpm")), apply(evidence(TOOL, 420, "420 mm")),
            apply(evidence(TOOL), evidence(TOOL)), apply(evidence(RPM, source="user")),
            apply(evidence(RPM, quote="4,500")), apply(evidence(STEP), reuse=[TOOL]),
            apply(evidence(RPM, -1)), apply(step_down_mm=.9), use("make_gcode"), {"content": "실행"},
            use("decide_cau", action="clarify", question=" "), {"tool_calls": use("decide_cau")["tool_calls"] * 2},
        ]:
            with self.subTest(msg=msg), self.assertRaises(LlmError):
                await self.interpret(msg)

    async def test_each_unitless_user_answer_is_bound_to_its_question(self):
        answers = [{"text": "4500", "asking_for": RPM}, {"text": "420", "asking_for": FEED}]
        rpm = evidence(RPM, quote="4500", source="user")
        feed = evidence(FEED, quote="420", source="user")
        choice = await self.interpret(apply(rpm, feed), confirmed={TOOL: 6}, user_answers=answers)
        self.assertEqual(choice.action, "apply")
        with self.assertRaises(LlmError):
            await self.interpret(apply(evidence(FEED, 4500, "4500", "user")), user_answers=answers)
        choice = await self.interpret(apply(evidence(RPM, quote="4500 rpm", source="user"), reuse=[FEED, TOOL]),
                                     previous=VALUES, user_answers=[{"text": "4500 rpm", "asking_for": RPM}])
        self.assertEqual(choice.action, "apply")

    async def test_repeating_what_the_user_already_said_is_fine(self):
        # 사용자가 먼저 말한 공구 지름은 되묻는 질문의 답이 아니어서 user_answers에 없습니다. 모델은 그 값도 자주 다시 적습니다.
        values = apply(evidence(TOOL, 2, "2 mm 엔드밀", "user"), evidence(RPM), evidence(FEED))
        self.assertEqual((await self.interpret(values, confirmed={TOOL: 2})).action, "apply")
        with self.assertRaises(LlmError):
            await self.interpret(values, confirmed={TOOL: 6})

    async def test_a_model_that_refuses_a_forced_tool_is_asked_freely(self):
        forced = []

        def answer(request):
            forced.append("tool_choice" in json.loads(request.content))
            return httpx.Response(400) if forced[-1] else httpx.Response(200, json={"choices": [{"message": use("decide_cau", action="inform")}]})

        llm = Llm(LlmConfig(**{**LLM, "supervisor_agent_model": "openrouter:refuses-forced-tools"}))
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as llm.client:
            for _ in range(2):
                self.assertEqual((await decide(llm, mode="slots", cau=ANSWER, history=[])).action, "inform")
        self.assertEqual(forced, [True, False, False])  # 두 번째부터는 바로 지정하지 않고 묻습니다.

    async def test_missing_required_value_forces_question(self):
        choice = await self.interpret(apply(evidence(RPM), evidence(TOOL)))
        self.assertEqual((choice.action, choice.asking_for), ("clarify", FEED))


def make(**options):
    return use("make_gcode", **{"message": "부탁드립니다.", "slot_count": 3, "depth_mm": 1, **VALUES, **options})


class WorkTests(unittest.IsolatedAsyncioTestCase):
    """중앙대가 글로 답하는 대화. 무엇을 할지는 LLM이 정하고, 코드는 숫자가 정말 나온 말인지만 확인합니다."""

    async def test_model_reads_the_reply_and_numbers_reach_skku(self):
        raw = "6,000 rpm과 500 mm/min은 이전 조건입니다. " + "비교 설명 " * 120 + ANSWER
        async with desk([use("ask_cau", question="추천"), make(), *review()], cau_ask=lambda **kw: raw) as (work, asked):
            state = await work.say("슬롯 3개, 깊이 1 mm")
            self.assertEqual(called(state), ["cau_process", "skku_robot"])
            self.assertEqual([line["text"] for line in latest(state) if line["agent"] == "cau_process"], [raw])
            self.assertEqual((len(asked), json.loads(asked[1]["messages"][-1]["content"])["answer"]), (4, raw))
            self.assertEqual({sources(state)[k] for k in VALUES}, {"중앙대"})
            self.assertEqual({k: state["plan"]["input"][k] for k in VALUES}, VALUES)
            self.assertEqual({z for _, _, z in positions(state["plan"]["gcode"]) if z < 0}, {-.25, -.5, -.75, -1})
            self.assertTrue(state["reviewed"])

    async def test_choice_is_asked_once_and_parallel_calculation_waits(self):
        raw = "생산성은 6,000 rpm, 500 mm/min이고 품질은 4,500 rpm, 420 mm/min입니다. 6 mm 엔드밀, 회당 0.25 mm."
        combined = make(slot_count=1)
        combined["tool_calls"].extend(use("ask_cau", question="추천")["tool_calls"])
        async with desk([combined, {"content": "생산성과 표면 품질 중 어느 쪽인가요?"}, make(slot_count=2), *review()], cau_ask=lambda **kw: raw) as (work, asked):
            state = await work.say("슬롯 2개, 깊이 1 mm")
            self.assertEqual((called(state), state["plan"]), (["cau_process"], None))
            self.assertIn("skipped", asked[1]["messages"][-1]["content"])  # 답을 읽기 전에 부른 계산은 하지 않습니다.
            self.assertEqual((state["lines"][-1]["who"], state["lines"][-1]["text"]), ("supervisor", "생산성과 표면 품질 중 어느 쪽인가요?"))
            state = await work.say("표면 품질")
            self.assertEqual((called(state), state["plan"]["input"]["slot_count"], state["plan"]["input"][RPM]), (["skku_robot"], 2, 4500))

    async def test_model_decides_what_to_do_with_the_users_reply(self):
        calls = []

        async def ask(*, thread_id, message):
            calls.append((thread_id, message))
            return "어떤 재질인가요?" if len(calls) == 1 else ANSWER

        replies = [use("ask_cau", question="추천"), {"content": "어떤 재질을 쓰시나요?"}, {"content": "재질마다 알맞은 조건이 달라서 여쭤봤습니다."},
                   use("ask_cau", question="재질은 AL6061입니다."), make(), *review()]
        async with desk(replies, cau_ask=ask) as (work, _):
            self.assertIsNone((await work.say("슬롯 3개"))["plan"])
            aside = await work.say("그건 왜 물어봐요?")  # 답이 아닌 말은 중앙대로 넘기지 않습니다.
            self.assertEqual((called(aside), len(calls), aside["lines"][-1]["text"]), ([], 1, "재질마다 알맞은 조건이 달라서 여쭤봤습니다."))
            final = await work.say("AL6061")
            self.assertEqual((called(final), {thread for thread, _ in calls}), (["cau_process", "skku_robot"], {final["id"]}))
            self.assertTrue(calls[1][1].startswith("재질은 AL6061입니다."))

    async def test_model_answers_cau_itself_when_it_already_knows(self):
        replies = iter(["어떤 재질인가요?", ANSWER])
        async with desk([use("ask_cau", question="추천"), use("ask_cau", question="AL6061입니다."), make(), *review()], cau_ask=lambda **kw: next(replies)) as (work, _):
            state = await work.say("AL6061 판재에 슬롯 3개, 깊이 1 mm")
            self.assertEqual((called(state), state["reviewed"]), (["cau_process", "cau_process", "skku_robot"], True))

    async def test_conditions_nobody_said_are_refused(self):
        for replies in (None, [use("ask_cau", question="추천")], [use("ask_cau", question="추천"), make(**{RPM: 5500})]):  # LLM 없음, 도중에 끊김, 지어낸 숫자
            async with desk(replies, cau_ask=lambda **kw: ANSWER) as (work, _):
                state = await work.say("슬롯 3개")
                self.assertEqual((called(state), latest(state)[0]["text"], state["plan"]), (["cau_process"], ANSWER, None))
        async with desk([use("ask_cau", question="추천"), make(), {"content": "공구를 6 mm로 바꿀까요?"}], cau_ask=lambda **kw: ANSWER) as (work, asked):
            self.assertIsNone((await work.say("8 mm 엔드밀로 슬롯 3개"))["plan"])  # 사용자가 정한 값은 말없이 바꾸지 못합니다.
            self.assertIn("사용자가 엔드밀을 8 mm로 정했습니다", asked[-1]["messages"][-1]["content"])

    async def test_explicit_result_takes_priority_without_model(self):
        reply = {"answer": "예전 조건은 3000 또는 3200 rpm이었습니다.", "result": VALUES}
        async with desk(cau_ask=lambda **kw: reply) as (work, _):
            state = await work.say("슬롯 3개, 깊이 1 mm")
            self.assertEqual({k: state["plan"]["input"][k] for k in VALUES}, VALUES)

    async def test_user_can_fill_in_what_cau_left_out(self):
        raw = "엔드밀 6 mm, 이송 420 mm/min으로 제안합니다. 회전수는 미정입니다."
        replies = [use("ask_cau", question="추천"), {"content": "회전수는 얼마로 할까요?"}, make(slot_count=2, **{TOOL: 8, STEP: None}), *review()]
        async with desk(replies, cau_ask=lambda **kw: raw) as (work, _):
            await work.say("8 mm 엔드밀로 슬롯 2개, 깊이 1 mm")
            state = await work.say("4500")
            job = state["plan"]["input"]
            self.assertEqual((called(state), job[TOOL], job[RPM], job[FEED]), (["skku_robot"], 8, 4500, 420))
            self.assertEqual((sources(state)[RPM], sources(state)[FEED]), ("사용자", "중앙대"))

    async def test_model_explains_when_skku_cannot_make_it(self):
        replies = [use("ask_cau", question="추천"), make(slot_count=1, length_mm=120, direction="y"), {"content": "105 mm까지 됩니다. 바꿀까요?"}]
        async with desk(replies, cau_ask=lambda **kw: ANSWER) as (work, _):
            state = await work.say("6 mm 엔드밀로 좌우로 슬롯 1개, 길이 120 mm")
            self.assertFalse(state["plan"]["possible"])
            self.assertEqual((state["lines"][-1]["text"], state["lines"][-1]["by"]), ("105 mm까지 됩니다. 바꿀까요?", "LLM"))


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_scenario_keeps_final_stage_until_conditions_are_clear(self):
        raw = iter(["조건 제안입니다.", "조정했습니다.", "4000~5000 rpm, 이송 420 mm/min", ANSWER])
        decisions = [use("decide_cau", action="inform"), use("decide_cau", action="inform"),
                     use("decide_cau", action="clarify", question="회전수를 확정해 주세요."), apply()]
        with patch.object(Llm, "ask", new=AsyncMock(side_effect=decisions)):
            async with mixed_site(supervisor_mode="scenario", cau_ask=lambda **kw: next(raw), llm=LLM) as client:
                session = (await client.post("/client/api/sessions")).json()
                url = "/client/api/sessions/" + session["id"]
                for i, (text, completed) in enumerate(zip(("추천", "조정", "확정", "4500 rpm", "계산"), (1, 2, 2, 3, 4))):
                    (await client.post(url, json={"revision": i, "text": text})).raise_for_status()
                    async with asyncio.timeout(20):
                        while (session := (await client.get(url)).json())["busy"]:
                            await asyncio.sleep(.02)
                    self.assertEqual(session["completed"], completed, session["turns"][-1])
                self.assertTrue(session["turns"][2]["needs_input"])
                self.assertIn("회전수", session["turns"][2]["answer"])

    async def test_chained_workflow_asks_before_skku(self):
        replies = iter(["4000~5000 rpm, 이송 420 mm/min", ANSWER])
        decisions = [use("decide_cau", action="clarify", question="회전수는요?"), apply()]
        with patch.object(Llm, "ask", new=AsyncMock(side_effect=decisions)):
            async with mixed_site(cau_ask=lambda **kw: next(replies), llm=LLM) as client:
                first = (await client.post("/workflow", json=visit("PENDING", input=SMALL))).raise_for_status().json()
                self.assertEqual(first["status"], "input_required")
                self.assertEqual(set(first["artifacts"]), {"process_plan"})
                final = (await client.post("/workflow", json=visit("OK", input=SMALL))).raise_for_status().json()
                self.assertEqual(final["status"], "completed", final["errors"])
                self.assertEqual(final["artifacts"]["machining_conditions"][FEED], 420)
