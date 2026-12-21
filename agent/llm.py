"""Unified LLM client. Supports OpenAI-compatible endpoints and Anthropic native."""
from __future__ import annotations

import asyncio
import json
import logging
import ssl
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from agent.errors import LLMError, translate_llm_error
from core.config import config

log = logging.getLogger(__name__)

RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_RETRIES = 3

# Shared SSLContext avoids reloading the ~3MB system CA bundle on every request
_SSL_CTX = ssl.create_default_context()
_LIMITS = httpx.Limits(max_connections=10, max_keepalive_connections=4, keepalive_expiry=30.0)


def is_local_endpoint(base_url: str) -> bool:
    """True if base_url points to a local/LAN server (like Ollama) that needs no API key."""
    try:
        host = (urlparse(base_url).hostname or "").lower()
    except Exception:
        return False
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"):
        return True
    if host.endswith(".local") or host.startswith(("192.168.", "10.")):
        return True
    if host.startswith("172."):
        parts = host.split(".")
        if len(parts) >= 2 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
            return True
    return False


def _convert_messages_for_anthropic(messages: list[dict]) -> list[dict]:
    """Convert OpenAI-style conversation history into Anthropic Messages API format.

    Handles:
    - Assistant messages with `tool_calls` → `tool_use` content blocks
    - Consecutive `role == 'tool'` results → merged into one `user` message of `tool_result` blocks
    """
    anthropic_messages: list[dict] = []
    for m in messages:
        role = m.get("role")
        if role == "tool":
            raw_content = m.get("content")
            text_content = (
                raw_content
                if isinstance(raw_content, str)
                else json.dumps(raw_content, ensure_ascii=False, default=str)
            )
            block = {
                "type": "tool_result",
                "tool_use_id": m.get("tool_call_id") or m.get("id", ""),
                "content": text_content,
            }
            if (
                anthropic_messages
                and anthropic_messages[-1]["role"] == "user"
                and isinstance(anthropic_messages[-1]["content"], list)
                and anthropic_messages[-1]["content"]
                and anthropic_messages[-1]["content"][0].get("type") == "tool_result"
            ):
                anthropic_messages[-1]["content"].append(block)
            else:
                anthropic_messages.append({"role": "user", "content": [block]})
        elif role == "assistant" and m.get("tool_calls"):
            blocks: list[dict[str, Any]] = []
            if m.get("content"):
                blocks.append({"type": "text", "text": str(m["content"])})
            for idx, tc in enumerate(m["tool_calls"]):
                fn = tc.get("function") or {}
                raw_args = fn.get("arguments", {})
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                    except json.JSONDecodeError:
                        parsed_args = {"_raw": raw_args}
                elif isinstance(raw_args, dict):
                    parsed_args = raw_args
                else:
                    parsed_args = {}
                blocks.append({
                    "type": "tool_use",
                    "id": tc.get("id") or f"toolu_{idx}",
                    "name": fn.get("name") or tc.get("name", ""),
                    "input": parsed_args if isinstance(parsed_args, dict) else {},
                })
            anthropic_messages.append({"role": "assistant", "content": blocks})
        else:
            anthropic_messages.append({
                "role": "assistant" if role == "assistant" else "user",
                "content": m.get("content") if m.get("content") is not None else "",
            })
    return anthropic_messages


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
        self._http_client: httpx.AsyncClient | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None

    def _get_http_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if (
            self._http_client is None
            or self._http_client.is_closed
            or self._http_loop is not loop
            or loop.is_closed()
        ):
            self._http_client = httpx.AsyncClient(
                timeout=self.timeout,
                verify=_SSL_CTX,
                limits=_LIMITS,
            )
            self._http_loop = loop
        return self._http_client

    async def aclose(self) -> None:
        if self._http_client and not self._http_client.is_closed:
            try:
                await self._http_client.aclose()
            except Exception:
                pass
        self._http_client = None

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        system: str | None = None,
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        max_retries: int | None = None,
    ) -> LLMResponse:
        if not self.api_key and not is_local_endpoint(self.base_url):
            raise LLMError(
                "Chưa có API Key cho dịch vụ AI — hãy vào trang 'Cài đặt' để dán API Key trước khi chạy.",
                "Missing LLM_API_KEY for remote LLM endpoint",
                status=401,
            )

        model = model or self.model
        max_tokens = max_tokens or config.llm_max_tokens
        temperature = temperature if temperature is not None else config.llm_temperature
        retries = MAX_RETRIES if max_retries is None else max(0, int(max_retries))

        if self.provider == "anthropic":
            resp = await self._anthropic_call(messages, tools, system, model, max_tokens, temperature, retries)
        else:
            resp = await self._openai_call(messages, tools, system, model, max_tokens, temperature, retries)
        try:
            from agent.health import mark_llm_ok
            mark_llm_ok()
        except Exception:
            pass
        return resp

    # ---- OpenAI-compatible ----
    async def _openai_call(self, messages, tools, system, model, max_tokens, temperature, retries: int) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": model,
            "messages": ([{"role": "system", "content": system}] if system else []) + messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = [{"type": "function", "function": t} for t in tools]
            payload["tool_choice"] = "auto"

        url = f"{self.base_url.rstrip('/')}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        data = await _post_with_retry(self._get_http_client(), url, headers, payload, self.timeout, retries)

        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        tool_calls = []
        for idx, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            args_raw = fn.get("arguments", {})
            try:
                args = json.loads(args_raw) if isinstance(args_raw, str) else (args_raw or {})
            except json.JSONDecodeError:
                args = {"_raw": args_raw}
            tool_calls.append({
                "id": tc.get("id") or f"call_{idx}",
                "name": fn.get("name", ""),
                "arguments": args,
            })

        usage = data.get("usage") or {}
        return LLMResponse(
            content=msg.get("content") or "",
            tool_calls=tool_calls,
            stop_reason=choice.get("finish_reason", "stop"),
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
        )

    # ---- Anthropic native ----
    async def _anthropic_call(self, messages, tools, system, model, max_tokens, temperature, retries: int) -> LLMResponse:
        anthropic_messages = _convert_messages_for_anthropic(messages)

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

        base = self.base_url.rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3]
        url = f"{base}/v1/messages"
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        data = await _post_with_retry(self._get_http_client(), url, headers, payload, self.timeout, retries)

        text_parts, tool_calls = [], []
        for idx, block in enumerate(data.get("content") or []):
            if block.get("type") == "text":
                text_parts.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                tool_calls.append({
                    "id": block.get("id") or f"toolu_{idx}",
                    "name": block.get("name", ""),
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

    async def chat_stream(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        system: str | None = None,
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ):
        """Stream assistant text deltas and final LLMResponse (including assembled tool_calls).

        Yields:
          - {"type": "delta", "text": str}
          - {"type": "response", "response": LLMResponse}
        """
        if not self.api_key and not is_local_endpoint(self.base_url):
            raise LLMError(
                "Chưa có API Key cho dịch vụ AI — hãy vào trang 'Cài đặt' để dán API Key trước khi chạy.",
                "Missing LLM_API_KEY for remote LLM endpoint",
                status=401,
            )

        eff_model = model or self.model
        eff_max_tokens = max_tokens or config.llm_max_tokens
        eff_temp = temperature if temperature is not None else config.llm_temperature

        gen = (
            self._anthropic_stream(messages, tools, system, eff_model, eff_max_tokens, eff_temp)
            if self.provider == "anthropic"
            else self._openai_stream(messages, tools, system, eff_model, eff_max_tokens, eff_temp)
        )
        async for item in gen:
            if item.get("type") == "response":
                try:
                    from agent.health import mark_llm_ok
                    mark_llm_ok()
                except Exception:
                    pass
            yield item

    async def _openai_stream(self, messages, tools, system, model, max_tokens, temperature):
        payload: dict[str, Any] = {
            "model": model,
            "messages": ([{"role": "system", "content": system}] if system else []) + messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": True,
        }
        if tools:
            payload["tools"] = [{"type": "function", "function": t} for t in tools]
            payload["tool_choice"] = "auto"

        url = f"{self.base_url.rstrip('/')}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        text_parts: list[str] = []
        tc_acc: dict[int, dict[str, Any]] = {}
        finish_reason = "stop"
        in_tok = 0
        out_tok = 0

        try:
            async with self._get_http_client().stream(
                "POST", url, headers=headers, json=payload, timeout=self.timeout
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    resp.raise_for_status()

                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/event-stream" not in ctype and "application/json" in ctype:
                    raw = await resp.aread()
                    data = json.loads(raw.decode("utf-8", errors="replace") or "{}")
                    choice = (data.get("choices") or [{}])[0]
                    msg = choice.get("message") or {}
                    content = msg.get("content") or ""
                    if content:
                        yield {"type": "delta", "text": content}
                    tcs = []
                    for idx, tc in enumerate(msg.get("tool_calls") or []):
                        fn = tc.get("function") or {}
                        ar = fn.get("arguments", {})
                        try:
                            parsed = json.loads(ar) if isinstance(ar, str) else (ar or {})
                        except json.JSONDecodeError:
                            parsed = {"_raw": ar}
                        tcs.append({"id": tc.get("id") or f"call_{idx}", "name": fn.get("name", ""), "arguments": parsed})
                    usage = data.get("usage") or {}
                    yield {
                        "type": "response",
                        "response": LLMResponse(
                            content=content,
                            tool_calls=tcs,
                            stop_reason=choice.get("finish_reason", "stop"),
                            input_tokens=usage.get("prompt_tokens", 0),
                            output_tokens=usage.get("completion_tokens", 0),
                        ),
                    }
                    return

                async for raw_line in resp.aiter_lines():
                    line = raw_line.strip()
                    if not line or line.startswith(":"):
                        continue
                    if line.startswith("data:"):
                        line = line[5:].strip()
                    if line == "[DONE]":
                        break
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    usage = chunk.get("usage")
                    if isinstance(usage, dict):
                        in_tok = int(usage.get("prompt_tokens") or in_tok)
                        out_tok = int(usage.get("completion_tokens") or out_tok)
                    choices = chunk.get("choices")
                    if not choices:
                        continue
                    c0 = choices[0] or {}
                    if c0.get("finish_reason"):
                        finish_reason = c0["finish_reason"]
                    delta = c0.get("delta") or {}
                    piece = delta.get("content")
                    if piece:
                        text_parts.append(piece)
                        yield {"type": "delta", "text": piece}
                    for pos, tc in enumerate(delta.get("tool_calls") or []):
                        idx = int(tc.get("index", pos))
                        entry = tc_acc.setdefault(idx, {"id": "", "name": "", "args": []})
                        if tc.get("id"):
                            entry["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            entry["name"] += fn["name"]
                        if fn.get("arguments"):
                            entry["args"].append(fn["arguments"])
        except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.NetworkError) as exc:
            raise translate_llm_error(exc) from exc

        tool_calls: list[dict] = []
        for idx in sorted(tc_acc):
            entry = tc_acc[idx]
            raw_args = "".join(entry["args"]).strip()
            if not raw_args:
                parsed_args: Any = {}
            else:
                try:
                    parsed_args = json.loads(raw_args)
                except json.JSONDecodeError:
                    parsed_args = {"_raw": raw_args}
            tool_calls.append({
                "id": entry["id"] or f"call_{idx}",
                "name": entry["name"],
                "arguments": parsed_args if isinstance(parsed_args, dict) else {"_raw": parsed_args},
            })

        full_text = "".join(text_parts)
        if in_tok == 0 and out_tok == 0 and (full_text or tool_calls):
            out_tok = max(1, len(full_text) // 4)

        yield {
            "type": "response",
            "response": LLMResponse(
                content=full_text,
                tool_calls=tool_calls,
                stop_reason=finish_reason,
                input_tokens=in_tok,
                output_tokens=out_tok,
            ),
        }

    async def _anthropic_stream(self, messages, tools, system, model, max_tokens, temperature):
        anthropic_messages = _convert_messages_for_anthropic(messages)
        payload: dict[str, Any] = {
            "model": model,
            "messages": anthropic_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": True,
        }
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = [
                {"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                for t in tools
            ]

        base = self.base_url.rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3]
        url = f"{base}/v1/messages"
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }

        text_parts: list[str] = []
        tc_acc: dict[int, dict[str, Any]] = {}
        stop_reason = "end_turn"
        in_tok = 0
        out_tok = 0

        try:
            async with self._get_http_client().stream(
                "POST", url, headers=headers, json=payload, timeout=self.timeout
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    resp.raise_for_status()

                async for raw_line in resp.aiter_lines():
                    line = raw_line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        evt = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    etype = evt.get("type")
                    if etype == "message_start":
                        usage = (evt.get("message") or {}).get("usage") or {}
                        in_tok = int(usage.get("input_tokens") or in_tok)
                    elif etype == "content_block_start":
                        idx = int(evt.get("index", 0))
                        cb = evt.get("content_block") or {}
                        if cb.get("type") == "tool_use":
                            tc_acc[idx] = {
                                "id": cb.get("id") or f"toolu_{idx}",
                                "name": cb.get("name") or "",
                                "args": [],
                                "initial": cb.get("input") if isinstance(cb.get("input"), dict) else None,
                            }
                    elif etype == "content_block_delta":
                        idx = int(evt.get("index", 0))
                        delta = evt.get("delta") or {}
                        dtype = delta.get("type")
                        if dtype == "text_delta" and delta.get("text"):
                            text_parts.append(delta["text"])
                            yield {"type": "delta", "text": delta["text"]}
                        elif dtype == "input_json_delta" and idx in tc_acc:
                            tc_acc[idx]["args"].append(delta.get("partial_json") or "")
                    elif etype == "message_delta":
                        md = evt.get("delta") or {}
                        if md.get("stop_reason"):
                            stop_reason = md["stop_reason"]
                        usage = evt.get("usage") or {}
                        out_tok = int(usage.get("output_tokens") or out_tok)
                    elif etype == "error":
                        err_obj = evt.get("error") or {}
                        raise LLMError(
                            "Dịch vụ AI trả về lỗi trong luồng phản hồi.",
                            str(err_obj.get("message") or err_obj),
                        )
        except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.NetworkError) as exc:
            raise translate_llm_error(exc) from exc

        tool_calls = []
        for idx in sorted(tc_acc):
            entry = tc_acc[idx]
            raw_args = "".join(entry["args"]).strip()
            if raw_args:
                try:
                    parsed = json.loads(raw_args)
                except json.JSONDecodeError:
                    parsed = {"_raw": raw_args}
            else:
                parsed = entry["initial"] or {}
            tool_calls.append({
                "id": entry["id"],
                "name": entry["name"],
                "arguments": parsed if isinstance(parsed, dict) else {},
            })

        yield {
            "type": "response",
            "response": LLMResponse(
                content="".join(text_parts),
                tool_calls=tool_calls,
                stop_reason=stop_reason,
                input_tokens=in_tok,
                output_tokens=out_tok,
            ),
        }

    async def analyze_image_b64(
        self,
        content_b64: str,
        mime_type: str = "image/png",
        prompt: str = (
            "Đọc kỹ hình ảnh này (OCR) và trích xuất đầy đủ mọi chữ viết, con số, bảng biểu "
            "cùng mô tả ngắn gọn nội dung chính bằng tiếng Việt rõ ràng."
        ),
    ) -> LLMResponse:
        """Use the configured 3rd-party Multimodal Vision API to OCR/describe an image on the Server."""
        clean_b64 = (content_b64 or "").strip()
        clean_mime = (mime_type or "image/png").strip()
        if self.provider == "anthropic":
            blocks: list[dict[str, Any]] = [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": clean_mime, "data": clean_b64},
                },
                {"type": "text", "text": prompt},
            ]
        else:
            blocks = [
                {"type": "text", "text": prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{clean_mime};base64,{clean_b64}"},
                },
            ]
        return await self.chat(
            messages=[{"role": "user", "content": blocks}],
            max_retries=1,
        )


async def _post_with_retry(
    client: httpx.AsyncClient,
    url: str,
    headers: dict,
    payload: dict,
    timeout: float,
    max_retries: int = MAX_RETRIES,
) -> dict:
    last_error: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = await client.post(url, headers=headers, json=payload, timeout=timeout)
            if resp.status_code in RETRY_STATUSES and attempt < max_retries:
                delay = min(2 ** attempt, 8)
                log.warning("LLM %s returned %s, retrying in %ss (attempt %s/%s)",
                            url, resp.status_code, delay, attempt + 1, max_retries)
                await asyncio.sleep(delay)
                continue
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPStatusError as e:
            if e.response.status_code in RETRY_STATUSES and attempt < max_retries:
                last_error = e
                await asyncio.sleep(min(2 ** attempt, 8))
                continue
            raise translate_llm_error(e) from e
        except (httpx.TimeoutException, httpx.NetworkError) as e:
            last_error = e
            if attempt < max_retries:
                await asyncio.sleep(min(2 ** attempt, 8))
                continue
            raise translate_llm_error(e) from e
    raise LLMError(
        "Dịch vụ AI không phản hồi sau nhiều lần thử.",
        f"Exhausted retries: {last_error}",
    )


_client: LLMClient | None = None


def reset_client() -> None:
    global _client
    _client = None


def get_llm() -> LLMClient:
    global _client
    if _client is None:
        _client = LLMClient()
    return _client
