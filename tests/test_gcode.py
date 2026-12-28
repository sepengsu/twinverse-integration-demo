"""UNIST Agent에 넘기는 G-code 시험."""

from __future__ import annotations

import hashlib
import unittest
from pathlib import Path

from agent_shared.config import UnistLimits
from skku.backend import PathGenerationError
from skku.gcode import cross_hatch
from skku.surface_path import SurfacePathPlanner, SurfacePathRequest
from super_agent.supervisor.requests import MachiningConditions, surface_path_request
from super_agent.supervisor.workflow import WorkflowRequest


class GcodeTests(unittest.IsolatedAsyncioTestCase):
    def test_same_text_as_the_unist_example(self) -> None:
        text, points = cross_hatch((-30, 30), (-15, 15), 2.5, 600, 0, gantry=True)
        self.assertEqual(text.splitlines()[:8], [
            "%", "G21 G90 G94 G17", "M62", "(가로 줄 래스터)", "G01 X-30. Y-15. Z5. F600.", "G01 Z0.5 F300.", "G01 Z-0.015 F60.", "G01 X30. Y-15. F600."])
        # 받은 9003_gcodetemplate.nc 파일의 SHA-256입니다(마지막 줄바꿈 포함). 한 글자라도 달라지면 실패합니다.
        self.assertEqual(hashlib.sha256(f"{text}\n".encode()).hexdigest(), "383ab8aa82b0c49ec570e7552d4bb8bff02861a3015d17956dde6461826d4522")
        self.assertEqual(sum(line.startswith("G01") for line in text.splitlines()), len(points))

    def test_lift_raises_every_point_and_size_stays_inside(self) -> None:
        for x, y, gap in (((-30, 30), (-15, 15), 2.5), ((-4, 4), (0, 5), 2), ((-7.3, 9.1), (-1, 1), 40)):
            low, high = (cross_hatch(x, y, gap, 480, lift)[1] for lift in (0, 10))
            with self.subTest(x=x, y=y, gap=gap):
                self.assertEqual([p["position"][:2] for p in low], [p["position"][:2] for p in high])
                self.assertTrue(all(abs(b["position"][2] - a["position"][2] - 10) < 1e-6 for a, b in zip(low, high)))
                self.assertGreater(min(p["position"][2] for p in high), 9.9)
                self.assertTrue(all(x[0] <= px <= x[1] and y[0] <= py <= y[1] for px, py, _ in (p["position"] for p in low)))
                self.assertEqual((low[0]["position"][2], low[-1]["position"][2]), (5, 5))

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

    async def test_saved_path_file_is_not_silently_ignored(self) -> None:
        request = SurfacePathRequest.model_validate({"request_id": "R", "global_task_id": "T", "input": {
            "region": {"x_min_mm": 0, "x_max_mm": 4, "y_min_mm": 0, "y_max_mm": 5}, "feed_rate_mm_min": 600, "gcode": True}})
        with self.assertRaisesRegex(PathGenerationError, "SKKU_PATH_FILE"):
            await SurfacePathPlanner(Path("lab.csv")).plan(request)
        self.assertIn("Z9.985", (await SurfacePathPlanner().plan(request)).gcode)
