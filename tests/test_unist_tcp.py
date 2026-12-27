"""외부 UNIST 제어 에이전트의 실 TCP 소켓과 A2A 경계를 함께 검사합니다."""

import asyncio
import contextlib
import json
import struct
import tempfile
import unittest
from unittest.mock import patch

import httpx

from agent_shared.config import UnistSiteConfig, load_config
from tests.site_support import free_port, payload, serve, unist_agent, until
from tests.test_unist_agent import send
from unist.agent_adapter import create_unist_app
from unist.fake_tcp import FakeTcpUnity
from unist.tcp_protocol import HOST, MAX_FRAME, VERSION, ProtocolError, encode, local_command, receive, session_path


class Recorder(FakeTcpUnity):
    def __init__(self, port):
        super().__init__(port, speed=100)
        self.calls = []
        self.fault = ""

    def handle(self, message):
        self.calls.append(message)
        reply = super().handle(message)
        if message["op"] == self.fault:
            reply.update(ok=False, error="test failure")
        if self.fault == "wrong_id" and message["op"] == "move":
            reply["id"] += 1
        if self.fault == "truncated" and message["op"] == "move":
            reply["truncated"] = True
        if message["op"] == "stop":
            if self.fault == "stop_id":
                reply["id"] += 1
            if self.fault == "still_running":
                reply.update(pending=2, rpm=31.)
        return reply

    @property
    def ops(self):
        return [call["op"] for call in self.calls]


class TcpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = contextlib.AsyncExitStack()
        self.addAsyncCleanup(stack.aclose)
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict("os.environ", UNIST_SESSION_DIR=directory))
        self.agent = unist_agent(free_port())
        self.port = free_port()
        self.site = UnistSiteConfig(unity_transport="tcp", unity_tcp_port=self.port, allow_machine_run=True)
        self.app = create_unist_app(self.agent, self.site)
        self.bridge = self.app.state.bridge
        await stack.enter_async_context(serve(self.app, self.agent.a2a.port))
        self.twin = Recorder(self.port)
        self.worker = self.start(self.twin.connect())
        await until(lambda: self.bridge.connected)

    def start(self, work):
        task = asyncio.create_task(work)

        async def close():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(close)
        return task

    async def waiting(self):
        task = self.start(send(self.agent, payload()))
        await until(lambda: self.bridge.active_job and self.bridge.job.phase == "waiting_approval")
        state = await local_command(self.port, "status")
        job = state["job"]
        return task, {"ticket": job["ticket"], "request_id": job["request_id"]}

    async def test_defaults_and_separate_transport(self):
        cfg = load_config("config/unist_visit.yaml")
        self.assertEqual(cfg.unist.unity_transport, "tcp")
        async with httpx.AsyncClient(base_url=self.agent.a2a.base_url_string(), trust_env=False) as client:
            health = (await client.get("/health")).json()
            self.assertFalse(health["machine_run_allowed"])
            self.assertEqual(health["unity"]["transport"], "tcp")
            self.assertNotIn(self.bridge.token, json.dumps(health))
            self.assertEqual((await client.get("/bridge/job")).status_code, 404)
            self.assertEqual((await client.post("/bridge/report", json={})).status_code, 404)
        result = await send(self.agent, payload(execution_mode="machine_dry_run"))
        self.assertEqual(result.artifact_data("error")["error_code"], "simulation_only")
        result = await send(self.agent, payload(feed_rate_mm_min=601))
        self.assertEqual(result.artifact_data("error")["error_code"], "out_of_limits")
        self.assertNotIn("move", self.twin.ops)

    async def test_json_fragmentation_and_bad_frames(self):
        reader = asyncio.StreamReader()
        raw = encode({"op": "state", "한글": "연결"}) + encode({"op": "stop"})
        for b in raw:
            reader.feed_data(bytes([b]))
        self.assertEqual((await receive(reader))["한글"], "연결")
        self.assertEqual((await receive(reader))["op"], "stop")
        for data in (struct.pack("!I", MAX_FRAME + 1), struct.pack("!I", 0), struct.pack("!I", 2) + b"[]",
                     struct.pack("!I", 9) + b'{"x":NaN}'):
            reader.feed_data(data)
            with self.assertRaises(ProtocolError):
                await receive(reader)
        with self.assertRaises(ValueError):
            encode({"rpm": float("nan")})

    async def test_wrong_secret_or_scene(self):
        token = json.loads(session_path(self.port).read_text(encoding="utf-8"))["token"]
        for key, scene in (("invalid", self.site.scene_id), (token, "wrong")):
            reader, writer = await asyncio.open_connection(HOST, self.port)
            writer.write(encode({"v": VERSION, "role": "unity", "token": key, "scene": scene, "executor": "unity"}))
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.read(1), 1), b"")
            writer.close()
            await writer.wait_closed()
        self.assertEqual(len(self.bridge.instances), 1)

    async def test_gate_and_parameters(self):
        running, ticket = await self.waiting()
        self.assertEqual(self.bridge.job.tcp_command, {"op": "evaluate", "margin_deg": 10})
        self.assertIn("evaluate", self.twin.ops)
        self.assertFalse({"spindle", "move"} & set(self.twin.ops))
        self.assertFalse((await local_command(self.port, "approve", **{**ticket, "ticket": "stale"}))["ok"])
        busy = await send(self.agent, payload(request_id="busy"))
        self.assertEqual(busy.artifact_data("error")["error_code"], "busy")
        self.assertTrue((await local_command(self.port, "approve", **ticket))["ok"])
        self.assertFalse((await local_command(self.port, "approve", **ticket))["ok"])
        result = (await running).artifact_data("task_result")
        self.assertEqual((result["status"], result["machine_motion"], result["executor"]), ("completed", "none", "fake_unity"))
        self.assertEqual(result["trace"][-1][1:], [10., -5., 10.])
        self.assertEqual(result["spindle_commanded_rpm"], 6000)
        self.assertEqual(result["min_joint_margin_deg"], 10)
        self.assertEqual(result["final_error_mm"], 0)
        self.assertIs(result["stop_confirmed"], True)
        self.assertEqual((result["pending_after_stop"], result["rpm_after_stop"]), (0, 0.))
        self.assertTrue(result["operator_approved"])
        self.assertEqual(self.twin.rpm, 0)
        moves = [m for m in self.twin.calls if m["op"] == "move"]
        command = self.bridge.job.tcp_command
        self.assertEqual(command["op"], "move")
        self.assertEqual(command["target_mm"], result["trace"][-1][1:])
        self.assertEqual((command["segment"], command["segments"]), (len(moves), len(moves)))
        self.assertEqual(command["feed_mm_min"], moves[-1]["feed"])
        self.assertNotIn("tcp_command", result)
        self.assertEqual(len(moves), 5)
        self.assertEqual(moves[0]["target"], [769.4, 0., -486.447])
        self.assertEqual(moves[-1]["target"], [779.4, -5., -486.447])
        self.assertTrue(all(m["direction"] == [0, 0, -1] and m["feed"] == 600 and m["gantry"] == [0, 0, 0] for m in moves))
        self.assertTrue(all(self.twin.ops[i-1] == "dry_run" for i, op in enumerate(self.twin.ops) if op == "move"))
        self.assertEqual(self.twin.ops.count("stop"), 1)

    async def test_reject_and_no_late_approval(self):
        running, ticket = await self.waiting()
        self.assertTrue((await local_command(self.port, "reject", **ticket))["ok"])
        result = (await running).artifact_data("task_result")
        self.assertEqual(result["status"], "rejected_by_operator")
        self.assertTrue(all(result[k] is None for k in ("stop_confirmed", "pending_after_stop", "rpm_after_stop")))
        self.assertFalse((await local_command(self.port, "approve", **ticket))["ok"])
        self.assertNotIn("move", self.twin.ops)
        self.assertNotIn("spindle", self.twin.ops)

    async def test_stop_needs_zero_queue_and_rpm(self):
        self.twin.fault = "still_running"
        running, ticket = await self.waiting()
        await local_command(self.port, "approve", **ticket)
        result = (await running).artifact_data("task_result")
        self.assertEqual(result["status"], "failed")
        self.assertIs(result["stop_confirmed"], False)
        self.assertEqual((result["pending_after_stop"], result["rpm_after_stop"]), (2, 31.))
        self.assertEqual(self.twin.ops.count("stop"), 1)

    async def test_wrong_stop_id_has_no_measurements(self):
        self.twin.fault = "stop_id"
        running, ticket = await self.waiting()
        await local_command(self.port, "approve", **ticket)
        result = (await running).artifact_data("task_result")
        self.assertEqual(result["status"], "failed")
        self.assertIs(result["stop_confirmed"], False)
        self.assertIsNone(result["pending_after_stop"])
        self.assertIsNone(result["rpm_after_stop"])
        self.assertEqual(self.twin.ops.count("stop"), 1)

    async def test_repeat_path_keeps_origin_until_reset(self):
        first_request, first = await self.waiting()
        await local_command(self.port, "approve", **first)
        first_result = (await first_request).artifact_data("task_result")
        self.assertEqual(first_result["status"], "completed")
        second_request, second = await self.waiting()
        self.assertFalse((await local_command(self.port, "reset_origin"))["ok"])
        self.assertFalse((await local_command(self.port, "approve", **first))["ok"])
        await local_command(self.port, "approve", **second)
        second_result = (await second_request).artifact_data("task_result")
        self.assertEqual(second_result["status"], "completed")
        self.assertEqual(first_result["origin_tcp_mm"], second_result["origin_tcp_mm"])
        self.assertEqual(first_result["trace"][-1][1:], second_result["trace"][0][1:])
        self.assertTrue((await local_command(self.port, "reset_origin"))["ok"])
        self.assertIsNone((await local_command(self.port, "status"))["origin"])

    async def test_timeout_before_approval_never_starts_spindle(self):
        self.site.approval_timeout_seconds = .15
        result = (await send(self.agent, payload())).artifact_data("task_result")
        self.assertEqual(result["status"], "failed")
        self.assertIn("승인 시간", result["message"])
        self.assertNotIn("spindle", self.twin.ops)
        self.assertNotIn("move", self.twin.ops)

    async def test_change_after_check(self):
        running, ticket = await self.waiting()
        self.twin.motors[0] = 1
        await local_command(self.port, "approve", **ticket)
        self.assertEqual((await running).state, "failed")
        self.assertNotIn("move", self.twin.ops)
        self.assertNotIn("spindle", self.twin.ops)

    async def test_failed_evaluation(self):
        self.twin.fault = "evaluate"
        self.assertEqual((await send(self.agent, payload())).state, "failed")
        self.assertNotIn("spindle", self.twin.ops)

    async def test_failed_dry_run_stops_spindle(self):
        self.twin.fault = "dry_run"
        running, ticket = await self.waiting()
        await local_command(self.port, "approve", **ticket)
        self.assertEqual((await running).state, "failed")
        self.assertNotIn("move", self.twin.ops)
        self.assertIn("stop", self.twin.ops)
        self.assertEqual(self.twin.rpm, 0)

    async def test_truncated_motion(self):
        self.twin.fault = "truncated"
        running, ticket = await self.waiting()
        await local_command(self.port, "approve", **ticket)
        self.assertEqual((await running).state, "failed")
        self.assertEqual(self.twin.ops.count("move"), 1)
        self.assertEqual(self.twin.ops.count("stop"), 1)

    async def test_shutdown_after_cancel(self):
        self.twin.speed = .2
        running, ticket = await self.waiting()
        await local_command(self.port, "approve", **ticket)
        await until(lambda: "move" in self.twin.ops)
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        await until(lambda: self.bridge.job.ended)
        self.assertEqual(self.bridge.job.phase, "stopped")
        self.assertEqual(self.twin.ops.count("stop"), 1)
        self.assertEqual(self.twin.rpm, 0)

    async def test_lost_reply_not_replayed_after_reconnect(self):
        self.twin.fault = "wrong_id"
        running, ticket = await self.waiting()
        await local_command(self.port, "approve", **ticket)
        self.assertEqual((await running).state, "failed")
        self.assertEqual(self.twin.ops.count("move"), 1)
        await until(lambda: not self.bridge.connected)
        fresh = Recorder(self.port)
        self.start(fresh.connect())
        await until(lambda: self.bridge.connected)
        await asyncio.sleep(.35)
        self.assertEqual(set(fresh.ops), {"state"})
        self.assertFalse((await local_command(self.port, "approve", **ticket))["ok"])

    async def test_multiple_unity_and_operator_stop(self):
        second = self.start(Recorder(self.port).connect())
        await until(lambda: len(self.bridge.instances) == 2)
        result = await send(self.agent, payload())
        self.assertEqual(result.artifact_data("error")["error_code"], "two_unity")
        second.cancel()
        await until(lambda: len(self.bridge.instances) == 1)
        running, ticket = await self.waiting()
        self.assertTrue((await local_command(self.port, "stop", **ticket))["ok"])
        self.assertEqual((await running).artifact_data("task_result")["status"], "stopped")
        self.assertNotIn("move", self.twin.ops)
