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


class WorkTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_reply_and_verified_pass_depth_reach_skku(self):
        raw = "6,000 rpm과 500 mm/min은 이전 조건입니다. " + "비교 설명 " * 120 + ANSWER
        replies = [use("ask_cau", question="추천"), apply(), *review()]
        async with desk(replies, cau_ask=lambda **kw: raw) as (work, asked):
            state = await work.say("슬롯 3개, 깊이 1 mm")
            self.assertEqual(called(state), ["cau_process", "skku_robot"])
            self.assertEqual(latest(state)[0]["text"], raw)
            self.assertEqual(len(asked), 4)
            self.assertEqual(asked[1]["model"], asked[0]["model"])
            self.assertEqual(asked[1]["tool_choice"]["function"]["name"], "decide_cau")
            self.assertEqual(json.loads(asked[1]["messages"][-1]["content"])["cau"], raw)
            self.assertEqual({sources(state)[k] for k in VALUES}, {"중앙대"})
            self.assertEqual({k: state["plan"]["input"][k] for k in VALUES}, VALUES)
            self.assertEqual({z for _, _, z in positions(state["plan"]["gcode"]) if z < 0}, {-.25, -.5, -.75, -1})
            self.assertTrue(state["reviewed"])
            own = [call["function"]["name"] for line in asked[2]["messages"] for call in line.get("tool_calls") or []]
            self.assertEqual(own, ["ask_cau", "make_gcode"])  # 맡긴 기록이 없으면 모델이 같은 일을 또 시킵니다.

    async def test_choice_resumes_locally_and_prevents_parallel_calculation(self):
        raw = "생산성은 6,000 rpm, 500 mm/min이고 품질은 4,500 rpm, 420 mm/min입니다. 6 mm 엔드밀, 회당 0.25 mm."
        combined = use("make_gcode", slot_count=1, depth_mm=1)
        combined["tool_calls"].extend(use("ask_cau", question="추천")["tool_calls"])
        replies = [combined, use("decide_cau", action="clarify", question="생산성과 표면 품질 중 어느 쪽인가요?"),
                   apply(), *review()]
        async with desk(replies, cau_ask=lambda **kw: raw) as (work, asked):
            state = await work.say("슬롯 2개, 깊이 1 mm")
            self.assertEqual(called(state), ["cau_process"])
            self.assertIsNone(state["plan"])
            self.assertTrue(state["lines"][-1]["needs_input"])
            self.assertEqual(state["lines"][-1]["who"], "supervisor")
            state = await work.say("표면 품질")
            context = json.loads(asked[2]["messages"][-1]["content"])
            self.assertEqual(context["cau"], raw)
            self.assertEqual(context["history"][-1]["text"], "표면 품질")
            self.assertEqual(called(state), ["skku_robot"])
            self.assertEqual(state["plan"]["input"]["slot_count"], 2)
            self.assertEqual(state["plan"]["input"][RPM], 4500)

    async def test_cau_question_returns_to_same_thread(self):
        calls = []

        async def ask(*, thread_id, message):
            calls.append((thread_id, message))
            return "어떤 재질인가요?" if len(calls) == 1 else ANSWER

        replies = [use("ask_cau", question="추천"), use("decide_cau", action="relay"), apply(), *review()]
        async with desk(replies, cau_ask=ask) as (work, asked):
            first = await work.say("슬롯 3개")
            self.assertTrue(first["lines"][-1]["needs_input"])
            self.assertIsNone(first["plan"])
            final = await work.say("AL6061")
            self.assertEqual([thread for thread, _ in calls], [first["id"], first["id"]])
            self.assertEqual(calls[0][1].splitlines()[0], "추천")
            self.assertIn("step_down_mm", calls[0][1])
            self.assertEqual(calls[1][1], "AL6061")
            self.assertEqual(called(final), ["cau_process", "skku_robot"])
            self.assertIn(ANSWER, json.dumps(asked[-1]["messages"], ensure_ascii=False))  # 두 번째 답도 기억에 남습니다.

    async def test_no_model_or_model_failure_does_not_guess_conditions(self):
        for replies in (None, [use("ask_cau", question="추천")],
                        [use("ask_cau", question="추천"), apply(evidence(RPM, 5500))]):
            async with desk(replies, cau_ask=lambda **kw: ANSWER) as (work, _):
                state = await work.say("슬롯 3개")
                self.assertEqual(called(state), ["cau_process"])
                self.assertEqual(latest(state)[0]["text"], ANSWER)
                self.assertTrue(state["lines"][-1]["needs_input"])
                self.assertIsNone(state["plan"])

    async def test_explicit_result_takes_priority_without_model(self):
        reply = {"answer": "예전 조건은 3000 또는 3200 rpm이었습니다.", "result": VALUES}
        async with desk(cau_ask=lambda **kw: reply) as (work, _):
            state = await work.say("슬롯 3개, 깊이 1 mm")
            self.assertEqual({k: state["plan"]["input"][k] for k in VALUES}, VALUES)

    async def test_user_answer_and_explicit_tool_have_priority_over_defaults(self):
        raw = "엔드밀 6 mm, 이송 420 mm/min으로 제안합니다. 회전수는 미정입니다."
        replies = [use("ask_cau", question="추천"), apply(evidence(FEED)),
                   apply(evidence(FEED), evidence(RPM, quote="4500", source="user")), *review()]
        async with desk(replies, cau_ask=lambda **kw: raw) as (work, _):
            question = await work.say("8 mm 엔드밀로 슬롯 2개, 깊이 1 mm")
            self.assertIn("회전수", question["lines"][-1]["text"])
            state = await work.say("4500")
            self.assertEqual(called(state), ["skku_robot"])
            job = state["plan"]["input"]
            self.assertEqual((job[TOOL], job[RPM], job[FEED], job[STEP]), (8, 4500, 420, .2))
            self.assertEqual(sources(state)[RPM], "사용자")

    async def test_model_explains_when_skku_cannot_make_it(self):
        replies = [use("ask_cau", question="추천"), apply(message="길이 120 mm로 부탁드립니다."), {"content": "105 mm까지 됩니다. 바꿀까요?"}]
        async with desk(replies, cau_ask=lambda **kw: ANSWER) as (work, _):
            state = await work.say("6 mm 엔드밀로 좌우로 슬롯 1개, 길이 120 mm")
            self.assertFalse(state["plan"]["possible"])
            self.assertEqual((state["lines"][-1]["text"], state["lines"][-1]["by"]), ("105 mm까지 됩니다. 바꿀까요?", "LLM"))

    async def test_explanation_does_not_start_computation(self):
        replies = [use("ask_cau", question="추천 이유"), use("decide_cau", action="inform")]
        async with desk(replies, cau_ask=lambda **kw: ANSWER) as (work, _):
            state = await work.say("추천 이유만 설명해 줘")
            self.assertEqual(called(state), ["cau_process"])
            self.assertEqual(state["lines"][-1]["text"], ANSWER)
            self.assertIsNone(state["plan"])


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
