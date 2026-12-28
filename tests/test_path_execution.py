"""중앙대 → 성균관대 → UNIST 세 단계를 한 작업 ID로 실행하는 시험."""

from __future__ import annotations

import contextlib
import json
import tempfile
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx

from agent_shared.config import AppConfig, UnistLimits, load_config
from cau.a2a_server import create_cau_app
from cau.contracts import OperationStep, ProcessPlanArtifact
from skku.app import create_skku_app
from super_agent.supervisor.app import create_supervisor_app
from super_agent.supervisor.requests import TransformationInputError, machining_conditions
from super_agent.supervisor.workflow import WorkflowRequest
from tests.site_support import approve, free_port, never, reject, serve, unist_site, until


def visit_config(folder: Path, *, topics: str = "", cau: dict[str, Any] | None = None, kafka: dict[str, Any] | None = None, llm: dict[str, Any] | None = None) -> AppConfig:
    """실제 방문 설정 파일을 읽고 포트와 저장 폴더만 바꿉니다. topics를 주면 세 기관 모두 Kafka로 부릅니다."""
    data = load_config("config/unist_visit.yaml", folder / "none.env").model_dump()
    for name, agent in data["agents"].items():
        port = free_port()
        agent["a2a"].update(port=port, base_url=f"http://127.0.0.1:{port}")
        agent.update(transport="kafka" if topics else "http", kafka_request_topic=f"{topics}.{name}.request" if topics else "")
    if topics:
        data["kafka"]["reply_topic"] = f"{topics}.supervisor.reply"
    data["kafka"].update(kafka or {})
    # 이 PC에 진짜 API 키가 있어도 시험에서는 쓰지 않습니다.
    data["llm"].update({"keys": {}, **(llm or {})})
    # 따로 정하지 않으면 중앙대 자리는 연습용 숫자로 답합니다.
    data["agents"]["cau_process"].update(cau or {"backend": {"type": "dummy"}})
    data["agents"]["unist_task"]["a2a"].update(poll_interval_seconds=0.05)
    data["supervisor"].update(port=free_port(), record_dir=str(folder / "runs"))
    return AppConfig.model_validate(data)


@contextlib.asynccontextmanager
async def whole_site(*, decide: Any = approve, unity: bool = True, **changes: Any) -> AsyncIterator[tuple[httpx.AsyncClient, Any, Any, Path]]:
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        config = visit_config(folder, **changes)
        cau, skku, unist = (config.require_agent(key) for key in ("cau_process", "skku_robot", "unist_task"))
        supervisor = create_supervisor_app(config)
        async with (
            serve(create_cau_app(cau, config.kafka), cau.a2a.port),
            serve(create_skku_app(skku, kafka=config.kafka), skku.a2a.port),
            unist_site(
                decide=decide, unity=unity, port=unist.a2a.port, kafka=config.kafka, transport=unist.transport,
                kafka_request_topic=unist.kafka_request_topic, site=config.unist.model_dump(),
            ) as (_, unist_app),
            serve(supervisor, config.supervisor.port),
            httpx.AsyncClient(base_url=f"http://127.0.0.1:{config.supervisor.port}", timeout=60) as client,
        ):
            yield client, unist_app, supervisor, folder


def visit(task_id: str, **changes: Any) -> dict[str, Any]:
    return {"global_task_id": task_id, "goal": "평면 시편의 표면 경로를 실행합니다.", "part_id": "specimen_01",
            "workflow_mode": "process_path_execution", **changes}


SMALL = {"region": {"x_min_mm": -10, "x_max_mm": 10, "y_min_mm": -5, "y_max_mm": 5}}


class PathExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_three_steps_share_one_task_id(self) -> None:
        async with whole_site() as (client, _, _, folder):
            body = (await client.post("/workflow", json=visit("TASK-A"))).json()
            events = (await client.get("/dashboard/api/snapshot")).json()["events"]
            recorded = json.loads((folder / "runs" / "TASK-A.json").read_text(encoding="utf-8"))
            agents = (await client.get("/dashboard/api/agents")).json()
        self.assertEqual(body["status"], "completed", body["errors"])
        self.assertEqual({key: node["assigned_agent_id"] for key, node in body["tasks"].items()},
                         {"T1": "cau_process", "T2": "skku_robot", "T3": "unist_task"})
        artifacts = body["artifacts"]
        for name in ("process_plan", "surface_path", "task_result"):
            self.assertEqual(artifacts[name]["global_task_id"], "TASK-A")
        # 연습용 숫자의 800 mm/min은 UNIST 상한 600으로 낮추고 그 내역을 남깁니다.
        conditions = artifacts["machining_conditions"]
        self.assertEqual((conditions["recommended"]["feed_rate_mm_min"], conditions["feed_rate_mm_min"]), (800, 600))
        self.assertEqual(len(conditions["adjustments"]), 1)
        self.assertEqual(conditions["source"], "연습용 숫자 (중앙대 답 아님)")
        self.assertEqual((artifacts["surface_path"]["pass_count"], artifacts["surface_path"]["path_length_mm"]), (7, 503.541))
        self.assertEqual(artifacts["task_result"]["path_id"], artifacts["surface_path"]["path_id"])
        self.assertEqual(artifacts["task_result"]["executor"], "fake_unity")
        phases = [event["data"].get("phase") for event in events if event["kind"] == "task_progress"]
        self.assertIn("running", phases)
        self.assertLess(artifacts["task_result"]["timestamps"]["waiting_approval"], artifacts["task_result"]["timestamps"]["approved"])
        self.assertEqual(recorded["workflow"]["status"], "completed")
        self.assertEqual([row["id"] for row in agents["agents"]], ["supervisor", "cau_process", "skku_robot", "unist_task"])
        self.assertTrue(agents["agents"][3]["health"]["unity"]["connected"])
        self.assertEqual(agents["site"]["limits"]["max_feed_mm_min"], 600)

    async def test_without_a_cau_answer_the_work_stops_there(self) -> None:
        nobody = {"backend": {"type": "llm"}, "llm": {"target": f"http://127.0.0.1:{free_port()}"}}
        async with whole_site(cau=nobody) as (client, unist_app, _, _):
            body = (await client.post("/workflow", json=visit("TASK-N", input=SMALL))).json()
            self.assertIsNone(unist_app.state.bridge.job)
        self.assertEqual([node["status"] for node in body["tasks"].values()], ["failed", "blocked", "blocked"])
        self.assertIn("중앙대 Agent가 켜져 있지 않습니다", body["errors"][0]["error"])
        self.assertFalse({"machining_conditions", "surface_path", "task_result"} & set(body["artifacts"]))

    async def test_operator_rejection_and_missing_unity_are_explained(self) -> None:
        async with whole_site(decide=reject) as (client, _, _, _):
            refused = (await client.post("/workflow", json=visit("TASK-R", input=SMALL))).json()
        async with whole_site(unity=False) as (client, _, _, _):
            alone = (await client.post("/workflow", json=visit("TASK-U", input=SMALL))).json()
        self.assertEqual((refused["status"], refused["tasks"]["T3"]["status"]), ("failed", "failed"))
        self.assertEqual(refused["artifacts"]["task_result"]["status"], "rejected_by_operator")
        self.assertEqual(refused["artifacts"]["error"]["error_code"], "rejected_by_operator")
        self.assertIn("거절", refused["errors"][0]["error"])
        self.assertEqual(alone["artifacts"]["error"]["error_code"], "unity_not_connected")
        self.assertNotIn("task_result", alone["artifacts"])

    async def test_cancel_from_dashboard_stops_unity_first(self) -> None:
        async with whole_site(decide=never) as (client, unist_app, supervisor, folder):
            accepted = await client.post("/dashboard/api/workflows", json=visit("TASK-C", input=SMALL))
            self.assertEqual(accepted.status_code, 202)
            await until(lambda: unist_app.state.bridge.job and unist_app.state.bridge.job.phase == "waiting_approval")
            foreign = await client.post("/dashboard/api/workflows/TASK-C/cancel", headers={"Origin": "https://unrelated.example"})
            first, second = [await client.post("/dashboard/api/workflows/TASK-C/cancel") for _ in range(2)]
            await until(lambda: not supervisor.state.dashboard.running)
            body = (await client.get("/workflow/TASK-C")).json()
            missing = await client.post("/dashboard/api/workflows/TASK-C/cancel")
            row = (await client.get("/dashboard/api/snapshot")).json()["workflows"][0]
            self.assertTrue((folder / "runs" / "TASK-C.json").is_file())
        self.assertEqual((foreign.status_code, first.status_code, second.status_code, missing.status_code), (403, 202, 202, 404))
        self.assertEqual((body["status"], row["status"]), ("canceled", "canceled"))
        self.assertEqual(body["artifacts"]["task_result"]["status"], "stopped")
        self.assertFalse(body["artifacts"]["task_result"]["operator_approved"])
        self.assertEqual(len(body["errors"]), 1)

    async def test_long_approval_does_not_block_other_work(self) -> None:
        async with whole_site(decide=never) as (client, unist_app, supervisor, _):
            await client.post("/dashboard/api/workflows", json=visit("TASK-1", input=SMALL))
            await until(lambda: unist_app.state.bridge.job and unist_app.state.bridge.job.phase == "waiting_approval")
            second = (await client.post("/workflow", json=visit("TASK-2", input=SMALL))).json()
            await client.post("/dashboard/api/workflows/TASK-1/cancel")
            await until(lambda: not supervisor.state.dashboard.running)
        self.assertEqual(second["artifacts"]["error"]["error_code"], "busy")

    async def test_region_outside_limits_is_refused_by_unist(self) -> None:
        wide = {"region": {"x_min_mm": -40, "x_max_mm": 40, "y_min_mm": -5, "y_max_mm": 5}}
        async with whole_site() as (client, _, _, _):
            body = (await client.post("/workflow", json=visit("TASK-W", input=wide))).json()
            bad = await client.post("/workflow", json=visit("TASK-B", input={"region": {"x_min_mm": 5}, "speed": 3}))
        self.assertEqual(body["artifacts"]["error"]["error_code"], "out_of_limits")
        self.assertEqual(bad.status_code, 422)


