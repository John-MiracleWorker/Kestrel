"""Anthropic Messages API httpx adapter."""

from __future__ import annotations

import time
from typing import Any

import httpx

from ..config import ModelSpec
from .base import ChatMessage, LLMProvider, LLMResponse, ProviderError, ToolCall, Usage


class AnthropicProvider(LLMProvider):
    def __init__(self, spec: ModelSpec, *, timeout: float = 60.0) -> None:
        self.spec = spec
        self.base_url = (spec.base_url or "https://api.anthropic.com").rstrip("/")
        self.timeout = timeout

    def generate(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4096,
    ) -> LLMResponse:
        api_key = self.spec.api_key()
        if not api_key:
            raise ProviderError(
                f"Missing API key environment variable {self.spec.api_key_env or 'ANTHROPIC_API_KEY'}"
            )
        system_parts = [m.content for m in messages if m.role == "system"]
        encoded_msgs: list[dict[str, Any]] = []
        for m in messages:
            if m.role == "system":
                continue
            if m.role == "tool":
                encoded_msgs.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": m.tool_call_id or "call_0",
                                "content": m.content,
                            }
                        ],
                    }
                )
            elif m.tool_calls:
                blocks: list[dict[str, Any]] = []
                if m.content:
                    blocks.append({"type": "text", "text": m.content})
                for tc in m.tool_calls:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": tc.id,
                            "name": tc.name.replace(".", "__"),
                            "input": tc.arguments,
                        }
                    )
                encoded_msgs.append({"role": "assistant", "content": blocks})
            else:
                encoded_msgs.append({"role": m.role, "content": m.content})

        wire_to_real = {t["name"].replace(".", "__"): t["name"] for t in (tools or [])}
        payload: dict[str, Any] = {
            "model": self.spec.model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": encoded_msgs,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        if tools and self.spec.supports_tools:
            payload["tools"] = [
                {
                    "name": t["name"].replace(".", "__"),
                    "description": t.get("description", ""),
                    "input_schema": t.get("parameters", {"type": "object", "properties": {}}),
                }
                for t in tools
            ]

        t0 = time.perf_counter()
        try:
            resp = httpx.post(
                f"{self.base_url}/v1/messages",
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json=payload,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            body = resp.json()
        except Exception as exc:
            raise ProviderError(f"Anthropic call failed: {exc}") from exc

        latency_ms = (time.perf_counter() - t0) * 1000.0
        texts: list[str] = []
        calls: list[ToolCall] = []
        for block in body.get("content", []):
            btype = block.get("type")
            if btype == "text":
                texts.append(str(block.get("text", "")))
            elif btype == "tool_use":
                wname = str(block.get("name", ""))
                calls.append(
                    ToolCall(
                        id=str(block.get("id", "call_0")),
                        name=wire_to_real.get(wname, wname.replace("__", ".")),
                        arguments=dict(block.get("input") or {}),
                    )
                )
        raw_usage = body.get("usage") or {}
        return LLMResponse(
            content="\n".join(texts).strip(),
            model=str(body.get("model") or self.spec.model),
            provider="anthropic",
            tool_calls=tuple(calls),
            usage=Usage(
                input_tokens=int(raw_usage.get("input_tokens", 0)),
                output_tokens=int(raw_usage.get("output_tokens", 0)),
            ),
            latency_ms=round(latency_ms, 2),
            finish_reason=str(body.get("stop_reason") or "stop"),
        )
