"""Receive two live Unity Editor views. No robot controls are exposed on this port."""

from __future__ import annotations

import asyncio
import json
import math
import os
import secrets
import struct
import time
from urllib.parse import urlsplit

from starlette.websockets import WebSocket, WebSocketDisconnect


class ShowCamera:
    def __init__(self):
        self.key = os.getenv("TWINVERSE_CAMERA_KEY", "")
        self.server = None
        self.source = None
        self.frame = None
        self.seen = 0.
        self.sequence = 0

    async def start(self):
        if self.key:
            self.server = await asyncio.start_server(self.receive, "127.0.0.1", 9114)

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        if self.source:
            self.source.close()

    @property
    def live(self):
        return self.frame is not None and time.monotonic() - self.seen < 2

    async def read_frame(self, reader):
        size, = struct.unpack("!I", await reader.readexactly(4))
        if not 0 < size <= 1024:
            raise ValueError()
        header = json.loads(await reader.readexactly(size))
        if not isinstance(header, dict) or not self.key or not secrets.compare_digest(header.get("key", ""), self.key):
            raise ValueError()
        count = header.get("size")
        if type(count) is not int or not 16 < count <= 1_500_000:
            raise ValueError()
        pose = header.get("pose")
        # Tool projection in the close-up, XYZ in mm, spindle RPM and queued samples.
        if not isinstance(pose, list) or len(pose) != 7 or not all(type(x) in (float, int) and math.isfinite(x) for x in pose):
            raise ValueError()
        jpg = await reader.readexactly(count)
        if not (jpg.startswith(b"\xff\xd8") and jpg.endswith(b"\xff\xd9")):
            raise ValueError()
        return struct.pack("!7f", *pose) + jpg

    async def receive(self, reader, writer):
        try:
            while True:
                frame = await asyncio.wait_for(self.read_frame(reader), 5.)
                if self.source is not None and self.source is not writer:
                    break
                self.source = writer
                self.seen = time.monotonic()
                self.frame = frame
                self.sequence += 1
        except (ValueError, TypeError, OverflowError, TimeoutError, OSError, asyncio.IncompleteReadError):
            pass
        finally:
            if self.source is writer:
                self.source = self.frame = None
            writer.close()

    async def stream(self, socket: WebSocket):
        origin = urlsplit(socket.headers.get("origin", ""))
        if (not self.key or not socket.client or socket.client.host not in ("127.0.0.1", "::1")
                or origin.hostname not in ("127.0.0.1", "localhost") or origin.netloc != socket.headers.get("host")):
            await socket.close()
            return
        await socket.accept()
        last = 0
        try:
            while True:
                if self.live and self.sequence != last:
                    last = self.sequence
                    await asyncio.wait_for(socket.send_bytes(self.frame), 1.)
                elif not self.live:
                    await socket.send_text("waiting")
                    await asyncio.sleep(.4)
                await asyncio.sleep(.012)
        except (WebSocketDisconnect, TimeoutError, OSError, RuntimeError):
            pass
