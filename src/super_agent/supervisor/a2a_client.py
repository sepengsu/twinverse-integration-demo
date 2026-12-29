"""Supervisor가 기관 Agent를 호출할 때 사용하는 공식 A2A SDK 래퍼입니다."""

from __future__ import annotations

import asyncio
import time
import uuid
import json
from collections.abc import Callable
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from a2a.client import ClientConfig, create_client
from a2a.types.a2a_pb2 import (
    CancelTaskRequest,
    GetTaskRequest,
    Message,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    Task,
    TaskState,
)
from a2a.utils.constants import TransportProtocol

from agent_shared.a2a import FINAL_STATES, dict_to_data_part, part_to_data
from super_agent.supervisor.registry import AgentEndpoint


class A2AArtifact(BaseModel):
    """Structured artifact extracted from an A2A task response."""

    model_config = ConfigDict(extra="forbid")

    name: str
    data: dict[str, Any]
    artifact_id: str | None = None


class A2ATaskResult(BaseModel):
    """SDK-independent result consumed by the supervisor execution loop."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    state: str
    artifacts: list[A2AArtifact] = Field(default_factory=list)

    def artifact_data(self, name: str) -> dict[str, Any] | None:
        for artifact in self.artifacts:
            if artifact.name == name:
                return artifact.data
        return None

    def first_artifact_data(self) -> dict[str, Any] | None:
        return self.artifacts[0].data if self.artifacts else None


# 긴 작업의 상태를 이 시간 동안 확인하지 못하면 끊긴 것으로 봅니다.
LOST_SECONDS = 30.0


class A2AAgentClient:
    """구조화된 요청을 보내고 Task 상태·Artifact를 Supervisor 형식으로 돌려줍니다."""

    supports_observer = True

    def __init__(self, endpoint: AgentEndpoint) -> None:
        self.endpoint = endpoint
        # 도중에 취소했을 때 상대 Agent가 알려 준 마지막 상태. 확인받지 못했으면 None입니다.
        self.cancel_result: A2ATaskResult | None = None

    async def send_structured_message(
        self,
        payload: dict[str, Any],
        *,
        observer: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> A2ATaskResult:
        polling = self.endpoint.poll_interval_seconds is not None

        async def observe_request(request: httpx.Request) -> None:
            # 상태 확인을 위한 반복 조회는 기록하지 않고, 상태가 바뀐 것만 남깁니다.
            if observer is not None and not _is_status_poll(request):
                observer("http_request", {
                    "method": request.method,
                    "url": str(request.url.copy_with(username=None, password=None)),
                    "body": _json_body(request.content),
                })

        async def observe_response(response: httpx.Response) -> None:
            if observer is not None:
                # SSE 응답 본문은 SDK가 읽어야 하므로 관찰용 기록에서 소비하지 않습니다.
                is_stream = "text/event-stream" in response.headers.get("content-type", "")
                body = None if is_stream else _json_body(await response.aread())
                # 비동기 HTTP의 첫 POST는 접수증입니다. 실제 실행 결과는 마지막 GET으로 옵니다.
                final_poll = _is_status_poll(response.request)
                if final_poll:
                    task = body.get("task", body) if isinstance(body, dict) else {}
                    status = task.get("status") if isinstance(task, dict) else None
                    state = status.get("state") if isinstance(status, dict) else None
                    if state not in {TaskState.Name(s) for s in FINAL_STATES}:
                        return
                observer("http_response", {
                    **({"final_poll": True} if final_poll else {}),
                    "method": response.request.method,
                    "url": str(response.request.url.copy_with(username=None, password=None)),
                    "status_code": response.status_code,
                    "body": body,
                })

        httpx_client = await asyncio.to_thread(
            httpx.AsyncClient,
            timeout=self.endpoint.timeout_seconds,
            event_hooks={"request": [observe_request], "response": [observe_response]} if observer else None,
        )
        client = None
        try:
            client = await create_client(
                self.endpoint.base_url,
                client_config=ClientConfig(
                    streaming=self.endpoint.streaming,
                    httpx_client=httpx_client,
                    supported_protocol_bindings=[TransportProtocol.HTTP_JSON.value],
                ),
            )
            request = SendMessageRequest(
                # 기관 간 입력은 텍스트 설명이 아닌 구조화된 A2A DataPart로 전달합니다.
                message=Message(
                    message_id=str(uuid.uuid4()),
                    role=Role.ROLE_USER,
                    parts=[dict_to_data_part(payload)],
                ),
                configuration=SendMessageConfiguration(history_length=0 if polling else 10, return_immediately=polling),
            )
            responses = [response async for response in client.send_message(request)]
            if polling and responses:
                return task_result(await self._follow(client, responses[-1].task, observer))
        except A2AClientError:
            raise
        except Exception as exc:
            if "All connection attempts failed" in str(exc):
                raise A2AClientError(f"{self.endpoint.label} 프로그램이 꺼져 있습니다({self.endpoint.base_url}). 프로그램을 켠 창을 확인하세요.") from exc
            raise A2AClientError(f"A2A call to {self.endpoint.agent_id} failed: {exc}") from exc
        finally:
            if client is not None:
                await client.close()
            else:
                await httpx_client.aclose()

        if not responses:
            raise A2AClientError(f"A2A call to {self.endpoint.agent_id} returned no responses.")

        return task_result(responses[-1].task)

    async def _follow(
        self,
        client: Any,
        task: Task,
        observer: Callable[[str, dict[str, Any]], None] | None,
    ) -> Task:
        """접수된 작업의 상태를 주기적으로 물어보고, 시간이 넘거나 취소되면 상대 Agent에도 취소를 알립니다."""
        interval = self.endpoint.poll_interval_seconds or 0.5
        heard_at = time.monotonic()
        deadline = heard_at + self.endpoint.timeout_seconds
        mark = None
        try:
            while task.status.state not in FINAL_STATES:
                current = (task.status.state, task.status.message.message_id)
                if observer is not None and current != mark:
                    observer("task_progress", task_progress(task))
                mark = current
                if time.monotonic() > deadline:
                    await self._cancel(client, task.id)
                    raise A2AClientError(f"{self.endpoint.label}에서 {self.endpoint.timeout_seconds:.0f}초 안에 끝나지 않아 취소를 요청했습니다.")
                await asyncio.sleep(interval)
                try:
                    task = await client.get_task(GetTaskRequest(id=task.id, history_length=0))
                    heard_at = time.monotonic()
                except Exception as exc:
                    if time.monotonic() - heard_at > LOST_SECONDS:
                        raise A2AClientError(
                            f"{self.endpoint.label} 프로그램의 상태를 {LOST_SECONDS:.0f}초 넘게 확인하지 못했습니다. 로봇이 움직이고 있는지 화면에서 확인하세요: {exc}"
                        ) from exc
            return task
        except asyncio.CancelledError:
            await self._cancel(client, task.id)
            raise

    async def _cancel(self, client: Any, task_id: str) -> None:
        try:
            task = await asyncio.wait_for(client.cancel_task(CancelTaskRequest(id=task_id)), timeout=10)
            if task.status.state in FINAL_STATES:
                self.cancel_result = task_result(task)
        except Exception:
            pass


def task_result(task: Task, *, allow_text: bool = False) -> A2ATaskResult:
    """A2A Task에서 각 Artifact의 DataPart를 꺼내 실행 루프가 검증할 수 있게 합니다."""
    artifacts: list[A2AArtifact] = []
    for artifact in task.artifacts:
        for part in artifact.parts:
            data = part_to_data(part)
            if data is not None:
                artifacts.append(A2AArtifact(name=artifact.name, artifact_id=artifact.artifact_id or None, data=data))
                break
    # UNIST의 machine_state는 부가 정보입니다. 실패·추가 질문도 첫 결과에서 원문을 읽습니다.
    if allow_text and all(item.name == "machine_state" for item in artifacts) and (said := task_progress(task)["message"]):
        artifacts.insert(0, A2AArtifact(name="answer", data={"message": said}))
    return A2ATaskResult(task_id=task.id, state=_task_state_name(task.status.state), artifacts=artifacts)


def task_progress(task: Task) -> dict[str, Any]:
    """진행 중 Task의 상태 메시지를 대시보드용으로 풉니다."""
    progress: dict[str, Any] = {"task_id": task.id, "state": _task_state_name(task.status.state), "message": ""}
    for part in task.status.message.parts:
        data = part_to_data(part)
        if data is not None:
            progress.update(data)
        elif part.WhichOneof("content") == "text":
            progress["message"] = part.text
    return progress


def _is_status_poll(request: httpx.Request) -> bool:
    return request.method == "GET" and "/tasks/" in request.url.path


class A2AClientError(RuntimeError):
    """Raised when an A2A delegation cannot be completed."""


def _task_state_name(state: int) -> str:
    try:
        return TaskState.Name(state).removeprefix("TASK_STATE_").lower()
    except ValueError:
        return str(state)


def _json_body(body: bytes) -> Any:
    if not body:
        return None
    if len(body) > 256_000:
        return {"truncated": True, "byte_length": len(body)}
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return body[:2000].decode("utf-8", errors="replace")
