"""UNIST Agent에 넘기는 G-code 시험."""

from __future__ import annotations

import unittest

from agent_shared.config import UnistLimits
from skku.backend import PathGenerationError
from skku.surface_path import SurfacePathPlanner, SurfacePathRequest
from super_agent.supervisor.requests import MachiningConditions, surface_path_request
from super_agent.supervisor.workflow import WorkflowRequest


class GcodeTests(unittest.IsolatedAsyncioTestCase):
    async def test_workflow_uses_separate_coordinate_frames(self) -> None:
        conditions = MachiningConditions(global_task_id="T", plan_id="P", source="test", recommended={},
                                          spindle_speed_rpm=6000, feed_rate_mm_min=480)
        limits = UnistLimits()

        def path_request(**options) -> SurfacePathRequest:
            workflow = WorkflowRequest(
                global_task_id="T", goal="plan", part_id="specimen_01", workflow_mode="process_path_execution", input=options,
            )
            return SurfacePathRequest.model_validate(surface_path_request(workflow, conditions, limits))

        simulation = path_request()
        self.assertEqual(simulation.input.region.x_min_mm, limits.x_min_mm)
        self.assertFalse(simulation.input.gcode)
        plan = path_request(execution_mode="gcode")
        self.assertEqual(plan.input.region.x_min_mm, 0)
        self.assertIn("Z9.985", (await SurfacePathPlanner().plan(plan)).gcode)
        outside = path_request(execution_mode="gcode", region=simulation.input.region.model_dump())
        with self.assertRaises(PathGenerationError):
            await SurfacePathPlanner().plan(outside)
