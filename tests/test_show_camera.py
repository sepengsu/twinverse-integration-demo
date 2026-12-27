"""The local presentation must not replace an unavailable Unity with a fake."""
import asyncio
import json
import os
import struct
import time
import unittest
from unittest.mock import AsyncMock, patch

from super_agent.supervisor.show_camera import ShowCamera
from tests.site_support import until
from tests.test_path_execution import SMALL, visit, whole_site


class CameraTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.camera = ShowCamera()
        self.camera.key = "session"
        self.pose = [.25, .5, 123., -2., -45., 12000., 8.]
        self.image = b"\xff\xd8" + bytes(25) + b"\xff\xd9"

    def packet(self, **changes):
        reader = asyncio.StreamReader()
        header = {"key": "session", "pose": self.pose, "size": len(self.image)}
        header.update(changes)
        data = json.dumps(header).encode()
        reader.feed_data(struct.pack("!I", len(data)) + data + self.image)
        reader.feed_eof()
        return reader

    async def test_pose_and_image_share_one_frame_and_no_secret_is_sent(self):
        frame = await self.camera.read_frame(self.packet())
        self.assertEqual(frame, struct.pack("!7f", *self.pose) + self.image)
        self.camera.frame = frame
        self.camera.seen = time.monotonic() - 3
        self.assertFalse(self.camera.live)

    async def test_malformed_or_wrong_session_input_is_refused(self):
        for change in [{"pose": self.pose[:-1]}, {"pose": [float("inf")]*7},
                       {"size": 2000000}, {"size": 18}, {"key": "unknown"}]:
            with self.assertRaises(ValueError):
                await self.camera.read_frame(self.packet(**change))

    async def test_no_listener_on_ordinary_startup(self):
        with patch.dict(os.environ, {"TWINVERSE_CAMERA_KEY": ""}):
            camera = ShowCamera()
            await camera.start()
            self.assertIsNone(camera.server)
            await camera.close()

    async def test_other_origins_cannot_watch(self):
        socket = AsyncMock()
        socket.client.host = "127.0.0.1"
        socket.headers = {"origin": "http://localhost:9999", "host": "127.0.0.1:9010"}
        await self.camera.stream(socket)
        socket.close.assert_awaited_once()
        socket.accept.assert_not_awaited()

    async def test_hold_can_be_cancelled_before_path_and_approval(self):
        async with whole_site() as (client, unist, supervisor, _):
            dashboard = supervisor.state.dashboard
            self.assertEqual((await client.get("/dashboard/show")).status_code, 404)
            request = visit("TASK-HOLD", input={**SMALL, "execution_mode": "unity_simulation"},
                            metadata={"show_view": True, "presentation_hold": True})
            url = "/dashboard/api/workflows"
            self.assertEqual((await client.post(url, json=request)).status_code, 202)
            await until(lambda: any(e["kind"] == "presentation_hold" for e in dashboard.traces.events))
            self.assertEqual((await client.post(url + "/TASK-HOLD/cancel")).status_code, 202)
            await until(lambda: not dashboard.running)
            self.assertEqual(dashboard.traces.workflows["TASK-HOLD"]["status"], "canceled")
            self.assertIsNone(unist.state.bridge.job)
            self.assertEqual([e["capability"] for e in dashboard.traces.events if e["kind"] == "delegation_started"],
                             ["process_planning"])
