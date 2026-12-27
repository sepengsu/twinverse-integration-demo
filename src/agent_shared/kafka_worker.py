"""기관 PC에서 요청을 받는 쪽입니다.

요청 칸에 온 요청을 그 기관의 A2A 처리기(HTTP로 부를 때와 같은 것)에 넘기고, 상태가 바뀔 때마다 답장 칸에 넣습니다.
서버로 나가는 연결만 하므로 기관 방화벽에서 포트를 열 필요가 없습니다. 꺼져 있던 동안 온 요청은 실행하지 않습니다.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from typing import Any

from google.protobuf.json_format import MessageToDict, ParseDict, ParseError

from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.types.a2a_pb2 import AgentCard, CancelTaskRequest, GetTaskRequest, Message, SendMessageConfiguration, SendMessageRequest
from a2a.utils.errors import A2AError

from agent_shared.a2a import FINAL_STATES
from agent_shared.config import AgentConfig, KafkaTransportConfig
from agent_shared.kafka_contracts import KafkaReplyEnvelope, KafkaRequestEnvelope
from agent_shared.kafka_link import KafkaLink


logger = logging.getLogger("a2a.kafka_worker")
HEARTBEAT_SECONDS = 10.0


class KafkaAgentWorker:
    def __init__(
        self, agent_id: str, topic: str, config: KafkaTransportConfig, handler: DefaultRequestHandlerV2, card: AgentCard,
        health: Callable[[], dict[str, Any]],
    ) -> None:
        self.agent_id, self.handler, self.card, self.health = agent_id, handler, card, health
        self.reply_topic = config.reply_topic
        self.link = KafkaLink(config, topic, self._receive)
        self._context = ServerCallContext()
        self._cancelled: set[str] = set()
        self._jobs: set[asyncio.Task[Any]] = set()

    async def close(self) -> None:
        for job in self._jobs:
            job.cancel()
        await asyncio.gather(*self._jobs, return_exceptions=True)
        await self.link.close()

    def _receive(self, raw: bytes | None) -> None:
        try:
            request = KafkaRequestEnvelope.model_validate_json(raw or b"")
        except ValueError as exc:
            logger.warning("[%s] 읽을 수 없는 메시지를 건너뜁니다: %s", self.agent_id, exc)
            return
        if (request.target_agent != self.agent_id or request.source_agent != "supervisor"
                or request.reply_topic != self.reply_topic):
            logger.warning("[%s] 송신자, 수신자 또는 응답 토픽이 달라 요청을 제외했습니다.", self.agent_id)
            return
        if request.operation == "cancel":
            self._cancelled.add(request.request_id)
            return
        self._cancelled.discard(request.request_id)
        answer = {"card": MessageToDict(self.card), "health": self.health()}
        job = asyncio.create_task(self._reply(request, agent=answer) if request.operation == "ping" else self._serve(request))
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)

    async def _serve(self, request: KafkaRequestEnvelope) -> None:
        """요청 하나를 끝까지 맡습니다. 바뀐 것이 없어도 10초마다 답해 살아 있음을 알립니다."""
        try:
            message = ParseDict(request.task.get("message", {}), Message())
            options = SendMessageConfiguration(return_immediately=True, history_length=0)
            task: Any = await self.handler.on_message_send(SendMessageRequest(message=message, configuration=options), self._context)
        except (ParseError, A2AError) as exc:
            logger.warning("[%s] 실행할 수 없는 요청입니다(%s): %s", self.agent_id, request.request_id, exc)
            return
        sent, sent_at = None, 0.0
        while sent is None or sent[0] not in FINAL_STATES:
            if request.request_id in self._cancelled:
                self._cancelled.discard(request.request_id)
                with contextlib.suppress(A2AError):  # 그새 끝났으면 취소할 것이 없습니다.
                    await self.handler.on_cancel_task(CancelTaskRequest(id=task.id), self._context)
            task = await self.handler.on_get_task(GetTaskRequest(id=task.id, history_length=0), self._context)
            now = (task.status.state, task.status.message.message_id, len(task.artifacts))
            if now != sent or time.monotonic() - sent_at > HEARTBEAT_SECONDS:
                # 보내지 못했으면 다음 차례에 다시 보냅니다.
                if await self._reply(request, task=MessageToDict(task)):
                    sent, sent_at = now, time.monotonic()
            await asyncio.sleep(0.2)

    async def _reply(self, request: KafkaRequestEnvelope, **content: Any) -> bool:
        reply = KafkaReplyEnvelope(
            correlation_id=request.correlation_id, global_task_id=request.global_task_id, request_id=request.request_id,
            source_agent=self.agent_id, **content,
        )
        try:
            await self.link.send(request.reply_topic, request.global_task_id, reply.encode())
        except ConnectionError as exc:
            logger.warning("[%s] 답장을 보내지 못했습니다: %s", self.agent_id, exc)
            return False
        return True


async def start_worker(
    agent_id: str, agent: AgentConfig, config: KafkaTransportConfig | None, handler: DefaultRequestHandlerV2, card: AgentCard,
    health: Callable[[], dict[str, Any]],
) -> KafkaAgentWorker | None:
    """설정의 transport가 kafka인 기관만 요청 칸을 읽습니다."""
    if agent.transport != "kafka":
        return None
    worker = KafkaAgentWorker(agent_id, agent.request_topic(agent_id), config or KafkaTransportConfig(), handler, card, health)
    await worker.link.start()
    return worker