class MachiningConditionTests(unittest.TestCase):
    def plan(self, parameters: dict[str, Any], deterministic: bool = False) -> ProcessPlanArtifact:
        return ProcessPlanArtifact(
            request_id="R", global_task_id="T", plan_id="P", part_id="part", machine_id="m", deterministic=deterministic,
            operations=[OperationStep(operation_id="O", name="machining", sequence=1, part_id="part", resource_id="m",
                                      estimated_duration_seconds=0, parameters=parameters)],
        )

    def test_values_inside_limits_are_kept(self) -> None:
        kept = machining_conditions(self.plan({"spindle_speed_rpm": 6000, "feed_rate_mm_min": 480, "source": "중앙대 LLM"}), UnistLimits())
        self.assertEqual((kept.spindle_speed_rpm, kept.feed_rate_mm_min, kept.adjustments, kept.source), (6000, 480, [], "중앙대 LLM"))

    def test_missing_or_broken_values_stop_the_workflow(self) -> None:
        for parameters in ({}, {"spindle_speed_rpm": 6000}, {"spindle_speed_rpm": 6000, "feed_rate_mm_min": -1},
                           {"spindle_speed_rpm": "6000", "feed_rate_mm_min": True}):
            with self.assertRaises(TransformationInputError):
                machining_conditions(self.plan(parameters), UnistLimits())

    def test_mode_needs_part_and_known_input(self) -> None:
        for changes in ({"part_id": ""}, {"agent_id": "unist_task"}, {"input": {"step_over_mm": 0}}, {"metadata": {"unity_preview": True}}):
            with self.assertRaises(ValueError):
                WorkflowRequest.model_validate(visit("T", **changes))
