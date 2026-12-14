"""Unified LLM client. Supports OpenAI-compatible endpoints and Anthropic native."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx

from core.config import config


@dataclass
class LLMResponse:
    content: str
    tool_calls: list[dict]           # [{"id","name","arguments"}]
    stop_reason: str                 # "end_turn" | "tool_use" | "max_tokens" | ...
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class LLMClient:
    """OpenAI-compatible or Anthropic native."""

    def __init__(self) -> None:
        self.provider = config.llm_provider
        self.base_url = config.llm_api_base
        self.api_key = config.llm_api_key
        self.model = config.llm_model
        self.timeout = config.llm_timeout

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        system: str | None = None,
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> LLMResponse:
        model = model or self.model
        max_tokens = max_tokens or config.llm_max_tokens
        temperature = temperature if temperature is not None else config.llm_temperature

        if self.provider == "anthropic":
            return await self._anthropic_call(messages, tools, system, model, max_tokens, temperature)
        return await self._openai_call(messages, tools, system, model, max_tokens, temperature)

    # ---- OpenAI-compatible ----
    async def _openai_call(self, messages, tools, system, model, max_tokens, temperature) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": model,
            "messages": ([{"role": "system", "content": system}] if system else []) + messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = [{"type": "function", "function": t} for t in tools]
            payload["tool_choice"] = "auto"

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(
                f"{self.base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()

        choice = data["choices"][0]
        msg = choice["message"]
        tool_calls = []
        for tc in msg.get("tool_calls") or []:
            args_raw = tc["function"]["arguments"]
            try:
                args = json.loads(args_raw) if isinstance(args_raw, str) else args_raw
            except json.JSONDecodeError:
                args = {"_raw": args_raw}
            tool_calls.append({"id": tc["id"], "name": tc["function"]["name"], "arguments": args})

        usage = data.get("usage") or {}
        return LLMResponse(
            content=msg.get("content") or "",
            tool_calls=tool_calls,
            stop_reason=choice.get("finish_reason", "stop"),
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
        )

    # ---- Anthropic native ----
    async def _anthropic_call(self, messages, tools, system, model, max_tokens, temperature) -> LLMResponse:
        # Convert OpenAI-style messages (role/content) to Anthropic format
        anthropic_messages = []
        for m in messages:
            if m["role"] == "tool":
                # Previous tool result → wrap into user message with tool_result block
                anthropic_messages.append({
                    "role": "user",
                    "content": [{
                        "type": "tool_result",
                        "tool_use_id": m.get("tool_call_id") or m.get("id", ""),
                        "content": m["content"] if isinstance(m["content"], str) else json.dumps(m["content"]),
                    }],
                })
            else:
                anthropic_messages.append({"role": m["role"], "content": m["content"]})

        payload: dict[str, Any] = {
            "model": model,
            "messages": anthropic_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = [
                {"name": t["name"], "description": t["description"],
                 "input_schema": t["parameters"]}
                for t in tools
            ]

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(
                f"{self.base_url}/v1/messages",
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()

        text_parts, tool_calls = [], []
        for block in data.get("content") or []:
            if block["type"] == "text":
                text_parts.append(block["text"])
            elif block["type"] == "tool_use":
                tool_calls.append({
                    "id": block["id"],
                    "name": block["name"],
                    "arguments": block.get("input") or {},
                })

        usage = data.get("usage") or {}
        return LLMResponse(
            content="".join(text_parts),
            tool_calls=tool_calls,
            stop_reason=data.get("stop_reason", "end_turn"),
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
        )


_client: LLMClient | None = None


def get_llm() -> LLMClient:
    global _client
    if _client is None:
        _client = LLMClient()
    return _client
