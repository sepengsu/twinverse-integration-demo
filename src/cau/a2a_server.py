"""중앙대 A2A 서버. 고정 데이터, 후보 비교 데모, 실제 중앙대 LLM 중 하나를 연결합니다."""

from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
from collections.abc import Sequence
from typing import Any, AsyncIterator

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.routes import create_agent_card_routes, create_rest_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types.a2a_pb2 import AgentCapabilities, AgentCard, AgentInterface, AgentProvider, AgentSkill
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT, TransportProtocol

from agent_shared.config import AgentConfig, KafkaTransportConfig, PROJECT_ROOT, load_config
from agent_shared.kafka_worker import start_worker
from cau.a2a_executor import CauA2AExecutor
from cau.demo_agent import DemoCauBackend
from cau.dummy_backend import DummyCauBackend


def build_agent_card(agent: AgentConfig) -> AgentCard:
    interface_url = agent.a2a.interface_url()
    kind = agent.backend.type
    card = AgentCard(
        name=agent.name,
        description=agent.description,
        supported_interfaces=[
            AgentInterface(
                url=interface_url,
                protocol_binding=TransportProtocol.HTTP_JSON.value,
                protocol_version=PROTOCOL_VERSION_CURRENT,
            )
        ],
        provider=AgentProvider(organization="CAU", url="https://www.cau.ac.kr"),
        version="0.1.0",
        capabilities=AgentCapabilities(streaming=agent.a2a.streaming, push_notifications=False),
        default_input_modes=["application/json", "text/plain"],
        default_output_modes=["application/json"],
        skills=[
            AgentSkill(
                id="process_planning",
                name="Process planning",
                description={"dummy": "Create a deterministic dummy process plan for a part.",
                             "demo": "Compare synthetic machining conditions for simulation only."}.get(
                                 kind, "Recommend machining conditions with the CAU LLM agent."),
                tags=["manufacturing", "planning", kind],
                examples=["Create a process plan for Part_A on Machine_01."],
                input_modes=["application/json"],
                output_modes=["application/json"],
            ),
            AgentSkill(
                id="equipment_selection",
                name="Equipment selection",
                description="Select equipment for a manufacturing process.",
                tags=["manufacturing", "equipment", kind],
                examples=["Select equipment for machining Part_A."],
                input_modes=["application/json"],
                output_modes=["application/json"],
            ),
            AgentSkill(
                id="process_information",
                name="Process information",
                description="Describe CAU capabilities and process parameters.",
                tags=["manufacturing", "metadata", kind],
                examples=["Return supported process information."],
                input_modes=["application/json"],
                output_modes=["application/json"],
            ),
        ],
    )
    # 설정에 적은 기능만 Agent Card에 올립니다.
    for skill in [skill for skill in card.skills if agent.capabilities and skill.id not in agent.capabilities]:
        card.skills.remove(skill)
    return card


def create_cau_app(agent: AgentConfig | None = None, kafka: KafkaTransportConfig | None = None) -> Starlette:
    if agent is None:
        config = load_config()
        agent, kafka = config.require_agent("cau_process"), kafka or config.kafka

    # 기본은 YAML 샘플입니다. CAU_BACKEND=llm이면 중앙대가 이미 만든 LLM Agent를 부릅니다.
    if agent.backend.type == "llm":
        from cau.llm_adapter import LlmCauBackend

        backend = LlmCauBackend(agent.llm)
    elif agent.backend.type == "demo":
        backend = DemoCauBackend()
    else:
        backend = DummyCauBackend(agent.dummy.resolved_fixture_file(PROJECT_ROOT))
    executor = CauA2AExecutor(backend)
    agent_card = build_agent_card(agent)
    handler = DefaultRequestHandlerV2(
        agent_executor=executor,
        task_store=InMemoryTaskStore(),
        agent_card=agent_card,
    )

    def health_data() -> dict[str, Any]:
        return {"status": "ok", "agent": agent.name, "capabilities": agent.capabilities, "backend": agent.backend.type}

    async def health(_: Request) -> JSONResponse:
        return JSONResponse(health_data())

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        app.state.kafka_worker = await start_worker("cau_process", agent, kafka, handler, agent_card, health_data)
        try:
            yield
        finally:
            if app.state.kafka_worker is not None:
                await app.state.kafka_worker.close()
            await handler.aclose()

    routes = [
        Route("/health", health, methods=["GET"]),
        *create_agent_card_routes(agent_card),
        *create_rest_routes(handler, path_prefix=agent.a2a.path_prefix),
    ]
    return Starlette(routes=routes, lifespan=lifespan)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the standalone CAU A2A agent.")
    parser.add_argument("--config", default=None, help="Path to agents YAML file.")
    parser.add_argument("--env-file", default=None, help="Path to .env file.")
    parser.add_argument("--host", default=None, help="Override CAU A2A host.")
    parser.add_argument("--port", type=int, default=None, help="Override CAU A2A port.")
    args = parser.parse_args(argv)

    config = load_config(args.config, args.env_file)
    agent = config.require_agent("cau_process")
    host = args.host or agent.a2a.host
    port = args.port or agent.a2a.port

    import uvicorn

    uvicorn.run(
        create_cau_app(agent, config.kafka),
        host=host,
        port=port,
        log_level=config.supervisor.log_level.lower(),
    )


if __name__ == "__main__":
    main()
