"""테스트용 로컬 A2A 엔드포인트와 네트워크 도우미입니다."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import time
from collections.abc import AsyncIterator
from typing import Any

import uvicorn
from starlette.applications import Starlette

from starlette.responses import JSONResponse
from starlette.routing import Route

from a2a.server.agent_execution import AgentExecutor
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.routes import create_agent_card_routes, create_rest_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types.a2a_pb2 import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Task, TaskState, TaskStatus
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT, TransportProtocol

from agent_shared.a2a import dict_to_data_part, part_to_data, timestamp_now
from agent_shared.config import AgentConfig
from agent_shared.task_contracts import TaskExecutionRequest
from super_agent.supervisor.registry import AgentEndpoint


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


def endpoint(agent: AgentConfig, agent_id: str = "unist_task", **changes: Any) -> AgentEndpoint:
    return AgentEndpoint(**{
        "agent_id": agent_id, "name": agent.name, "base_url": agent.a2a.interface_url(), "timeout_seconds": agent.a2a.timeout_seconds,
        "poll_interval_seconds": agent.a2a.poll_interval_seconds, "transport": agent.transport, "request_topic": agent.request_topic(agent_id), **changes,
    })


async def until(condition: Any, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("시간 안에 조건이 채워지지 않았습니다.")
        await asyncio.sleep(0.02)

class ContractResponses(AgentExecutor):
    """테스트 프로세스에서만 A2A 요청 ID를 반영한 고정 응답을 돌려줍니다."""

    def __init__(self, process=None):
        self.process = process

    async def execute(self, context, event_queue):
        payload = part_to_data(context.message.parts[0])
        ids = {key: payload[key] for key in ("request_id", "global_task_id")}
        await event_queue.enqueue_event(Task(
            id=context.task_id, context_id=context.context_id,
            status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED, timestamp=timestamp_now()),
        ))
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.start_work()
        name = payload["capability"]
        if name == "process_planning":
            name = "process_plan"
            data = dict(plan_id="PP-001", part_id=payload["part_id"], machine_id="Machine_01", operations=[{
                "operation_id": "op-1", "name": "test", "sequence": 1, "part_id": payload["part_id"],
                "resource_id": "Machine_01", "estimated_duration_seconds": 1,
                "parameters": {"feed_rate_mm_min": 800, "spindle_speed_rpm": 6000},
            }])
            if self.process:
                data = self.process(payload)
        elif name == "task_execution":
            name = "task_result"
            job = TaskExecutionRequest.model_validate(payload)
            data = dict(path_id=job.path_id, execution_mode=job.execution_mode, status="completed",
                        executor="fake_unity", simulation_completed=True, operator_approved=True,
                        feed_rate_mm_min=job.feed_rate_mm_min, spindle_speed_rpm=job.spindle_speed_rpm,
                        path_length_mm=job.path_length_mm(), planned_seconds=job.estimated_seconds())
        else:
            data = {"information_id": "test"}
        await updater.add_artifact([dict_to_data_part({**ids, **data, "artifact_type": name})],
                                   artifact_id="result", name=name, last_chunk=True)
        await updater.complete()

    async def cancel(self, context, event_queue):
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


def contract_handler(agent: AgentConfig, process=None):
    card = AgentCard(
        name=agent.name, description="A2A protocol test", version="1", capabilities=AgentCapabilities(),
        supported_interfaces=[AgentInterface(url=agent.a2a.interface_url(),
            protocol_binding=TransportProtocol.HTTP_JSON.value, protocol_version=PROTOCOL_VERSION_CURRENT)],
        default_input_modes=["application/json"], default_output_modes=["application/json"],
        skills=[AgentSkill(id=key, name=key, description="test", tags=["test"]) for key in agent.capabilities],
    )
    handler = DefaultRequestHandlerV2(agent_executor=ContractResponses(process), task_store=InMemoryTaskStore(), agent_card=card)
    return card, handler


def contract_app(agent: AgentConfig):
    card, handler = contract_handler(agent)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            await handler.aclose()

    return Starlette(routes=[
        Route("/health", lambda _: JSONResponse({"status": "ok"})),
        *create_agent_card_routes(card), *create_rest_routes(handler),
    ], lifespan=lifespan)
