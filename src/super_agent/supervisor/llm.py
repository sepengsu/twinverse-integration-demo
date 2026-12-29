"""Supervisor가 쓰는 LLM. OpenAI 형식의 chat/completions를 받는 곳이면 어디든 같은 코드로 부릅니다.

모델은 SUPERVISOR_AGENT_MODEL에 "제공자:모델"로, 키는 그 제공자의 API 키로 site.env에 적습니다.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from agent_shared.config import LlmConfig


ADDRESSES = {
    "openrouter": "https://openrouter.ai/api/v1",
    "openai": "https://api.openai.com/v1",
    "google": "https://generativelanguage.googleapis.com/v1beta/openai",
    "anthropic": "https://api.anthropic.com/v1",
}


class LlmError(Exception):
    """화면에 그대로 보여 줄 실패 이유. refused는 보낸 내용을 모델이 받지 못한 경우입니다(그림을 못 읽는 모델 등)."""

    def __init__(self, reason: str, *, refused: bool = False) -> None:
        super().__init__(reason)
        self.refused = refused


class Llm:
    unforced: set[str] = set()  # 도구 하나를 지정해 부르게 할 수 없는 모델(Claude Sonnet 5.6 등). 한 번 거절당하면 기억합니다.

    def __init__(self, config: LlmConfig) -> None:
        provider, _, self.model = config.supervisor_agent_model.partition(":")
        self.address = config.supervisor_agent_url or ADDRESSES.get(provider, "")
        self.key = config.keys[provider].get_secret_value() if config.work_llm_enabled and provider in config.keys else ""
        self.options = config.supervisor_agent_kwargs
        # 답의 최대 길이를 정하지 않으면 OpenRouter가 요청마다 큰 금액을 미리 잡아 두어, 잔액이 남아 있어도 거절(402)할 수 있습니다.
        self.limit = {"max_tokens": 4000} if provider == "openrouter" else {}
        self.sees = True  # 그림을 받지 못하는 모델이면 agent.py가 False로 바꿉니다.
        self.client: httpx.AsyncClient | None = None  # Windows에서는 만드는 데 오래 걸려, 한 번 만들어 계속 씁니다.

    @property
    def ready(self) -> bool:
        return bool(self.address and self.key and self.model)

    async def ask(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        """LLM의 답 하나. tool_calls가 있으면 부를 도구, 없으면 content가 사용자에게 할 말입니다."""
        body = {"model": self.model, "messages": messages, "tools": tools, **self.limit, **self.options}
        if len(tools) == 1 and self.model not in self.unforced:
            body["tool_choice"] = {"type": "function", "function": {"name": tools[0]["function"]["name"]}}
        try:
            if self.client is None:
                self.client = await asyncio.to_thread(httpx.AsyncClient, timeout=60)
            response = await self._post(body)
            if response.status_code == 400 and body.pop("tool_choice", None):
                response = await self._post(body)
                if response.is_success:
                    self.unforced.add(self.model)
            response.raise_for_status()
            message = response.json()["choices"][0]["message"]
            if not isinstance(message, dict):
                raise ValueError
            for call in message.get("tool_calls") or []:
                json.loads(call["function"]["arguments"] or "{}")
        except httpx.HTTPStatusError as exc:
            raise LlmError(f"모델 서버 응답 {exc.response.status_code}", refused=exc.response.status_code in (400, 404, 415, 422)) from exc
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            raise LlmError(f"{type(exc).__name__}") from exc
        return message

    async def _post(self, body: dict[str, Any]) -> httpx.Response:
        return await self.client.post(f"{self.address}/chat/completions", json=body, headers={"Authorization": f"Bearer {self.key}"})
