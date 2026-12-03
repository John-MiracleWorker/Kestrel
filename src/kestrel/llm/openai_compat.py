"""OpenAI & OpenAI-compatible (Ollama, LM Studio, OpenRouter, vLLM) HTTP adapter + model discovery."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx

from ..config import ModelSpec
from .base import ChatMessage, LLMProvider, LLMResponse, ProviderError, ToolCall, Usage


class OpenAICompatProvider(LLMProvider):
    """Single clean httpx adapter covering OpenAI, Ollama, LM Studio, OpenRouter, and vLLM."""

    def __init__(self, spec: ModelSpec, *, timeout: float = 60.0, max_retries: int = 2) -> None:
        self.spec = spec
        self.base_url = (spec.base_url or "https://api.openai.com/v1").rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries

    def generate(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4096,
    ) -> LLMResponse:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        api_key = self.spec.api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        elif not self.spec.local and self.spec.provider == "openai":
            raise ProviderError(
                f"Missing API key environment variable {self.spec.api_key_env or 'OPENAI_API_KEY'}"
            )

        payload: dict[str, Any] = {
            "model": self.spec.model,
            "messages": [_encode_message(m) for m in messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if tools and self.spec.supports_tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": _wire_tool_name(t["name"]),
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                    },
                }
                for t in tools
            ]
        wire_to_real = {_wire_tool_name(t["name"]): t["name"] for t in (tools or [])}

        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            t0 = time.perf_counter()
            try:
                resp = httpx.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                    timeout=self.timeout,
                )
                if resp.status_code in {429, 500, 502, 503, 504} and attempt < self.max_retries:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                resp.raise_for_status()
                body = resp.json()
                latency_ms = (time.perf_counter() - t0) * 1000.0
                return _parse_response(body, self.spec, wire_to_real, latency_ms)
            except Exception as exc:
                last_err = exc
                if attempt < self.max_retries:
                    time.sleep(0.5 * (attempt + 1))
        raise ProviderError(f"OpenAI-compatible call failed ({self.base_url}): {last_err}") from last_err


def discover_models(
    base_url: str,
    *,
    api_key: str | None = None,
    timeout: float = 5.0,
) -> list[str]:
    """Discover available models from any OpenAI-compatible or Ollama /v1/models endpoint."""
    url = base_url.rstrip("/")
    if not url.endswith("/v1"):
        url = f"{url}/v1"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    resp = httpx.get(f"{url}/models", headers=headers, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    items = data.get("data", []) if isinstance(data, dict) else []
    return sorted({str(item["id"]) for item in items if isinstance(item, dict) and item.get("id")})


def _wire_tool_name(name: str) -> str:
    return name.replace(".", "__")


def _encode_message(msg: ChatMessage) -> dict[str, Any]:
    if msg.role == "tool":
        return {
            "role": "tool",
            "tool_call_id": msg.tool_call_id or "call_0",
            "content": msg.content,
        }
    out: dict[str, Any] = {"role": msg.role, "content": msg.content}
    if msg.tool_calls:
        out["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": _wire_tool_name(tc.name),
                    "arguments": json.dumps(tc.arguments),
                },
            }
            for tc in msg.tool_calls
        ]
    return out


def _parse_response(
    body: dict[str, Any],
    spec: ModelSpec,
    wire_to_real: dict[str, str],
    latency_ms: float,
) -> LLMResponse:
    choice = body["choices"][0]
    message = choice.get("message", {})
    raw_calls = message.get("tool_calls") or []
    tool_calls: list[ToolCall] = []
    for idx, raw in enumerate(raw_calls):
        fn = raw.get("function", {})
        wire_name = str(fn.get("name", ""))
        real_name = wire_to_real.get(wire_name, wire_name.replace("__", "."))
        raw_args = fn.get("arguments", "{}")
        args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args or {})
        tool_calls.append(
            ToolCall(id=str(raw.get("id", f"call_{idx}")), name=real_name, arguments=args)
        )
    raw_usage = body.get("usage") or {}
    return LLMResponse(
        content=str(message.get("content") or ""),
        model=str(body.get("model") or spec.model),
        provider=spec.provider,
        tool_calls=tuple(tool_calls),
        usage=Usage(
            input_tokens=int(raw_usage.get("prompt_tokens", 0)),
            output_tokens=int(raw_usage.get("completion_tokens", 0)),
        ),
        latency_ms=round(latency_ms, 2),
        finish_reason=str(choice.get("finish_reason") or "stop"),
    )
