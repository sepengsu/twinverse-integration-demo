"""자율 작업실은 문의에 특정 단어가 있어도 모델보다 먼저 CAU를 호출하지 않습니다."""

import unittest
from unittest.mock import AsyncMock

from agent_shared.config import load_config
from super_agent.supervisor.agent import Work
from tests.test_work import CAU, called, desk, latest, use


SLOT = "너비 3mm 깊이 0.1mm 정도 슬롯 가공을 진행하려고 하는데 가능한 머신이 있을까?"


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_supervisor_can_reply_without_any_agent(self):
        questions = (SLOT, "이 장비로 가공이 안 되나요?", "그럼 가능해?", "가공조건을 확인해주세요")
        async with desk([{"content": "우선 재질을 알려 주세요."} for _ in questions]) as (work, asked):
            for text in questions:
                state = await work.say(text)
                self.assertEqual(called(state), [])
                self.assertEqual(asked[-1]["messages"][-1]["content"], text)
                self.assertEqual(state["lines"][-1]["by"], "LLM")
            self.assertEqual(len(asked), len(questions))

    async def test_sufficient_conditions_can_go_directly_to_skku(self):
        actions = [use("make_gcode", message="좌우 슬롯 두 개를 계산해 주세요.", slot_count=2, direction="y", depth_mm=.1,
                       tool_diameter_mm=6, spindle_speed_rpm=4500, feed_rate_mm_min=420,
                       evidence={"tool_diameter_mm": "6 mm", "spindle_speed_rpm": "4500 rpm", "feed_rate_mm_min": "420 mm/min"}),
                   use("judge", ok=True, seen="좌우 슬롯 두 개"), {"content": "계산했습니다."}]
        async with desk(actions) as (work, _):
            state = await work.say("가공조건 확인했어요. 6 mm 엔드밀, 4500 rpm, 이송 420 mm/min으로 좌우 슬롯 2개를 만들어 줘")
            self.assertEqual(called(state), ["skku_robot"])
            self.assertTrue(state["reviewed"])

    async def test_explanations_do_not_resend_the_question_or_lose_the_session(self):
        calls = []
        inputs = [SLOT, "  AL6061\n입니다.  ", "6 mm  엔드밀"]
        replies = iter([{"answer": "재질은 무엇인가요?", "result": None},
                        "사용할 공구를 알려 주세요.", {"answer": "추천 조건입니다.", "result": CAU}])

        def ask(*, thread_id, message):
            calls.append((thread_id, message))
            return next(replies)

        actions = [use("ask_cau", question="150 x 105 x 10 mm 판재로 검토해 주세요.", material="SUS304"),
                   {"content": "소재마다 가공조건이 다르기 때문입니다."},
                   use("ask_cau", question="다른 소재로 해 주세요."), {"content": "사용할 공구를 알려 주세요."},
                   use("ask_cau"), {"content": "추천을 확인했습니다."},
                   {"content": "방금 받은 추천 조건입니다."}]
        async with desk(actions, cau_ask=ask) as (work, asked):
            first = await work.say(inputs[0])
            self.assertTrue(latest(first)[0]["needs_input"])
            tool = next(t["function"] for t in asked[0]["tools"] if t["function"]["name"] == "ask_cau")
            self.assertEqual(tool["parameters"]["properties"], {})
            self.assertFalse(tool["parameters"]["additionalProperties"])
            self.assertEqual(called(await work.say("가공조건에 재질이 왜 필요한가요?")), [])
            followup = await work.say(inputs[1])
            self.assertEqual(followup["lines"][-1]["text"], "사용할 공구를 알려 주세요.")
            state = await work.say(inputs[2])
            self.assertEqual(latest(state)[0]["text"], "추천 조건입니다.")
            self.assertEqual(state["lines"][-1]["text"], "추천을 확인했습니다.")
            self.assertEqual(called(await work.say("추천 조건을 다시 설명해 줘")), [])
            self.assertNotIn("앞뒤(X) 150", asked[0]["messages"][0]["content"])
            self.assertNotIn("150 mm", str(asked[-1]["messages"]))
            self.assertNotIn("105 mm", str(asked[-1]["messages"]))
            self.assertEqual(calls, [(first["id"], text) for text in inputs])
            sent = [line for line in state["lines"] if line.get("to") == "cau_process"]
            self.assertEqual([line["text"] for line in sent], inputs)
            self.assertTrue(all(line["by"] == "사용자" for line in sent))
            snapshot = (await work.client.get("/dashboard/api/snapshot")).json()
            payloads = [e["data"]["body"]["task"]["message"]["parts"][0]["data"] for e in snapshot["events"]
                        if e["kind"] == "kafka_request" and e["target"] == "cau_process"]
            self.assertEqual([p["constraints"]["goal"] for p in payloads], inputs)
            self.assertIsNone(payloads[0].get("material"))
            self.assertIsNone(payloads[1].get("material"))  # 원문을 서버에서 재질로 파싱하지 않습니다.
            self.assertEqual(len(asked), 7)
            self.assertIsNone(state["plan"])

    async def test_model_outage_does_not_select_an_agent(self):
        async with desk([]) as (work, asked):
            state = await work.say(SLOT)
            self.assertEqual(len(asked), 1)
            self.assertEqual(called(state), [])
            self.assertIn("기관 호출을 보류", state["lines"][-1]["text"])

    async def test_enabled_model_without_a_key_does_not_start_a_cau_request(self):
        config = load_config("config/unist_visit.yaml", "site.env.example", site_mode="aws")
        config.llm.work_llm_enabled, config.llm.keys = True, {}
        work = Work(config, AsyncMock())
        await work.turn("슬롯 두 개를 만들어 줘")
        work.executor.run.assert_not_awaited()
        self.assertIn("기관 호출을 보류", work.lines[-1]["text"])

    async def test_disabled_model_does_not_send_unrelated_chat_to_cau(self):
        async with desk() as (work, _):
            for text in ("안녕하세요", SLOT, "기존 가공조건은 무엇인가요?"):
                self.assertEqual(called(await work.say(text)), [])

    async def test_explicit_plan_waits_for_cau_and_user_approval(self):
        replies = iter([{"answer": "소재를 알려 주세요.", "result": None},
                        {"answer": "추천 조건입니다.", "result": CAU}])
        actions = [use("ask_cau"), use("ask_cau"), {"content": "추천 조건으로 진행할까요?"},
                   use("make_gcode", slot_count=2, direction="y", depth_mm=.1),
                   use("judge", ok=True, seen="슬롯 두 개"), {"content": "계산했습니다."}]
        async with desk(actions, cau_ask=lambda **kw: next(replies)) as (work, _):
            first = await work.say("가공 조건을 추천하고 좌우로 슬롯 2개 G-code를 만들어 줘")
            self.assertEqual(called(first), ["cau_process"])
            proposal = await work.say("AL6061")
            self.assertEqual(called(proposal), ["cau_process"])
            self.assertIn("진행할까요", proposal["lines"][-1]["text"])
            self.assertIsNone(proposal["plan"])
            final = await work.say("네, 그 조건으로 진행해 주세요.")
            self.assertEqual(called(final), ["skku_robot"])
            self.assertEqual(final["plan"]["input"]["slot_count"], 2)
            self.assertTrue(final["reviewed"])
