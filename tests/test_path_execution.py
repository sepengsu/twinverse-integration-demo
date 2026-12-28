"""기관 간 전달되는 공정조건과 경로 입력값을 검증합니다."""

from __future__ import annotations

import unittest
from typing import Any

from agent_shared.config import UnistLimits
from agent_shared.process_contracts import OperationStep, ProcessPlanArtifact
from super_agent.supervisor.requests import TransformationInputError, machining_conditions
from super_agent.supervisor.workflow import WorkflowRequest


def visit(task_id: str, **changes: Any) -> dict[str, Any]:
    return {"global_task_id": task_id, "goal": "평면 시편의 표면 경로를 실행합니다.", "part_id": "specimen_01",
            "workflow_mode": "process_path_execution", **changes}


SMALL = {"region": {"x_min_mm": -10, "x_max_mm": 10, "y_min_mm": -5, "y_max_mm": 5}}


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
