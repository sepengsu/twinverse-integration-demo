"""합성 조건을 쓰는 중앙대 Plan B 데모와 Supervisor의 실행 경계를 확인합니다."""

import unittest
from unittest.mock import AsyncMock, patch

from agent_shared.config import CauLlmConfig, load_config
from cau.a2a_server import build_agent_card
from cau.backend import CauBackendError
from cau.contracts import ProcessPlanningRequest
from cau.demo_agent import CAPABILITIES, DemoAgent, DemoCauBackend, ask
from cau.llm_adapter import LlmCauBackend
from super_agent.supervisor.requests import process_request, validate_cau_report
from super_agent.supervisor.workflow import WorkflowRequest
from tests.test_path_execution import SMALL, visit, whole_site


def order(**options):
    return ProcessPlanningRequest(request_id="REQ-PP-T1", global_task_id="T1", constraints=options)


class DemoTests(unittest.IsolatedAsyncioTestCase):
    def test_natural_limits_persist_change_and_reset_per_thread(self):
        agent = DemoAgent()
        initial = agent.ask("X", "Ra 0.7 µm 이하에서 생산성을 최대로 해줘")
        self.assertEqual(initial.metadata["selected"], "B")
        self.assertEqual(initial.metadata["engine"], "rules")
        self.assertEqual([r["candidate"] for r in initial.table["rows"]], ["B", "A"])
        self.assertIn("Ra", initial.metadata["excluded"]["C"][0])
        agent.ask("X", "MRR이란 무엇인가요?")
        self.assertEqual(agent.ask("X", "그 조건 그대로 다시 추천해줘").metadata["selected"], "B")
        self.assertEqual(agent.ask("Y", "생산성 우선").metadata["selected"], "C")
        self.assertEqual(agent.ask("X", "절입 깊이 0.1 mm 이하").metadata["selected"], "A")
        updated = agent.ask("X", "절입 깊이를 0.2 mm 이하로 바꿔줘")
        self.assertEqual(updated.metadata["selected"], "B")
        self.assertEqual(updated.metadata["inherited_limits"], ["max_ra_um"])
        self.assertEqual(agent.ask("X", "조건 초기화 후 생산성 우선").metadata["selected"], "C")

    def test_units_and_bounds_are_not_objectives(self):
        cases = [
            ("품질 우선, MRR 100 mm³/min 이상", "B"),
            ("MRR >= 100, Ra ≤ 0.7 µm, 생산성 우선", "B"),
            ("생산성 우선, 절입깊이 0.1mm 이하, 날당 이송량 0.015 mm/날 이하", "A"),
            ("chip load <= 0.020 mm/tooth, productivity", "B"),
            ("이송속도 480 mm/min 이하, 스핀들 12,000 rpm 이하, 생산성 우선", "B"),
            ("MRR을 높이고 표면 거칠기 0.7 이하", "B"),
        ]
        for prompt, selected in cases:
            with self.subTest(prompt=prompt):
                self.assertEqual(DemoAgent().ask("x", prompt).metadata["selected"], selected)

    def test_invalid_or_infeasible_input_does_not_overwrite_previous_limits(self):
        agent = DemoAgent()
        agent.ask("X", "Ra 0.7 이하에서 생산성 우선")
        for invalid in ("Ra 0.1 이하", "Ra -0.7 이하", "Ra 0.7 mm 이하", "Ra 0.7 이상",
                        "Ra 0.7 미만", "MRR <= 120", "절입 깊이 0.1 cm 이하", "Ra 0.5 이하, MRR 100 이상",
                        "SUS304 가공 조건 추천", "재질: AL7075", "steel 가공조건 추천"):
            with self.subTest(invalid=invalid), self.assertRaises(CauBackendError):
                agent.ask("X", invalid)
        self.assertEqual(agent.ask("X", "다시 추천").metadata["selected"], "B")

    def test_reset_does_not_drop_device_limits(self):
        agent = DemoAgent()
        agent.ask("X", "AL6061 시편 추천", constraints={"equipment_limits": {"max_depth_mm": .1}})
        same = agent.ask("X", "조건 초기화 후 생산성 우선", constraints={"equipment_limits": {"max_feed_mm_min": 600}})
        self.assertEqual(same.metadata["selected"], "A")
        self.assertEqual(agent.ask("Y", "생산성 우선").metadata["selected"], "C")

    async def test_structured_limits_and_plant_limits_both_apply(self):
        backend = DemoCauBackend()
        site = load_config("config/unist_visit.yaml").unist
        request = WorkflowRequest.model_validate(visit("T1", goal="Ra 0.7 이하, 생산성 우선", constraints={
            "max_ra_um": .95, "equipment_limits": {"max_depth_mm": .1, "max_feed_mm_min": 900},
        }))
        payload = ProcessPlanningRequest.model_validate(process_request(request, site))
        self.assertEqual(payload.constraints["equipment_limits"]["max_feed_mm_min"], 600)
        plan = await backend.create_process_plan(payload)
        meta = plan.cau_report.metadata
        self.assertEqual(meta["selected"], "A")
        self.assertEqual(meta["applied_limits"]["max_ra_um"], .7)
        validate_cau_report(plan, request, site)
        plan.cau_report.table["rows"][0]["depth_mm"] = plan.operations[0].parameters["depth_mm"] = .2
        with self.assertRaisesRegex(ValueError, "절입 깊이"):
            validate_cau_report(plan, request, site)
        for spec in ({"max_depth_mm": .1}, {"max_chip_load_mm_tooth": .015},
                     {"equipment_limits": {"max_chip_load_mm_tooth": .015}}):
            result = await DemoCauBackend().create_process_plan(order(objective="productivity", **spec))
            self.assertEqual(result.cau_report.metadata["selected"], "A")
        for spec in ({"max_depth_mm": False}, {"max_chip_load_mm_tooth": -1}, {"max_unknown": 1}):
            with self.assertRaises(CauBackendError):
                await backend.create_process_plan(order(**spec))

    async def test_demo_backend_never_calls_an_llm(self):
        with patch.object(LlmCauBackend, "_ask", side_effect=AssertionError("LLM 호출 금지")), \
                patch("socket.socket.connect", side_effect=AssertionError("외부 연결 금지")):
            plan = await DemoCauBackend().create_process_plan(order(goal="생산성 우선", max_ra_um=.7))
        self.assertEqual(plan.cau_report.metadata["selected"], "B")

    def test_only_demo_enables_all_three_skills(self):
        with patch.dict("os.environ", CAU_BACKEND="demo"):
            config = load_config("config/unist_visit.yaml")
        card = build_agent_card(config.require_agent("cau_process"))
        self.assertEqual({s.id for s in card.skills}, set(CAPABILITIES))
        self.assertTrue(all("demo" in skill.tags for skill in card.skills))

    def test_plan_b_keeps_turns_separate_and_pairs_tool_results(self):
        demo = DemoAgent()
        self.assertEqual(demo.ask("X", "사용할 장비를 추천해 주세요.").metadata["capability"], "equipment_selection")
        self.assertIn("날당", demo.ask("X", "칩 부하가 뭐죠?").messages[-1]["content"])
        report = demo.ask("X", "품질 우선으로 추천")
        calls = [c for m in report.messages for c in m.get("tool_calls", [])]
        self.assertEqual([c["name"] for c in calls[-3:]], ["graph_agent", "retrieval_agent", "optimization_agent"])
        self.assertEqual([c["id"] for c in calls], [m["tool_call_id"] for m in report.messages if m["type"] == "tool"])
        self.assertEqual(len(calls), 5)
        self.assertEqual(demo.ask("X", "다시 추천").metadata["selected"], "A")
        self.assertEqual(demo.ask("Y", "다시 추천").metadata["selected"], "B")
        self.assertEqual(demo.ask("Y", "MRR을 높여 주세요").metadata["selected"], "C")
        demo.ask("Y", "표면 거칠기란 무엇인가요?")
        self.assertEqual(demo.ask("Y", "이전 기준으로 추천").metadata["selected"], "C")
        self.assertEqual(demo.ask("Y", "Ra를 낮춰 주세요").metadata["selected"], "A")
        for _ in range(5):
            result = demo.ask("X", "다시 추천")
        self.assertEqual(sum(m["type"] == "human" for m in result.messages), 4)
        self.assertEqual(set(ask("B", "생산성 우선")), {"messages", "metadata", "table"})

    async def test_scores_limits_and_units(self):
        backend = DemoCauBackend()
        for objective, candidate, chip, mrr in (("quality", "A", .015, 72), ("balanced", "B", .020, 144),
                                                ("productivity", "C", .030, 240)):
            plan = await backend.create_process_plan(order(objective=objective))
            params = plan.operations[0].parameters
            self.assertEqual((params["candidate"], params["chip_load_mm_tooth"], params["mrr_mm3_min"]), (candidate, chip, mrr))
            self.assertTrue(plan.cau_report.metadata["demo"])
        plan = await backend.create_process_plan(order(objective="productivity", equipment_limits={"max_feed_mm_min": 500},
                                                       max_ra_um=.7, min_mrr_mm3_min=100))
        self.assertEqual([r["candidate"] for r in plan.cau_report.table["rows"]], ["B"])
        for bad in ({"max_ra_um": .1}, {"min_mrr_mm3_min": 250}, {"objective": "invalid"},
                    {"equipment_limits": {"max_spindle_rpm": 1}}, {"max_ra_um": True}, {"max_ra_um": float("nan")}):
            with self.subTest(bad=bad), self.assertRaises(CauBackendError):
                await backend.create_process_plan(order(**bad))
        with self.assertRaisesRegex(CauBackendError, "AL6061"):
            await backend.create_process_plan(order().model_copy(update={"material": "steel"}))

    async def test_plan_b_adapter_preserves_demo_marker(self):
        client = LlmCauBackend(CauLlmConfig())
        request = order(objective="productivity", max_ra_um=.7, min_mrr_mm3_min=100)
        request.thread_id = "my-thread"
        with patch.object(client, "_ask", new=AsyncMock(side_effect=ask)) as call:
            plan = await client.create_process_plan(request)
        self.assertEqual(call.await_args.args[0], "my-thread")
        self.assertEqual(plan.cau_report.metadata["selected"], "B")
        self.assertTrue(plan.cau_report.metadata["demo"])

    async def test_wrong_thread_and_mismatched_selected_row_are_blocked(self):
        plan = await DemoCauBackend().create_process_plan(order())
        site = load_config("config/unist_visit.yaml").unist
        req = WorkflowRequest.model_validate(visit("T1"))
        validate_cau_report(plan, req, site)
        with self.assertRaisesRegex(ValueError, "thread_id"):
            validate_cau_report(plan, req.model_copy(update={"thread_id": "other"}), site)
        plan.operations[0].parameters["feed_rate_mm_min"] = 599
        with self.assertRaisesRegex(ValueError, "선택 후보"):
            validate_cau_report(plan, req, site)
        plan.operations[0].parameters["feed_rate_mm_min"] = 601
        plan.cau_report.table["rows"][0]["feed_rate_mm_min"] = 601
        with self.assertRaisesRegex(ValueError, "장비 한계"):
            validate_cau_report(plan, req, site)

    async def test_three_skills_over_http_and_twin_execution(self):
        async with whole_site(cau={"backend": {"type": "demo"}, "capabilities": CAPABILITIES}) as (client, _, _, _):
            for skill in ("equipment_selection", "process_information"):
                body = (await client.post("/workflow", json={
                    "global_task_id": f"D-{skill}", "capability": skill, "goal": "칩 부하란 무엇인가요?", "thread_id": "test",
                    "workflow_mode": "direct", "agent_id": "cau_process", "part_id": "part",
                })).raise_for_status().json()
                self.assertEqual(body["status"], "completed", body["errors"])
                self.assertEqual(body["artifacts"][skill]["cau_report"]["thread_id"], "test")
            result = (await client.post("/workflow", json=visit("D-run", input=SMALL, thread_id="test",
                                                                 constraints={"objective": "quality"}))).json()
        self.assertEqual(result["status"], "completed", result["errors"])
        artifacts = result["artifacts"]
        self.assertEqual(artifacts["surface_path"]["feed_rate_mm_min"], 360)
        self.assertNotIn("depth_mm", artifacts["surface_path"])
        self.assertEqual(artifacts["task_result"]["machine_motion"], "none")
        report = artifacts["process_plan"]["cau_report"]
        self.assertEqual(sum(m["type"] == "human" for m in report["messages"]), 3)

    async def test_no_match_or_machine_mode_stops_before_skku(self):
        async with whole_site(cau={"backend": {"type": "demo"}}) as (client, unist_app, _, _):
            for request, reason in ((visit("D-no", constraints={"max_ra_um": .1}), "후보가 없습니다"),
                                    (visit("D-machine", input={"execution_mode": "machine_dry_run"}), "트윈 시뮬레이션")):
                body = (await client.post("/workflow", json=request)).json()
                self.assertEqual([s["status"] for s in body["tasks"].values()], ["failed", "blocked", "blocked"])
                self.assertIn(reason, body["errors"][0]["error"])
                self.assertNotIn("surface_path", body["artifacts"])
                self.assertIsNone(unist_app.state.bridge.job)
