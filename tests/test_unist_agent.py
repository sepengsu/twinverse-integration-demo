import asyncio
import unittest
from unittest.mock import patch

import httpx

from super_agent.supervisor.a2a_client import A2AAgentClient, A2AClientError
from tests.site_support import endpoint, never, payload, reject, unist_site, until


async def send(agent, data, observer=None, **changes):
    return await A2AAgentClient(endpoint(agent, **changes)).send_structured_message(data, observer=observer)


class UnistAgentTests(unittest.IsolatedAsyncioTestCase):
    async def test_approved_path_returns_result(self) -> None:
        seen = []
        async with unist_site() as (agent, _):
            result = await send(agent, payload(), observer=lambda kind, data: seen.append((kind, data.get("phase"))))
        artifact = result.artifact_data("task_result")
        self.assertEqual(result.state, "completed")
        self.assertEqual((artifact["status"], artifact["executor"], artifact["machine_motion"]), ("completed", "fake_unity", "none"))
        self.assertTrue(artifact["operator_approved"] and artifact["simulation_completed"])
        self.assertEqual(artifact["trace"][-1][1:], [10, -5, 10])
        order = [artifact["timestamps"][name] for name in ("queued", "checking", "waiting_approval", "approved", "running", "completed")]
        self.assertEqual(order, sorted(order))
        self.assertIn(("task_progress", "running"), seen)
        self.assertLess(sum(kind == "http_response" for kind, _ in seen), 6)

    async def test_progress_carries_new_trace_points_only(self) -> None:
        parts = []
        with patch("unist.agent_adapter.PROGRESS_SECONDS", 0.1):
            async with unist_site(speed=2) as (agent, _):
                result = await send(agent, payload(), observer=lambda kind, data: parts.append(data) if kind == "task_progress" and data.get("trace") else None)
        final, received = result.artifact_data("task_result")["trace"], 0
        self.assertGreater(len(parts), 2)
        for part in parts:
            # PC가 바쁘면 중간 상태를 건너뛸 수 있지만, 온 점은 겹치지 않고 제자리에 있어야 합니다.
            start = int(part["trace_offset"])
            self.assertGreaterEqual(start, received)
            received = start + len(part["trace"])
            self.assertEqual(part["trace"], final[start:received])
        corners = [target["position"] for target in payload()["targets"]]
        self.assertEqual([point for point in corners if point not in [row[1:] for row in final]], [])

    async def test_operator_rejection(self) -> None:
        async with unist_site(decide=reject) as (agent, _):
            result = await send(agent, payload())
        artifact = result.artifact_data("task_result")
        self.assertEqual((result.state, artifact["status"]), ("rejected", "rejected_by_operator"))
        self.assertFalse(artifact["operator_approved"] or artifact["simulation_completed"])

    async def test_refusals_never_reach_unity(self) -> None:
        outside = payload(targets=[{"target_id": "A", "position": [0, 0, 5]}, {"target_id": "B", "position": [0, 0, -1]}])
        cases = [
            (payload(feed_rate_mm_min=900), "rejected", "out_of_limits"),
            (outside, "rejected", "out_of_limits"),
            (payload(execution_mode="machine_dry_run"), "rejected", "out_of_limits"),
            (payload(tool_direction=[0, 0.1, -0.99]), "rejected", "out_of_limits"),
            (payload(robot_id="other"), "rejected", "out_of_limits"),
            (payload(capability="robot_path_planning"), "rejected", "unsupported_capability"),
            (payload(unit="m"), "input_required", "invalid_request_schema"),
            (payload(targets=[]), "input_required", "invalid_request_schema"),
        ]
        async with unist_site() as (agent, app):
            for data, state, code in cases:
                with self.subTest(code=code, state=state):
                    result = await send(agent, data)
                    self.assertEqual((result.state, result.artifact_data("error")["error_code"]), (state, code))
            self.assertIsNone(app.state.bridge.job)

    async def test_unity_missing_and_busy(self) -> None:
        async with unist_site(unity=False) as (agent, app):
            result = await send(agent, payload())
            self.assertEqual((result.state, result.artifact_data("error")["error_code"]), ("failed", "unity_not_connected"))
            self.assertIsNone(app.state.bridge.job)
        async with unist_site(decide=never) as (agent, app):
            waiting = asyncio.create_task(send(agent, payload()))
            await until(lambda: app.state.bridge.job and app.state.bridge.job.phase == "waiting_approval")
            busy = await send(agent, payload(request_id="REQ-2"))
            self.assertEqual(busy.artifact_data("error")["error_code"], "busy")
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)

    async def test_cancel_stops_unity_and_keeps_result(self) -> None:
        async with unist_site(speed=0.5) as (agent, app):
            running = asyncio.create_task(send(agent, payload()))
            await until(lambda: app.state.bridge.job and app.state.bridge.job.phase == "running")
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            job = app.state.bridge.job
            await until(lambda: job.ended)
        self.assertEqual((job.phase, job.approved), ("stopped", True))
        self.assertNotIn("확인을 받지 못했습니다", job.message)

    async def test_client_timeout_cancels_before_approval(self) -> None:
        async with unist_site(decide=never) as (agent, app):
            with self.assertRaises(A2AClientError):
                await send(agent, payload(), timeout_seconds=0.6)
            await until(lambda: app.state.bridge.job.ended)
            self.assertEqual(app.state.bridge.job.phase, "stopped")
            self.assertFalse(app.state.bridge.job.moved)

    async def test_unity_disappears_while_running(self) -> None:
        async with unist_site(unity=False, site={"unity_lost_seconds": 1}) as (agent, app):
            async with httpx.AsyncClient(base_url=agent.a2a.base_url_string()) as unity:
                await unity.get("/bridge/job")
                task = asyncio.create_task(send(agent, payload()))
                await until(lambda: app.state.bridge.job is not None)
                job = (await unity.get("/bridge/job")).json()["job"]
                early = await unity.post("/bridge/report", json={"report_key": job["report_key"], "phase": "running"})
                self.assertEqual(early.status_code, 409)
                for phase in ("checking", "waiting_approval", "approved", "running"):
                    await unity.post("/bridge/report", json={"report_key": job["report_key"], "phase": phase, "machine_connected": True})
                wrong = await unity.post("/bridge/report", json={"report_key": "x", "phase": "completed"})
                self.assertEqual(wrong.json()["ok"], False)
                result = await task
        artifact = result.artifact_data("task_result")
        self.assertEqual((result.state, artifact["machine_motion"]), ("failed", "unknown"))
        self.assertIn("현장에서 확인", artifact["message"])

    async def test_unity_restart_does_not_get_same_job(self) -> None:
        async with unist_site(unity=False) as (agent, app):
            async with httpx.AsyncClient(base_url=agent.a2a.base_url_string()) as unity:
                await unity.get("/bridge/job")
                task = asyncio.create_task(send(agent, payload()))
                await until(lambda: app.state.bridge.job is not None)
                job = (await unity.get("/bridge/job")).json()["job"]
                await unity.post("/bridge/report", json={"report_key": job["report_key"], "phase": "checking"})
                while not task.done():
                    self.assertFalse((await unity.get("/bridge/job")).json()["has_job"])
                    await asyncio.sleep(0.1)
                stop = (await unity.get("/bridge/job", params={"request_id": "REQ-EXEC-TASK-001"})).json()
        self.assertEqual((await task).state, "failed")
        self.assertTrue(stop["stop"])

    async def test_two_unity_editors_are_refused(self) -> None:
        async with unist_site(decide=never) as (agent, app):
            async with httpx.AsyncClient(base_url=agent.a2a.base_url_string()) as second:
                await second.get("/bridge/job", params={"instance": "second"})
                refused = await send(agent, payload(request_id="REQ-A"))
                app.state.bridge._seen.pop("second")
                task = asyncio.create_task(send(agent, payload(request_id="REQ-B")))
                await until(lambda: app.state.bridge.job and app.state.bridge.job.phase == "waiting_approval")
                # 나중에 켜진 Unity는 진행 중인 작업을 받지도, 망치지도 않습니다.
                for _ in range(8):
                    self.assertFalse((await second.get("/bridge/job", params={"instance": "second"})).json()["has_job"])
                    await asyncio.sleep(0.3)
                self.assertEqual(app.state.bridge.job.phase, "waiting_approval")
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(refused.artifact_data("error")["error_code"], "two_unity")


if __name__ == "__main__":
    unittest.main()
