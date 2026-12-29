"""성균관대 가공 경로 계산 시험."""

from __future__ import annotations

import unittest
from typing import Any

from agent_shared.config import AgentConfig
from skku.app import create_skku_app
from super_agent.supervisor.a2a_client import A2AAgentClient
from tests.site_support import endpoint, free_port, serve


def request(**changes: Any) -> dict[str, Any]:
    return {
        "request_id": "R", "global_task_id": "T", "capability": "surface_path_planning",
        "input": {"region": {"x_min_mm": -30, "x_max_mm": 30, "y_min_mm": -15, "y_max_mm": 15}, "feed_rate_mm_min": 600, "spindle_speed_rpm": 6000, **changes},
    }


class SurfacePathTests(unittest.IsolatedAsyncioTestCase):
    async def test_agent_without_mcp_plans_paths_only(self) -> None:
        port = free_port()
        agent = AgentConfig.model_validate({
            "name": "skku", "capabilities": ["surface_path_planning"], "a2a": {"port": port, "base_url": f"http://127.0.0.1:{port}"}})
        async with serve(create_skku_app(agent), port):
            client = A2AAgentClient(endpoint(agent, "skku_robot"))
            good = await client.send_structured_message(request())
            empty = await client.send_structured_message(request(region={"x_min_mm": 1, "x_max_mm": 1, "y_min_mm": 0, "y_max_mm": 1}))
            robot = await client.send_structured_message({"request_id": "R", "global_task_id": "T", "capability": "robot_path_planning", "input": {"source": "a", "destination": "b"}})
        self.assertEqual((good.state, good.artifact_data("surface_path")["pass_count"]), ("completed", 7))
        self.assertEqual(empty.state, "input_required")
        self.assertEqual((robot.state, robot.artifact_data("error")["error_code"]), ("failed", "mcp_unavailable"))
        with self.assertRaisesRegex(ValueError, "MCP"):
            create_skku_app(agent.model_copy(update={"capabilities": ["robot_path_planning"]}))
