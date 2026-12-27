"""Unity가 없는 PC에서 통신과 승인 순서만 연습하는 대역입니다.

로봇 모델도, 도달 가능 검사도 없습니다. 결과의 executor에는 항상 fake_unity가 남습니다.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import httpx


Decision = Callable[[dict[str, Any]], Awaitable[str]]


class FakeUnity:
    """A2AUnistBridge.cs와 같은 순서로 묻고 보고합니다."""

    def __init__(self, base_url: str, decide: Decision, *, speed: float = 1.0, interval: float = 0.3) -> None:
        self.client = httpx.AsyncClient(base_url=base_url, timeout=5, trust_env=False)
        self.decide, self.speed, self.interval = decide, speed, interval
        self.instance = uuid.uuid4().hex
        self.request_id = ""
        self.phase = "idle"

    async def run(self) -> None:
        async with self.client:
            while True:
                try:
                    reply = await self.poll()
                    if reply.get("has_job"):
                        await self.handle(reply["job"])
                except (httpx.HTTPError, ValueError):
                    # 어댑터가 꺼지면 진짜 Unity처럼 하던 일을 멈추고 다시 연결될 때까지 기다립니다.
                    self.request_id, self.phase = "", "idle"
                    await asyncio.sleep(self.interval)
                await asyncio.sleep(self.interval)

    async def poll(self) -> dict[str, Any]:
        query = {"scene": "fake", "executor": "fake_unity", "phase": self.phase, "request_id": self.request_id, "instance": self.instance}
        response = await self.client.get("/bridge/job", params=query)
        response.raise_for_status()
        return response.json()

    async def handle(self, job: dict[str, Any]) -> None:
        self.request_id = job["request_id"]
        try:
            await self._handle(job)
        finally:
            self.request_id, self.phase = "", "idle"

    async def _handle(self, job: dict[str, Any]) -> None:
        if job["execution_mode"] != "unity_simulation":
            await self.report(job, "failed", message="연습용 대역은 실제 장비 작업을 받지 않습니다.")
            return
        await self.report(job, "checking")
        await self.report(job, "waiting_approval")
        waiting = asyncio.ensure_future(self.decide(job))
        while not waiting.done():
            reply = await self.poll()
            if reply["stop"]:
                waiting.cancel()
                await self.report(job, "stopped", message=reply["stop_reason"])
                return
            await asyncio.wait({waiting}, timeout=self.interval)
        if waiting.result() != "approve":
            await self.report(job, "rejected", message="작업자가 거절했습니다.")
            return
        # 승인 기록이 어댑터에 남은 것을 확인한 뒤에만 움직입니다.
        reply = await self.report(job, "approved")
        if reply["stop"]:
            await self.report(job, "stopped", message=reply["message"])
            return
        await self._play(job)

    async def _play(self, job: dict[str, Any]) -> None:
        points = [[0.0, 0.0, 0.0], *[target["position"] for target in job["targets"]]]
        lengths = [math.dist(a, b) for a, b in zip(points, points[1:])]
        total, feed = sum(lengths), job["feed_rate_mm_min"] / 60
        corners = [(sum(lengths[:index]), points[index]) for index in range(1, len(points) - 1)]
        started, trace, sent = time.monotonic(), [], 0
        while True:
            travelled = (time.monotonic() - started) * self.speed * feed
            done = travelled >= total
            # 지나온 모서리도 남깁니다. 그러지 않으면 그림에서 모서리가 잘려 보입니다.
            while corners and corners[0][0] < min(travelled, total):
                length, corner = corners.pop(0)
                trace.append([length / feed, *corner])
            trace.append([min(travelled, total) / feed, *_along(points, lengths, min(travelled, total))])
            reply = await self.report(
                job, "completed" if done else "running", message="연습용 대역이 경로를 끝냈습니다." if done else "",
                progress=min(1.0, travelled / total), trace=[value for point in trace[sent:] for value in point], trace_offset=sent,
                executed_seconds=min(travelled, total) / feed, spindle_commanded_rpm=job["spindle_command_rpm"],
            )
            sent = len(trace)
            if done:
                return
            if reply["stop"]:
                await self.report(job, "stopped", message=reply["message"])
                return
            await asyncio.sleep(self.interval)

    async def report(self, job: dict[str, Any], phase: str, **values: Any) -> dict[str, Any]:
        self.phase = phase
        response = await self.client.post("/bridge/report", json={
            "report_key": job["report_key"], "phase": phase, "executor": "fake_unity", "machine_connected": False, "trace_offset": 0, **values,
        })
        return response.json()


def _along(points: list[list[float]], lengths: list[float], distance: float) -> list[float]:
    for start, end, length in zip(points, points[1:], lengths):
        if distance <= length and length > 0:
            return [a + (b - a) * distance / length for a, b in zip(start, end)]
        distance -= length
    return list(points[-1])


async def approve_soon(job: dict[str, Any]) -> str:
    print(f"[연습용] 3초 뒤 자동 승인: {job['request_id']}", flush=True)
    await asyncio.sleep(3)
    return "approve"


async def ask_console(job: dict[str, Any]) -> str:
    print(f"\n작업 {job['request_id']}: 경로 {job['path_length_mm']:.0f} mm, 약 {job['estimated_seconds']:.0f}초, F{job['feed_rate_mm_min']:.0f}", flush=True)
    answer = await asyncio.to_thread(input, "승인하고 실행할까요? [y/n] ")
    return "approve" if answer.strip().lower() in {"y", "yes", "ㅛ"} else "reject"


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Unity 없이 통신만 연습하는 대역")
    parser.add_argument("--url", default="http://127.0.0.1:9003", help="UNIST Agent 주소")
    parser.add_argument("--speed", type=float, default=1.0, help="재생 배속(연습용)")
    parser.add_argument("--auto-approve", action="store_true", help="3초 뒤 스스로 승인(연습·시험용)")
    args = parser.parse_args(argv)
    print("연습용 가짜 Unity입니다. 로봇 모델과 도달 검사가 없습니다. 끝내려면 Ctrl+C", flush=True)
    try:
        asyncio.run(FakeUnity(args.url, approve_soon if args.auto_approve else ask_console, speed=args.speed).run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
