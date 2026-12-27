"""Unity 없이 로컬 TCP와 Kafka를 연습합니다. 기구학과 장비가 없는 테스트 대역입니다."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import time
from typing import Any

from unist.tcp_protocol import HOST, VERSION, encode, local_command, receive, session_path


class FakeTcpUnity:
    """실제 C#과 같은 프레임을 주고받고, 선분 사이를 시간에 따라 모의 이동합니다."""

    def __init__(self, port: int, speed: float = 10):
        self.port, self.speed = port, speed
        self.tcp = [769.4, 0., -496.447]
        self.motors = [0.] * 5
        self.gantry = [0.] * 3
        self.rpm = 0.
        self.start = self.target = self.tcp[:]
        self.begin = self.duration = 0.
        self.writer: asyncio.StreamWriter | None = None

    def handle(self, message: dict[str, Any]) -> dict[str, Any]:
        op = message["op"]
        elapsed = (time.monotonic() - self.begin) * self.speed
        if self.duration:
            t = min(1., elapsed / self.duration)
            self.tcp = [a + t * (b - a) for a, b in zip(self.start, self.target)]
            if t == 1.:
                self.duration = 0.
        answer = {"id": message["id"], "ok": True}
        if op == "evaluate":
            answer.update(reachable=True, margin=10., solution=self.motors)
        elif op == "move":
            self.start, self.target = self.tcp[:], message["target"]
            self.begin, elapsed = time.monotonic(), 0.
            self.duration = math.dist(self.tcp, self.target) * 60 / message["feed"]
        elif op == "spindle":
            self.rpm = message["rpm"]
        elif op == "stop":
            self.duration = self.rpm = 0.
        elif op not in ("state", "dry_run"):
            answer.update(ok=False, error="Unknown operation")
        return dict(answer, tcp=self.tcp, gantry=self.gantry, motors=self.motors, rpm=self.rpm,
                    pending=max(0, math.ceil((self.duration - elapsed) / .02)), paused=False, truncated=False, fixed_dt=.02)

    async def connect(self) -> None:
        token = json.loads(session_path(self.port).read_text(encoding="utf-8"))["token"]
        reader, self.writer = await asyncio.open_connection(HOST, self.port)
        try:
            self.writer.write(encode({"role": "unity", "v": VERSION, "token": token,
                                      "scene": "GantryRobotArm", "executor": "fake_unity"}))
            await self.writer.drain()
            while True:
                call = await receive(reader)
                self.writer.write(encode(self.handle(call)))
                await self.writer.drain()
        finally:
            self.duration = self.rpm = 0.
            self.writer.close()
            with contextlib.suppress(OSError):
                await self.writer.wait_closed()

    async def reconnect(self) -> None:
        while True:
            with contextlib.suppress(OSError, EOFError, ValueError):
                await self.connect()
            await asyncio.sleep(.3)


async def approve_fake_only(port: int) -> None:
    while True:
        await asyncio.sleep(.1)
        with contextlib.suppress(OSError, EOFError, ValueError):
            state = await local_command(port, "status")
            job = state.get("job")
            if not job or state["executor"] != "fake_unity" or state["instances"] != 1 or job["phase"] != "waiting_approval":
                continue
            await asyncio.sleep(3)
            # 보고 있는 모의 작업과 동일한 티켓에만 응답합니다.
            await local_command(port, "approve", ticket=job["ticket"], request_id=job["request_id"], fake_only=True)


async def run(port: int, speed: float, auto_approve: bool) -> None:
    peer = FakeTcpUnity(port, speed)
    async with asyncio.TaskGroup() as group:
        group.create_task(peer.reconnect())
        if auto_approve:
            group.create_task(approve_fake_only(port))


def main() -> None:
    parser = argparse.ArgumentParser(description="Unity TCP 모의 실행기")
    parser.add_argument("--port", type=int, default=int(os.environ.get("UNIST_UNITY_TCP_PORT", "9103")))
    parser.add_argument("--speed", type=float, default=10)
    parser.add_argument("--auto-approve", action="store_true", help="모의 실행기 작업만 3초 후 승인")
    args = parser.parse_args()
    if not 0 < args.speed <= 1000:
        parser.error("배속은 0 초과 1000 이하입니다.")
    try:
        asyncio.run(run(args.port, args.speed, args.auto_approve))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
