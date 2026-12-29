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
    # 같은 모델이라도 접속하는 서버에 따라 도구 지정 지원 여부가 다릅니다.
    # OpenRouter의 Sonnet 5.6은 도구를 강제하면 400을 반환합니다. 명시적인 사용자 옵션은 그대로 둡니다.
    unforced: set[tuple[str, str]] = {(ADDRESSES["openrouter"], "anthropic/claude-sonnet-5.6")}

    def __init__(self, config: LlmConfig) -> None:
        provider, _, self.model = config.supervisor_agent_model.partition(":")
        self.address = config.supervisor_agent_url or ADDRESSES.get(provider, "")
        self.key = config.keys[provider].get_secret_value() if config.work_llm_enabled and provider in config.keys else ""
        self.options = dict(config.supervisor_agent_kwargs)
        if provider == "openrouter" and "max_completion_tokens" not in self.options:
            self.options.setdefault("max_tokens", 4000)
        self.sees = True  # 그림을 받지 못하는 모델이면 agent.py가 False로 바꿉니다.
        self.client: httpx.AsyncClient | None = None  # Windows에서는 만드는 데 오래 걸려, 한 번 만들어 계속 씁니다.

    @property
    def ready(self) -> bool:
        return bool(self.address and self.key and self.model)

    async def ask(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        """LLM의 답 하나. tool_calls가 있으면 부를 도구, 없으면 content가 사용자에게 할 말입니다."""
        body = {"model": self.model, "messages": messages, "tools": tools, **self.options}
        endpoint = (self.address, self.model)
        force = len(tools) == 1 and endpoint not in self.unforced and "tool_choice" not in self.options
        if force:
            body["tool_choice"] = {"type": "function", "function": {"name": tools[0]["function"]["name"]}}
        try:
            if self.client is None:
                self.client = await asyncio.to_thread(httpx.AsyncClient, timeout=60)
            response = await self._post(body)
            if response.status_code == 400 and force:
                del body["tool_choice"]
                response = await self._post(body)
                if response.is_success:
                    self.unforced.add(endpoint)
            response.raise_for_status()
            message = response.json()["choices"][0]["message"]
            if not isinstance(message, dict):
                raise ValueError
            for call in message.get("tool_calls") or []:
                if not call["id"] or not call["function"]["name"] or not isinstance(json.loads(call["function"]["arguments"] or "{}"), dict):
                    raise ValueError
        except httpx.HTTPStatusError as exc:
            raise LlmError(f"모델 서버 응답 {exc.response.status_code}", refused=exc.response.status_code in (400, 404, 415, 422)) from exc
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            raise LlmError(f"{type(exc).__name__}") from exc
        return message

    async def _post(self, body: dict[str, Any]) -> httpx.Response:
        return await self.client.post(f"{self.address}/chat/completions", json=body, headers={"Authorization": f"Bearer {self.key}"})
