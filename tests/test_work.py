"""대화로 일하는 Supervisor 시험. 외부 기관과 LLM은 로컬 대역으로, SKKU는 Kafka 워커로 시험합니다."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import tempfile
from pathlib import Path
import unittest
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import SecretStr
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from agent_shared.config import load_config
from super_agent.supervisor import agent
from super_agent.supervisor.app import create_supervisor_app
from super_agent.supervisor.rules import read_wishes, send_kind
from super_agent.supervisor.kafka_a2a_client import _signature
from super_agent.supervisor.a2a_client import A2AClientError
from unist.receive import Receiver
from tests.site_support import free_port, serve
from tests.test_kafka_transport import mixed_site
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
            "4,500 RPM, 420 mm/분": {"spindle_speed_rpm": 4500, "feed_rate_mm_min": 420},
            "엔드밀 6 cm, 이송 420 mm/s, 회전수 -50 rpm": {},
            "홈을 앞뒤로 길게 2개": {"slot_count": 2, "direction": "x"},
            "네 개, Y축 방향": {"slot_count": 4, "direction": "y"},
            "앞뒤로": {"direction": "x"},
            "고정 구멍 앞뒤로 하나씩, 홈 2개": {"slot_count": 2},
            "구멍을 사이에 두고 앞뒤에 홈을 하나씩": {},
        }.items():
            with self.subTest(text=text):
                self.assertEqual(read_wishes(text), expected)

    async def test_approval_and_layout_can_arrive_in_separate_turns(self):
        async with desk(cau=CAU) as (work, _):
            start = await work.say("판재에 깊이 0.1 mm로 슬롯을 만들고 싶어요")
            self.assertEqual((called(start), start["plan"]), (["cau_process"], None))
            question = start["lines"][-1]
            self.assertTrue(question["needs_input"])
            self.assertIn("6,000 rpm", question["text"])
            self.assertIn("몇 개", question["text"])
            self.assertIn("가공 경로", question["text"])

            partial = await work.say("네 개, 앞뒤로")
            self.assertEqual((called(partial), partial["plan"]), ([], None))
            self.assertIn("진행할까요?", partial["lines"][-1]["text"])
            self.assertNotIn("몇 개", partial["lines"][-1]["text"])
            self.assertNotIn("가공 경로", partial["lines"][-1]["text"])
            for text in ("아니요", "그 조건으로 진행하지 마", "왜 이 조건인가요?"):
                denied = await work.say(text)
                self.assertEqual((called(denied), denied["plan"]), ([], None))
            agreed = await work.say("네, 그 조건으로 진행해 주세요.")
            self.assertEqual(called(agreed), ["skku_robot"])
            job = agreed["plan"]["input"]
            self.assertEqual((job["slot_count"], job["direction"], job["depth_mm"]), (4, "x", .1))
            changed = await work.say("3개로 바꿔줘")
            self.assertEqual((called(changed), changed["plan"]["input"]["direction"]), (["skku_robot"], "x"))

    async def test_approval_alone_fills_neither_count_nor_path(self):
        async with desk(cau=CAU) as (work, _):
            await work.say("슬롯을 만들어 줘")
            missing = await work.say("응")
            self.assertIsNone(missing["plan"])
            self.assertIn("몇 개", missing["lines"][-1]["text"])
            self.assertNotIn("진행할까요?", missing["lines"][-1]["text"])
            missing = await work.say("좌우로")
            self.assertIsNone(missing["plan"])
            self.assertNotIn("가공 경로", missing["lines"][-1]["text"])
            state = await work.say("3")
            self.assertEqual(called(state), ["skku_robot"])
            self.assertEqual(state["plan"]["input"]["depth_mm"], .1)

    async def test_user_can_withdraw_approval_while_layout_is_missing(self):
        async with desk(cau=CAU) as (work, _):
            await work.say("슬롯 만들어 주세요")
            await work.say("네")
            paused = await work.say("3개 좌우로 하되, 지금은 생성하지 마")
            self.assertEqual((called(paused), paused["plan"]), ([], None))
            self.assertIn("보류", paused["lines"][-1]["text"])
            self.assertIsNone((await work.say("2개로 바꿔 줘"))["plan"])

    async def test_explicit_user_values_and_delegated_layout(self):
        async with desk(cau=CAU) as (work, _):
            ready = await work.say("6 mm 엔드밀, 4500 rpm, 이송 420 mm/min, 좌우로 슬롯 2개")
            self.assertEqual(called(ready), ["skku_robot"])
            self.assertEqual(ready["plan"]["input"]["depth_mm"], .1)
        async with desk(cau=CAU) as (work, _):
            proposal = await work.say("슬롯의 개수와 방향은 알아서 정해 줘")
            self.assertEqual(called(proposal), ["cau_process"])
            self.assertNotIn("몇 개", proposal["lines"][-1]["text"])
            result = await work.say("네")
            self.assertEqual(called(result), ["skku_robot"])
            self.assertEqual(sources(result)["slot_count"], "Supervisor")

    async def test_picks_only_the_agents_each_instruction_needs(self) -> None:
        async with desk() as (work, _):
            first = await work.say("6 mm 엔드밀로 좌우로 슬롯 3개, 묻지 말고 만들어 줘")
            check = latest(first)[-1]
            self.assertEqual((check["agent"], check["state"], check["picture"]), ("supervisor", "done", None))
            self.assertEqual((check["values"][0], check["via"], check["by"]), (["슬롯", "3개"], "실측", "규칙"))
            self.assertEqual(called(first), ["cau_process", "skku_robot"])
            self.assertTrue(first["plan"]["possible"])
            sent = [line["to"] for line in first["lines"] if line.get("to")]
            self.assertEqual(sent, ["cau_process", "skku_robot"])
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
            self.assertEqual(called(material), ["cau_process"])
            self.assertFalse(material["reviewed"])
            self.assertIn("진행할까요?", material["lines"][-1]["text"])
            self.assertEqual(called(await work.say("응")), ["skku_robot"])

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
                self.assertEqual(state["lines"][-2]["text"], question)
                self.assertEqual(state["lines"][-1]["text"], question)
            aside = await work.say("SKKU 불러서 G코드 만들어 줘")
            self.assertEqual((called(aside), len(calls), aside["plan"]), ([], 2, None))
            # 중앙대의 공구 질문에 대한 "네"는 아직 보지 못한 추천을 승인하지 않습니다.
            state = await work.say("네")
            self.assertEqual(called(state), ["cau_process"])
            self.assertEqual(latest(state)[0]["text"], answer)
            self.assertIn("가공 경로", state["lines"][-1]["text"])
            state = await work.say("그 조건으로, 좌우로 해줘")
            self.assertEqual(called(state), ["skku_robot"])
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
            proposal = await work.say("슬롯 2개, 깊이 1 mm, 좌우로")
            self.assertEqual(called(proposal), ["cau_process"])
            self.assertIn("9,000 rpm", proposal["lines"][-1]["text"])
            state = await work.say("네")
        job, who = state["plan"]["input"], sources(state)
        self.assertEqual((job["tool_diameter_mm"], job["spindle_speed_rpm"], job["feed_rate_mm_min"], job["step_down_mm"]), (8, 9000, 480, 0.4))
        self.assertEqual({who[key] for key in ("tool_diameter_mm", "spindle_speed_rpm", "feed_rate_mm_min", "step_down_mm")}, {"중앙대"})
        self.assertNotIn("연습용", state["lines"][-1]["text"])
        self.assertIn("UNIST에 꽂힌 공구가 8 mm인지 확인해 주세요", state["lines"][-1]["text"])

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
            self.assertFalse(result["reviewed"])
            result = await work.say("네, 좌우로")
            self.assertTrue(result["reviewed"])
            self.assertEqual(result["plan"]["input"]["tool_diameter_mm"], 6)

    async def test_synthetic_conditions_make_no_gcode(self) -> None:
        with self.assertRaises(ValueError):
            make_plan({}, {"metadata": {"demo": True}})

    async def test_asks_before_changing_what_the_user_decided(self) -> None:
        async with desk() as (work, _):
            long = await work.say("좌우로 슬롯 3개, 길이 120 mm, 깊이 1 mm. 묻지 말고 만들어 줘")
            self.assertFalse(long["plan"]["possible"])
            self.assertIn("105 mm", long["lines"][-1]["text"])
            self.assertTrue(long["lines"][-1]["text"].endswith("진행할까요?"))
            agreed = await work.say("이 값으로 진행")
            self.assertEqual((agreed["plan"]["possible"], agreed["plan"]["input"]["length_mm"]), (True, 105))
            self.assertTrue(agreed["reviewed"])
            again = await work.say("길이 200")
            self.assertFalse(again["plan"]["possible"])
            self.assertFalse(again["reviewed"])
            other = await work.say("그럼 90으로 해줘")
            self.assertEqual((other["plan"]["possible"], other["plan"]["input"]["length_mm"]), (True, 90))
            vague = await work.say("좀 더 예쁘게")
            self.assertEqual(called(vague), [])
            self.assertIn("숫자로", vague["lines"][-1]["text"])

    async def test_separate_sessions_busy_revision_origin_and_history(self) -> None:
        async with desk() as (work, _):
            second = Desk(work.client)
            await second.create()
            given = {"text": "슬롯 3개 좌우로 묻지 말고 만들어줘", "revision": 0}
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
    async def test_early_model_call_cannot_supply_approval_or_invent_layout(self):
        eager = use("make_gcode", slot_count=7, direction="x", depth_mm=1)
        eager["tool_calls"].extend(use("make_gcode", slot_count=6, direction="x", depth_mm=1)["tool_calls"])
        actions = [use("ask_cau", question="추천 조건"), eager,
                   use("make_gcode", slot_count=3, depth_mm=.1), use("judge", ok=True, seen="홈 세 개"), {"content": "완료"}]
        async with desk(actions, cau=CAU) as (work, asked):
            pending = await work.say("슬롯 만들어 줘")
            self.assertEqual((called(pending), pending["plan"]), (["cau_process"], None))
            self.assertIn("몇 개", pending["lines"][-1]["text"])
            self.assertIn("가공 경로", pending["lines"][-1]["text"])
            self.assertEqual(len(asked), 2)
            final = await work.say("응, 그 조건으로 슬롯 3개 좌우로")
            self.assertEqual(called(final), ["skku_robot"])
            self.assertEqual(final["plan"]["input"]["direction"], "y")
            self.assertTrue(final["reviewed"])

    async def test_question_blocks_parallel_tools_until_the_user_replies(self):
        replies = iter([{"answer": "재질은요?", "result": None}, {"answer": "조건 확정", "result": {
            "spindle_speed_rpm": 4500, "feed_rate_mm_min": 420, "tool_diameter_mm": 6, "step_down_mm": 0.2,
        }}])
        combined = use("make_gcode", slot_count=3, depth_mm=1)
        combined["tool_calls"].extend(use("ask_cau", question="공정조건")["tool_calls"])
        answers = [combined, use("ask_cau", question="AL6061입니다."), use("make_gcode", message="슬롯 3개를 부탁드립니다.", slot_count=3, depth_mm=1),
                   use("judge", ok=True, seen="슬롯 세 개"), {"content": "완료"}]
        async with desk(answers, cau_ask=lambda **kwargs: next(replies)) as (work, asked):
            state = await work.say("6 mm 엔드밀, 4500 rpm, 이송 420 mm/min, 절입 0.2 mm로 좌우 슬롯 3개")
            self.assertEqual((called(state), len(asked)), (["cau_process"], 1))
            self.assertEqual((state["lines"][-2]["text"], state["lines"][-1]["text"]), ("재질은요?", "재질은요?"))
            state = await work.say("AL6061")
            self.assertEqual(called(state), ["cau_process", "skku_robot"])
            tools = [m for m in asked[1]["messages"] if m["role"] == "tool"]
            self.assertEqual([m["tool_call_id"] for m in tools], ["call-ask_cau", "call-make_gcode"])
            self.assertIn("skipped", json.loads(tools[-1]["content"]))
            self.assertTrue(state["reviewed"])
        # 중앙대에는 질문과 답을 그대로 전하고 성균관대에는 별도 계산 요청을 남깁니다.
        self.assertEqual([(line["who"], line.get("agent") or line.get("to")) for line in state["lines"]], [
            ("user", None), ("supervisor", "cau_process"), ("agent", "cau_process"), ("supervisor", None),
            ("user", None), ("supervisor", "cau_process"), ("agent", "cau_process"),
            ("supervisor", "skku_robot"), ("agent", "skku_robot"), ("agent", "supervisor"), ("supervisor", None)])
        self.assertEqual([state["lines"][n]["text"] for n in (1, 5, 7)],
                         [state["lines"][0]["text"], "AL6061", "슬롯 3개를 부탁드립니다."])
        self.assertIn("슬롯 3개", state["lines"][8]["text"])
        self.assertEqual(state["lines"][8]["via"], "Kafka")

    async def test_llm_chooses_agents_and_corrects_itself(self) -> None:
        answers = [use("ask_cau", question="AL6061 방열용 홈", material="AL6061"), use("make_gcode", slot_count=20, depth_mm=2, direction="y", step_down_mm=1.5),
                   use("make_gcode", slot_count=20, depth_mm=2, direction="y"), use("make_gcode", slot_count=5, depth_mm=2, direction="y"), use("judge", ok=True, seen="홈 5개가 고르게 놓임"), {"content": "방열용 홈 5개를 만들었습니다."}]
        async with desk(answers) as (work, asked):
            state = await work.say("AL6061 판재에 방열용 홈을 파줘. 깊이는 2 mm. 묻지 말고 알아서 해줘")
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
            state = await work.say("방열용 홈을 묻지 말고 알아서 파줘")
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
            state = await work.say("슬롯 3개 좌우로 묻지 말고 만들어줘")
        self.assertEqual((state["lines"][-1]["text"], latest(state)[-1]["title"]), ("확인했습니다.", "검토"))
        self.assertIn("아직 결과를 확인하지 않았습니다", asked[3]["messages"][-1]["content"])

    async def test_checks_by_numbers_when_there_is_no_picture(self) -> None:
        for given in ({"camera": False}, {"blind": True}):
            answers = [use("ask_cau", question="조건"), use("make_gcode", slot_count=3, depth_mm=1), use("judge", ok=True, seen="잰 값이 맞음"), {"content": "됐습니다."}]
            with self.subTest(given):
                async with desk(answers, **given) as (work, asked):
                    state = await work.say("슬롯 3개 좌우로 묻지 말고 만들어줘")
                self.assertEqual((latest(state)[-1]["via"], latest(state)[-1]["picture"], state["lines"][-1]["text"]), ("실측", None, "됐습니다."))
                self.assertEqual(sum(map(pictures, asked)), 0)
                self.assertEqual(any("그림을 읽지 못하는 모델" in line["text"] for line in state["lines"]), "blind" in given)

    async def test_rules_take_over_when_the_llm_stops_answering(self) -> None:
        async with desk([use("ask_cau", question="조건")]) as (work, _):
            state = await work.say("슬롯 4개, 깊이 1 mm")
            self.assertEqual(called(state), ["cau_process"])
            self.assertIsNone(state["plan"])
            self.assertIn("503", next(line["text"] for line in state["lines"] if line["who"] == "note"))
            state = await work.say("응, 좌우로")
        self.assertEqual(called(state), ["skku_robot"])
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


class UnistMessageTests(unittest.IsolatedAsyncioTestCase):
    """검토된 계획으로 시작합니다. 서버나 기관 워커를 띄우지 않고 Kafka 송수신만 대체합니다."""

    async def asyncSetUp(self):
        config = load_config("config/unist_visit.yaml", "site.env.example", site_mode="aws")
        config.supervisor.mode, config.supervisor.record_dir = "autonomous", None
        config.llm.work_llm_enabled = False
        config.kafka.bootstrap_servers = "test.invalid:9092"
        config.kafka.unist_token = SecretStr("test-only")
        app = create_supervisor_app(config)
        dashboard = app.state.dashboard
        self.hub = dashboard.hub
        self.enterContext(patch.object(self.hub, "send", self.send))
        client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test"))
        self.addAsyncCleanup(dashboard.workshop.close)
        self.room = Desk(client)
        await self.room.create()
        work = next(iter(dashboard.workshop.sessions.values()))
        self.work = work
        work.plan = {"plan_id": "sample", "possible": True, "names": {"real": "sample.nc", "lifted": "sample-test.nc"},
                     "gcode": "sample", "lifted_gcode": "trial", "input": {"tool_diameter_mm": 3, "spindle_speed_rpm": 4500},
                     "notes": ["바이스 상태 확인"]}
        work.reviewed, work.plan_revision = "sample", work.revision
        self.sent = []
        self.reply = ("COMPLETED", "가공을 마쳤고 스핀들도 껐습니다.")

    async def send(self, endpoint, request):
        self.assertEqual(request.target_agent, "unist_task")
        self.sent.append(request)
        state, text = self.reply
        task = {"id": "UNIST-1", "status": {"state": "TASK_STATE_" + state, "message": {
            "messageId": state, "role": "ROLE_AGENT", "parts": [{"text": text}]}},
            "artifacts": [{"name": "machine_state", "artifactId": "machine_state", "parts": [
                {"data": {"available": True, "message": "Actual axis values.", "machining_ended": None}}]}]}
        reply = {key: getattr(request, key) for key in ("correlation_id", "global_task_id", "request_id")}
        self.hub._deliver(json.dumps({**reply, "source_agent": "unist_task", "task": task}).encode())

    async def test_approved_instructions_and_answer_with_machine_state(self):
        waiting = await self.room.say("가공용을 UNIST에 보내 주세요.")
        self.assertFalse(self.sent)
        state = await self.room.click(True)
        request, = self.sent
        message, data = request.task["message"]["parts"]
        self.assertEqual(message["text"], waiting["offer"]["message"])
        self.assertEqual(message["text"], "3 mm 엔드밀용 G-code입니다. 스핀들을 4,500 rpm으로 켜고, 첨부한 G-code로 가공한 뒤, 끝나면 스핀들을 꺼 주세요.")
        self.assertEqual(data["data"]["file"]["filename"], "sample.nc")
        line = state["lines"][-1]
        self.assertEqual((line["state"], line["text"]), ("done", self.reply[1]))
        saved = (await self.room.client.get("/workflow/" + line["task_id"])).json()["artifacts"]
        self.assertEqual(saved["machine_state"]["message"], "Actual axis values.")
        self.assertEqual(saved["answer"]["message"], self.reply[1])

    async def test_failure_shows_unist_reason_not_telemetry(self):
        self.reply = ("FAILED", "12번째 줄에서 현장 정지됐습니다.")
        waiting = await self.room.say("시험용을 UNIST에 보내 줘")
        self.assertTrue(waiting["offer"]["lifted"])
        state = await self.room.click(True)
        self.assertEqual(self.sent[0].task["message"]["parts"][0]["text"], "스핀들은 켜지 말고, 첨부한 시험용 G-code를 그대로 돌려 주세요.")
        line = state["lines"][-1]
        self.assertEqual((line["state"], line["text"]), ("failed", self.reply[1]))

    async def test_question_with_machine_state_still_pauses_the_job(self):
        self.reply = ("INPUT_REQUIRED", "3 mm 공구가 맞나요?")
        await self.room.say("시험용을 보내 줘")
        state = await self.room.click(True)
        line = state["lines"][-1]
        self.assertEqual((line["state"], line["text"]), ("input_required", self.reply[1]))
        self.assertTrue(line["needs_input"])
        self.assertFalse(state["reviewed"])

    async def test_cancel_shows_unist_response_with_machine_state(self):
        self.reply = ("WORKING", "파일을 받았습니다.")
        await self.room.say("시험용을 보내 줘")
        await self.room.click(True, wait=.1)
        self.reply = ("CANCELED", "가공을 멈추고 스핀들을 껐습니다.")
        await self.room.client.post(self.room.path + "/cancel", json={})
        state = await self.room.settle()
        self.assertEqual(self.sent[-1].operation, "cancel")
        self.assertEqual(state["lines"][-2]["text"], self.reply[1])

    def model(self, *answers):
        self.work.config.llm.work_llm_enabled = True
        self.work.llm.address = "http://test.invalid"
        self.work.llm.key = "test-only"
        self.work.llm.model = "mock"
        mock = AsyncMock(side_effect=[{"role": "assistant", **a} if isinstance(a, dict) else a for a in answers])
        self.enterContext(patch.object(self.work.llm, "ask", mock))
        return mock

    async def test_model_chooses_from_conversation_but_never_confirms(self):
        ask = self.model({"content": "3 mm 엔드밀입니다."}, {"content": "UNIST에 보낼까요?"},
                         use("send_to_unist"), use("send_to_unist", real=True))
        for text in ("3 mm 엔드밀과 8 mm 엔드밀의 차이가 뭐야?", "그러면 다음 단계는?"):
            state = await self.room.say(text)
            self.assertTrue(state["reviewed"])
            self.assertIsNone(state["offer"])
        self.assertEqual(self.work.wishes, {})
        waiting = await self.room.say("응, 방금 만든 걸로 진행해")
        tools = ask.await_args.args[1]
        self.assertIn("send_to_unist", [t["function"]["name"] for t in tools])
        self.assertEqual(ask.await_count, 3)
        self.assertEqual(waiting["offer"]["filename"], "sample.nc")
        self.assertFalse(waiting["offer"]["lifted"])
        self.assertFalse(self.sent)
        final = await self.room.click(True)
        self.assertEqual(final["dispatched"], ["real"])
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0].signature)
        self.assertEqual(self.sent[0].task["message"]["parts"][0]["text"], waiting["offer"]["message"])
        duplicate = await self.room.say("아까 그거 한 번 더 보내 줘")
        self.assertIn("이미 전송", duplicate["lines"][-1]["text"])
        self.assertIsNone(duplicate["offer"])
        self.assertEqual(len(self.sent), 1)

    async def test_model_declines_recognizable_command_or_selects_trial(self):
        self.model({"content": "파일을 먼저 확인할까요?"}, use("send_to_unist", real=False),
                   use("send_to_unist", real=True), use("send_to_unist", real="false"),
                   use("send_to_unist", real=True, yes=True), use("send_to_unist", real=True))
        # 정규식으로 인식할 수 있는 문장이라도 모델의 실제 도구 호출만 확인 창을 엽니다.
        self.assertIsNone((await self.room.say("UNIST에 보내 줘"))["offer"])
        trial = await self.room.say("소재에 닿지 않게 공회전부터 부탁할게")
        self.assertEqual(trial["offer"]["filename"], "sample-test.nc")
        self.assertTrue((await self.room.click(False))["reviewed"])
        for text in ("시험용으로 부탁해", "보내 줘", "전송해 줘", "UNIST에 보내지 마"):
            self.assertIsNone((await self.room.say(text))["offer"])
        self.assertFalse(self.sent)

    async def test_changed_conditions_cannot_be_sent_even_if_model_insists(self):
        self.model({"content": "시간을 설명하겠습니다."}, use("send_to_unist", real=True),
                   use("judge", ok=True, seen="이전 결과"), {"content": "재계산이 필요합니다."},
                   use("send_to_unist", real=True))
        self.assertTrue((await self.room.say("가공 시간 알려 줘"))["reviewed"])
        changed = await self.room.say("공구를 8 mm로 바꿔서 UNIST에 보내 줘")
        self.assertFalse(changed["reviewed"])
        self.assertIsNone(changed["offer"])
        self.assertFalse((await self.room.say("그대로 검토해 줘"))["reviewed"])
        self.assertIsNone((await self.room.say("UNIST에 보내 줘"))["offer"])
        self.assertFalse(self.sent)

    async def test_new_material_or_geometry_invalidates_review_before_model_reply(self):
        changes = ("재질 SUS304로 변경해 줘", "슬롯 4개로 해 줄래?", "간격을 더 촘촘하게 해 줘", "깊이 0.5 mm로 바꿔 줘")
        self.model(*[{"content": "조건을 다시 확인하겠습니다."} for _ in changes])
        for text in changes:
            with self.subTest(text=text):
                self.work.reviewed = self.work.plan["plan_id"]
                state = await self.room.say(text)
                self.assertFalse(state["reviewed"])
                self.assertIsNone(state["offer"])
        self.assertFalse(self.sent)

    async def test_parallel_send_calls_cannot_open_multiple_dialogs(self):
        parallel = use("send_to_unist", real=True)
        parallel["tool_calls"].append({**use("send_to_unist", real=False)["tool_calls"][0], "id": "trial"})
        ask = self.model(parallel, {"content": "어느 파일을 보낼까요?"})
        state = await self.room.say("UNIST 전송에 쓸 파일 두 개를 비교해줘")
        self.assertTrue(state["reviewed"])
        self.assertIsNone(state["offer"])
        self.assertFalse(self.sent)
        self.assertEqual([m["tool_call_id"] for m in ask.await_args.args[0] if m["role"] == "tool"],
                         ["call-send_to_unist", "trial"])

    async def test_file_tab_uses_current_selection_even_with_model_offline(self):
        ask = self.model(agent.LlmError("offline"))
        state = await self.room.say("UNIST에 보내 줘")
        self.assertTrue(state["reviewed"])
        self.assertIsNone(state["offer"])
        path = self.room.path + "/offer"
        selection = {"revision": state["revision"], "plan_id": state["plan_id"], "kind": "lifted"}
        for bad, status in (({"revision": 0}, 409), ({"plan_id": "other"}, 409),
                            ({"kind": "invalid"}, 422), ({"yes": True}, 422), ({"message": "다른 지시"}, 422)):
            self.assertEqual((await self.room.client.post(path, json={**selection, **bad})).status_code, status)
        self.assertEqual((await self.room.client.post(path, json=selection)).status_code, 202)
        waiting = await self.room.settle()
        self.assertEqual(waiting["offer"]["filename"], "sample-test.nc")
        self.assertFalse(self.sent)
        await self.room.click(False)
        self.assertFalse(self.sent)
        self.assertEqual(ask.await_count, 1)


class SendTests(unittest.IsolatedAsyncioTestCase):
    def test_only_explicit_send_requests_select_a_file(self):
        for text in ("UNIST에 올리지 마", "가공용도 올리지 말아 줘", "UNIST에 올라갔어?", "UNIST 업로드?", "시험용과 가공용 차이가 뭐야?",
                     "공구를 8 mm로 바꿔서 올려 줘", "UNIST", "파일 등록 취소", "시험용과 가공용을 올려 줘"):
            self.assertIsNone(send_kind(text), text)
        self.assertEqual(send_kind("UNIST에 올려 줘"), "real")
        self.assertEqual(send_kind("시험용부터 보내 주세요."), "lifted")
        self.assertEqual(send_kind("가공용도 올려 줘"), "real")
        self.assertEqual(send_kind("가공 용 파일을 UNIST에 올려 줘"), "real")

    @contextlib.asynccontextmanager
    async def site(self, *, token="test-secret", work=None, **options):
        with tempfile.TemporaryDirectory() as folder:
            receiver = Receiver("test-secret", Path(folder), **({"work": work} if work else {}))
            async with desk(**{"cau": CAU, **options}, token=token, receiver=receiver) as (room, asked):
                await room.say("좌우로 슬롯 2개, 깊이 1 mm. 조건은 묻지 말고 만들어 줘")
                yield room, receiver

    async def test_confirmed_trial_arrives_once_and_logs_are_redacted(self):
        async with self.site() as (room, receiver):
            waiting = await room.say("시험용 G-code를 UNIST에 보내 주세요.")
            self.assertTrue(waiting["busy"])
            offer = waiting["offer"]
            self.assertTrue(offer["filename"].endswith("-test.nc"))
            self.assertIn("스핀들은 켜지 말고, 첨부한 시험용 G-code", offer["message"])
            self.assertNotIn("승인", offer["message"])
            self.assertFalse(list(receiver.folder.iterdir()))
            confirm = {"id": offer["id"], "yes": True}
            for bad in ({**confirm, "id": "old"}, {**confirm, "yes": 1}, {**confirm, "filename": "other.nc"}):
                self.assertEqual((await room.client.post(room.path + "/confirm", json=bad)).status_code, 409)
            final = await room.click(True)
            self.assertEqual((await room.client.post(room.path + "/confirm", json=confirm)).status_code, 409)
            self.assertEqual(called(final), ["unist_task"])
            self.assertIn("장비는 실행하지 않았습니다", final["lines"][-1]["text"])
            file, = receiver.folder.rglob("*.nc")
            self.assertEqual(file.read_bytes(), waiting["plan"]["lifted_gcode"].encode())
            self.assertIsNone((await room.say("시험용을 UNIST에 보내 줘"))["offer"])
            snap = (await room.client.get("/dashboard/api/snapshot")).json()
            body, = [e["data"]["body"] for e in snap["events"] if e["kind"] == "kafka_request" and e["target"] == "unist_task"]
            self.assertEqual((body["capability"], body["signature"]), ("gcode_machining", "[redacted]"))
            words, data = body["task"]["message"]["parts"]
            self.assertEqual((words["text"], data["data"]["file"]["content"]), (offer["message"], "[redacted]"))
            self.assertNotIn("test-secret", json.dumps(snap))
            self.assertNotIn(base64.b64encode(file.read_bytes()).decode(), json.dumps(snap))

    async def test_decline_expire_and_explicit_real_selection(self):
        async with self.site() as (room, receiver):
            await room.say("UNIST에 올려 줘")
            await room.click(False)
            self.assertFalse(list(receiver.folder.iterdir()))
            with patch.object(agent, "CLICK_WAIT", .08):
                await room.say("시험용을 보내 주세요.")
                await asyncio.sleep(.12)
                self.assertIsNone((await room.settle())["offer"])
            self.assertFalse(list(receiver.folder.iterdir()))
            state = await room.say("가공용을 UNIST에 보내 주세요.")
            self.assertFalse(state["offer"]["lifted"])
            self.assertEqual(state["offer"]["message"], "6 mm 엔드밀용 G-code입니다. 스핀들을 6,000 rpm으로 켜고, 첨부한 G-code로 가공한 뒤, 끝나면 스핀들을 꺼 주세요.")
            await room.click(True)
            file, = receiver.folder.rglob("*.nc")
            self.assertEqual(file.read_bytes(), state["plan"]["gcode"].encode())

    async def test_missing_token_blocks_before_sending_and_bad_token_is_rejected(self):
        with self.assertRaises(A2AClientError):
            _signature("", {})
        async with self.site(token="") as (room, receiver):
            state = await room.say("UNIST에 보내 줘")
            self.assertEqual((state["offer"], called(state), state["can_send"]), (None, [], False))
            self.assertIn("UNIST_TOKEN", state["lines"][-1]["text"])
            self.assertTrue(state["reviewed"])  # 전송이 꺼져 있어도 로컬 저장은 가능해야 합니다.
        async with self.site(token="wrong-token") as (room, receiver):
            await room.say("UNIST에 보내 줘")
            state = await room.click(True)
            self.assertEqual(state["lines"][-1]["state"], "failed")
            self.assertIn("서명", state["lines"][-1]["text"])
            self.assertFalse(list(receiver.folder.iterdir()))

    async def test_guide_signature_and_receiver_deduplication_survive_restart(self):
        sample = Path("unist/README.md").read_text(encoding="utf-8").split("```json\n")[1].split("```")[0]
        body = json.loads(sample)
        text, data = body["task"]["message"]["parts"]
        signature = _signature("example", {"request_id": body["request_id"], "message": text["text"], "file": data["data"]["file"]})
        self.assertEqual(body["signature"], signature)
        replies = []

        async def send(topic, raw):
            self.assertEqual(topic, body["reply_topic"])
            replies.append(json.loads(raw)["task"]["status"]["state"])

        with tempfile.TemporaryDirectory() as folder:
            receiver = Receiver("example", Path(folder))
            for field, name in ((body, "signature"), (text, "text"), (data["data"]["file"], "content"),
                                (data["data"]["file"], "filename"), (body, "request_id")):
                original = field[name]
                field[name] = "unknown"
                await receiver.receive(json.dumps(body).encode(), send)
                field[name] = original
            self.assertEqual(replies, ["TASK_STATE_REJECTED"] * 5)
            self.assertFalse(list(Path(folder).iterdir()))
            raw = json.dumps(body).encode()
            await receiver.receive(raw, send)
            await Receiver("example", Path(folder)).receive(raw, send)
            self.assertEqual(replies[-3:], ["TASK_STATE_WORKING", "TASK_STATE_COMPLETED", "TASK_STATE_REJECTED"])
            self.assertEqual(len(list(Path(folder).rglob("*.nc"))), 1)

    async def test_direct_call_is_not_a_confirmation(self):
        async with self.site() as (room, receiver):
            payload = {"global_task_id": "UNCONFIRMED", "capability": "gcode_machining", "agent_id": "unist_task",
                       "goal": "시험", "input": {"file": {"filename": "a.nc", "content": "RzIxCg=="}, "message": "시험"}}
            state = (await room.client.post("/workflow", json=payload)).raise_for_status().json()
            self.assertEqual(state["status"], "failed")
            self.assertIn("작업실", state["errors"][0]["error"])
            self.assertFalse(list(receiver.folder.iterdir()))

    async def test_changed_conditions_cannot_revive_an_old_review(self):
        replies = iter([{"answer": "조건 확정", "result": CAU}, {"answer": "조건 확인 실패", "result": {}}])
        async with self.site(cau_ask=lambda **kw: next(replies)) as (room, receiver):
            changed = await room.say("AL6061 소재 8 mm 엔드밀로 바꿔줘")
            self.assertFalse(changed["reviewed"])
            state = await room.say("UNIST에 보내 줘")
            self.assertEqual((state["offer"], state["reviewed"]), (None, False))
            self.assertFalse(list(receiver.folder.iterdir()))

    async def test_neither_model_nor_practice_can_authorize_a_send(self):
        actions = [use("ask_cau", question="조건"), use("make_gcode", slot_count=2, depth_mm=1),
                   use("judge", ok=True, seen="홈 2개"), {"content": "검토 완료"},
                   use("send_to_unist", real=True), {"content": "중지"}]
        async with self.site(answers=actions) as (room, receiver):
            state = await room.say("UNIST에 보내지 마")
            self.assertEqual((called(state), state["offer"]), ([], None))
            self.assertFalse(list(receiver.folder.iterdir()))
        async with self.site(cau=None) as (room, _):
            self.assertIn("연습용", (await room.say("UNIST에 보내 줘"))["lines"][-1]["text"])

    async def test_unist_question_pauses_both_file_kinds_until_new_review(self):
        async def ask(raw, send):
            request = json.loads(raw)
            reply = {key: request[key] for key in ("request_id", "global_task_id", "correlation_id")}
            message = {"role": "ROLE_AGENT", "messageId": "ask", "parts": [{"text": "현장 원점을 확인하셨나요?"}]}
            reply.update(source_agent="unist_task", task={"id": "question", "status": {
                "state": "TASK_STATE_INPUT_REQUIRED", "message": message}})
            await send(request["reply_topic"], json.dumps(reply).encode())

        async with self.site() as (room, receiver):
            with patch.object(receiver, "receive", ask):
                await room.say("시험용을 UNIST에 보내 줘")
                state = await room.click(True)
            line = state["lines"][-1]
            self.assertEqual((line["state"], line["text"]), ("input_required", "현장 원점을 확인하셨나요?"))
            self.assertTrue(line["needs_input"])
            self.assertFalse(state["reviewed"])
            self.assertIsNone((await room.say("가공용을 UNIST에 보내 줘"))["offer"])

    async def test_progress_and_cancel_do_not_claim_machine_stop(self):
        canceled = asyncio.Event()

        async def wait(message, path):
            try:
                await asyncio.sleep(60)
            finally:
                canceled.set()

        async with self.site(quiet=.25, work=wait) as (room, _):
            await room.say("시험용을 보내 줘")
            during = await room.click(True, wait=.65)
            self.assertTrue(during["busy"])
            self.assertIn("파일을 받았습니다", during["lines"][-1]["text"])
            await room.client.post(room.path + "/cancel", json={})
            final = await room.settle()
            await asyncio.wait_for(canceled.wait(), 2)
            self.assertIn("정지는 확인되지 않았습니다", final["lines"][-1]["text"])

    @unittest.skipUnless(os.getenv("KAFKA_TEST_BOOTSTRAP"), "테스트용 Kafka 브로커가 필요합니다.")
    async def test_signed_transfer_on_real_broker(self):
        async with self.site(broker=os.environ["KAFKA_TEST_BOOTSTRAP"]) as (room, receiver):
            state = await room.say("UNIST에 보내 줘")
            self.assertFalse(state["offer"]["lifted"])
            final = await room.click(True)
            self.assertEqual(final["lines"][-1]["state"], "done", final["lines"][-1])
            file, = receiver.folder.rglob("*.nc")
            self.assertEqual(file.read_bytes(), state["plan"]["gcode"].encode())
