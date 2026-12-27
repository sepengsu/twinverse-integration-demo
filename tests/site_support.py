"""UNIST 연동 시험에서 함께 쓰는 서버와 요청 도우미."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import socket
import time
from collections.abc import AsyncIterator
from typing import Any

import uvicorn
from starlette.applications import Starlette

from agent_shared.config import AgentConfig, KafkaTransportConfig, UnistSiteConfig
from super_agent.supervisor.registry import AgentEndpoint
from unist.agent_adapter import create_unist_app
from unist.fake_unity import FakeUnity


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.asynccontextmanager
async def serve(app: Starlette, port: int) -> AsyncIterator[None]:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False, timeout_graceful_shutdown=1))
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.01)
    try:
        yield
    finally:
        server.should_exit = True
        await task


def unist_agent(port: int, **extra: Any) -> AgentConfig:
    return AgentConfig.model_validate({
        "name": "unist-gantry-agent", "description": "test", "capabilities": ["task_execution"],
        "a2a": {"port": port, "base_url": f"http://127.0.0.1:{port}", "timeout_seconds": 20, "poll_interval_seconds": 0.05},
        "backend": {"type": "unity"}, **extra,
    })


def endpoint(agent: AgentConfig, agent_id: str = "unist_task", **changes: Any) -> AgentEndpoint:
    return AgentEndpoint(**{
        "agent_id": agent_id, "name": agent.name, "base_url": agent.a2a.interface_url(), "timeout_seconds": agent.a2a.timeout_seconds,
        "poll_interval_seconds": agent.a2a.poll_interval_seconds, "transport": agent.transport, "request_topic": agent.request_topic(agent_id), **changes,
    })


PAYLOAD: dict[str, Any] = {
    "schema_version": "1.0", "request_id": "REQ-EXEC-TASK-001", "global_task_id": "TASK-001", "capability": "task_execution",
    "execution_mode": "unity_simulation", "path_id": "PATH-001", "scene_id": "GantryRobotArm", "robot_id": "unist_gantry_5axis",
    "frame_id": "work_origin", "unit": "mm", "feed_rate_mm_min": 600, "spindle_speed_rpm": 6000,
    "targets": [
        {"target_id": "P01", "role": "approach", "position": [-10, -5, 10]},
        {"target_id": "P02", "role": "pass_start", "position": [-10, -5, 0]},
        {"target_id": "P03", "role": "pass_end", "position": [10, -5, 0]},
        {"target_id": "P04", "role": "retract", "position": [10, -5, 10]},
    ],
}


def payload(**changes: Any) -> dict[str, Any]:
    return {**copy.deepcopy(PAYLOAD), **changes}


async def approve(_: dict[str, Any]) -> str:
    return "approve"


async def reject(_: dict[str, Any]) -> str:
    return "reject"


async def never(_: dict[str, Any]) -> str:
    await asyncio.Event().wait()
    return "reject"


@contextlib.asynccontextmanager
async def unist_site(
    *, decide: Any = approve, unity: bool = True, speed: float = 50.0, site: dict[str, Any] | None = None,
    kafka: KafkaTransportConfig | None = None, port: int | None = None, **agent_extra: Any,
) -> AsyncIterator[tuple[AgentConfig, Starlette]]:
    """UNIST Agent와 가짜 Unity를 켭니다."""
    port = port or free_port()
    agent = unist_agent(port, **agent_extra)
    # 이 fixture는 /bridge/job, /bridge/report를 쓰는 기존 HTTP 대역 전용입니다.
    app = create_unist_app(agent, UnistSiteConfig.model_validate({**(site or {}), "unity_transport": "http"}), kafka)
    async with serve(app, port):
        fake = asyncio.create_task(FakeUnity(agent.a2a.base_url_string(), decide, speed=speed, interval=0.02).run()) if unity else None
        try:
            await until(lambda: not unity or app.state.bridge.connected)
            yield agent, app
        finally:
            if fake is not None:
                fake.cancel()
                await asyncio.gather(fake, return_exceptions=True)


async def until(condition: Any, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("시간 안에 조건이 채워지지 않았습니다.")
        await asyncio.sleep(0.02)
