"""다른 PC에 있는 기관을 AWS 서버(Kafka)를 거쳐 부르는 쪽입니다.

요청은 그 기관의 요청 칸에 넣고, 답은 함께 쓰는 답장 칸에서 correlation_id가 같은 것만 골라 읽습니다.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from google.protobuf.json_format import MessageToDict, ParseDict, ParseError

from a2a.types.a2a_pb2 import Message, Part, Role, Task

from agent_shared.a2a import FINAL_STATES, dict_to_data_part
from agent_shared.config import KafkaTransportConfig
from agent_shared.kafka_contracts import KafkaReplyEnvelope, KafkaRequestEnvelope
from agent_shared.kafka_link import KafkaLink
from super_agent.supervisor.a2a_client import A2AClientError, A2ATaskResult, task_progress, task_result
from super_agent.supervisor.registry import AgentEndpoint


logger = logging.getLogger("a2a.kafka_client")
Observer = Callable[[str, dict[str, Any]], None]
Replies = asyncio.Queue[KafkaReplyEnvelope]


class KafkaRequestReply:
    """대시보드가 함께 쓰는 연결 하나. 답장이 오면 기다리는 요청에 나눠 줍니다."""

    def __init__(self, config: KafkaTransportConfig) -> None:
        self.config = config
        self.link = KafkaLink(config, config.reply_topic, self._deliver)
        self._waiting: dict[str, tuple[KafkaRequestEnvelope, Replies]] = {}

    def _deliver(self, raw: bytes | None) -> None:
        try:
            reply = KafkaReplyEnvelope.model_validate_json(raw or b"")
        except ValueError as exc:
            logger.warning("읽을 수 없는 답장을 건너뜁니다: %s", exc)
            return
        pending = self._waiting.get(reply.correlation_id)
        if pending is None:
            return
        request, queue = pending
        if (reply.source_agent != request.target_agent or reply.global_task_id != request.global_task_id
                or reply.request_id != request.request_id or (request.operation == "ping") != (reply.agent is not None)):
            logger.warning("요청과 기관, 작업 번호, 요청 번호 또는 응답 종류가 달라 제외했습니다 (%s).", request.request_id)
            return
        queue.put_nowait(reply)

    def request(self, endpoint: AgentEndpoint, request_id: str, global_task_id: str, capability: str, **content: Any) -> KafkaRequestEnvelope:
        return KafkaRequestEnvelope(
            request_id=request_id, global_task_id=global_task_id, correlation_id=uuid.uuid4().hex, target_agent=endpoint.agent_id,
            capability=capability, reply_topic=self.config.reply_topic, **content,
        )

    @contextmanager
    def replies(self, request: KafkaRequestEnvelope) -> Iterator[Replies]:
        queue = Replies()
        self._waiting[request.correlation_id] = (request, queue)
        try:
            yield queue
        finally:
            del self._waiting[request.correlation_id]

    async def send(self, endpoint: AgentEndpoint, request: KafkaRequestEnvelope) -> None:
        try:
            await self.link.send(endpoint.request_topic, request.global_task_id, request.encode())
        except ConnectionError as exc:
            raise A2AClientError(str(exc)) from exc

    async def ping(self, endpoint: AgentEndpoint, *, timeout: float = 5.0) -> dict[str, Any]:
        """그 기관의 프로그램이 켜져 있는지 묻고 Agent Card와 상태를 받습니다."""
        request, started = self.request(endpoint, "PING", "PING", "ping", operation="ping"), time.monotonic()
        with self.replies(request) as queue:
            await self.send(endpoint, request)
            try:
                reply = await asyncio.wait_for(queue.get(), timeout=timeout)
            except asyncio.TimeoutError:
                raise A2AClientError(f"{endpoint.label} PC에서 답이 없습니다. 그쪽 프로그램이 켜져 있는지 확인하세요.") from None
        return {"latency_ms": round((time.monotonic() - started) * 1000), **(reply.agent or {})}


class KafkaA2AClient:
    """A2AAgentClient와 똑같이 부르고, 전송만 AWS 서버를 씁니다."""

    supports_observer = True

    def __init__(self, endpoint: AgentEndpoint, hub: KafkaRequestReply) -> None:
        self.endpoint, self.hub = endpoint, hub
        self.cancel_result: A2ATaskResult | None = None

    async def send_structured_message(self, payload: dict[str, Any], *, observer: Observer | None = None) -> A2ATaskResult:
        machining = payload["capability"] == "gcode_machining"
        signature = None
        if machining:
            if self.endpoint.agent_id != "unist_task":
                raise A2AClientError("UNIST 전용 요청입니다.")
            signature = _signature(self.hub.config.unist_token.get_secret_value(), payload)
        message = Message(message_id=uuid.uuid4().hex, role=Role.ROLE_USER, parts=_parts(payload))
        request = self.hub.request(
            self.endpoint, payload["request_id"], payload["global_task_id"], payload["capability"], task={"message": MessageToDict(message)},
            signature=signature,
        )
        with self.hub.replies(request) as queue:
            if observer is not None:
                observer("kafka_request", {"topic": self.endpoint.request_topic, "body": request.model_dump(mode="json", exclude_none=True)})
            await self.hub.send(self.endpoint, request)
            try:
                return task_result(await self._wait(queue, observer, patient=machining), allow_text=machining)
            except (asyncio.CancelledError, A2AClientError):
                await self._cancel(request, queue)
                raise

    async def _wait(self, queue: Replies, observer: Observer | None, patient: bool = False) -> Task:
        """끝났다는 답이 올 때까지 기다립니다. 소식이 끊기면 이유를 담아 A2AClientError를 냅니다.

        patient는 UNIST에 가공을 맡겼을 때입니다. 받았다는 첫 답 뒤로는 끝날 때까지 소식이 없어도 기다립니다.
        """
        config, label = self.hub.config, self.endpoint.label
        deadline, seen = time.monotonic() + self.endpoint.timeout_seconds, None
        while (left := deadline - time.monotonic()) > 0:
            quiet = config.first_reply_timeout_seconds if seen is None else left if patient else config.idle_reply_timeout_seconds
            try:
                reply = await asyncio.wait_for(queue.get(), timeout=quiet)
                task = ParseDict(reply.task, Task())
            except asyncio.TimeoutError:
                if seen is None:
                    raise A2AClientError(f"{label} PC에서 {quiet:.0f}초 안에 답이 없습니다. 그쪽 프로그램이 켜져 있는지 확인하세요.") from None
                if patient:
                    break
                raise A2AClientError(f"{label} PC의 소식이 {quiet:.0f}초 동안 끊겼습니다. 인터넷과 그쪽 프로그램, 현장 상태를 확인하세요.") from None
            except ParseError as exc:
                raise A2AClientError(f"{label}의 답을 읽지 못했습니다: {exc}") from exc
            now = (task.status.state, task.status.message.message_id, len(task.artifacts))
            final = task.status.state in FINAL_STATES
            if observer is not None and final:
                observer("kafka_reply", {"topic": config.reply_topic, "body": reply.model_dump(mode="json", exclude_none=True)})
            elif observer is not None and now != seen:
                observer("task_progress", {**task_progress(task), "topic": config.reply_topic})
            if final:
                return task
            seen = now
        raise A2AClientError(f"{label}에서 {self.endpoint.timeout_seconds:.0f}초 안에 끝나지 않아 취소를 요청했습니다.")

    async def _cancel(self, request: KafkaRequestEnvelope, queue: Replies) -> None:
        """기다리기를 그만둘 때 그 기관에도 취소를 알리고, 멈췄다는 답을 8초까지 기다립니다."""
        try:
            async with asyncio.timeout(8):
                await self.hub.send(self.endpoint, request.model_copy(update={"operation": "cancel", "task": {}, "signature": None}))
                while self.cancel_result is None:
                    task = ParseDict((await queue.get()).task, Task())
                    if task.status.state in FINAL_STATES:
                        self.cancel_result = task_result(task, allow_text=request.capability == "gcode_machining")
        except (TimeoutError, A2AClientError, ParseError):
            logger.warning("%s의 취소 확인을 받지 못했습니다.", self.endpoint.label)


def _parts(payload: dict[str, Any]) -> list[Part]:
    """파일이 딸린 요청은 말(text)과 파일(data.file)을 나란히 담습니다. 작업 번호는 봉투에 있습니다. 받는 쪽 안내는 unist/README.md에 있습니다."""
    if payload["capability"] == "gcode_machining":
        return [Part(text=payload["message"]), dict_to_data_part({"file": payload["file"]})]
    return [dict_to_data_part(payload)]


def _signature(token: str, payload: dict[str, Any]) -> str:
    """UNIST 수신 측과 합의한 순서의 UTF-8 문자열에 HMAC을 적용합니다."""
    if not token.strip():
        raise A2AClientError("UNIST_TOKEN을 설정한 뒤에 G-code를 보내 주세요.")
    signed = "\n".join([payload["request_id"], payload["message"], payload["file"]["filename"], payload["file"]["content"]])
    return hmac.new(token.encode(), signed.encode(), hashlib.sha256).hexdigest()
