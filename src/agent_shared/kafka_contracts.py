"""AWS 서버(Kafka)로 주고받는 요청과 답장의 봉투입니다. 11/3 기관 통합 구상안의 예시를 따릅니다.

봉투 안의 `task`에는 A2A Message(요청)와 A2A Task(답장)의 JSON이 그대로 들어갑니다.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class KafkaRequestEnvelope(BaseModel):
    """기관의 요청 칸에 넣는 봉투."""

    schema_version: Literal["1.0"] = "1.0"
    # 비어 있으면 일반 요청입니다. cancel은 같은 request_id의 취소, ping은 켜져 있는지 확인입니다.
    operation: Literal["cancel", "ping"] | None = None
    request_id: str = Field(min_length=1)
    global_task_id: str = Field(min_length=1)
    correlation_id: str = Field(min_length=1)
    source_agent: str = "supervisor"
    target_agent: str
    capability: str
    # 다른 과제와 함께 쓰는 서버라 답장은 a2a.….reply 칸에만 넣습니다.
    reply_topic: str = Field(pattern=r"^a2a\.[a-zA-Z0-9_.-]+\.reply$")
    signature: str | None = None  # UNIST에 가공을 맡길 때만 넣습니다. 만드는 법은 unist/README.md에 있습니다.
    task: dict[str, Any] = Field(default_factory=dict)

    def encode(self) -> bytes:
        return self.model_dump_json(exclude_none=True).encode("utf-8")


class KafkaReplyEnvelope(BaseModel):
    """답장 칸에 넣는 봉투. correlation_id가 같은 요청의 답입니다."""

    schema_version: Literal["1.0"] = "1.0"
    correlation_id: str = Field(min_length=1)
    global_task_id: str = ""
    request_id: str = ""
    source_agent: str
    task: dict[str, Any] = Field(default_factory=dict)
    # ping의 답장에만 들어갑니다(Agent Card와 상태).
    agent: dict[str, Any] | None = None

    def encode(self) -> bytes:
        return self.model_dump_json(exclude_none=True).encode("utf-8")
