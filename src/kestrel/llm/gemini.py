"""Google Gemini REST API httpx adapter."""

from __future__ import annotations

import time
from typing import Any

import httpx

from ..config import ModelSpec
from .base import ChatMessage, LLMProvider, LLMResponse, ProviderError, ToolCall, Usage


class GeminiProvider(LLMProvider):
    def __init__(self, spec: ModelSpec, *, timeout: float = 60.0) -> None:
        self.spec = spec
        self.base_url = (spec.base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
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
                f"Missing API key environment variable {self.spec.api_key_env or 'GEMINI_API_KEY'}"
            )
        system_parts = [m.content for m in messages if m.role == "system"]
        contents: list[dict[str, Any]] = []
        for m in messages:
            if m.role == "system":
                continue
            if m.role == "tool":
                contents.append(
                    {
                        "role": "user",
                        "parts": [
                            {
                                "functionResponse": {
                                    "name": (m.name or "tool").replace(".", "__"),
                                    "response": {"output": m.content},
                                }
                            }
                        ],
                    }
                )
            elif m.tool_calls:
                parts: list[dict[str, Any]] = []
                if m.content:
                    parts.append({"text": m.content})
                for tc in m.tool_calls:
                    parts.append(
                        {"functionCall": {"name": tc.name.replace(".", "__"), "args": tc.arguments}}
                    )
                contents.append({"role": "model", "parts": parts})
            else:
                role = "model" if m.role == "assistant" else "user"
                contents.append({"role": role, "parts": [{"text": m.content}]})

        wire_to_real = {t["name"].replace(".", "__"): t["name"] for t in (tools or [])}
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens},
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        if tools and self.spec.supports_tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t["name"].replace(".", "__"),
                            "description": t.get("description", ""),
                            "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                        }
                        for t in tools
                    ]
                }
            ]

        t0 = time.perf_counter()
        try:
            resp = httpx.post(
                f"{self.base_url}/models/{self.spec.model}:generateContent",
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json=payload,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            body = resp.json()
        except Exception as exc:
            raise ProviderError(f"Gemini call failed: {exc}") from exc

        latency_ms = (time.perf_counter() - t0) * 1000.0
        cand = (body.get("candidates") or [{}])[0]
        parts = cand.get("content", {}).get("parts", [])
        texts: list[str] = []
        calls: list[ToolCall] = []
        for idx, part in enumerate(parts):
            if "text" in part:
                texts.append(str(part["text"]))
            elif "functionCall" in part:
                fc = part["functionCall"]
                wname = str(fc.get("name", ""))
                calls.append(
                    ToolCall(
                        id=f"gemini_call_{idx}",
                        name=wire_to_real.get(wname, wname.replace("__", ".")),
                        arguments=dict(fc.get("args") or {}),
                    )
                )
        usage_meta = body.get("usageMetadata") or {}
        return LLMResponse(
            content="\n".join(texts).strip(),
            model=self.spec.model,
            provider="gemini",
            tool_calls=tuple(calls),
            usage=Usage(
                input_tokens=int(usage_meta.get("promptTokenCount", 0)),
                output_tokens=int(usage_meta.get("candidatesTokenCount", 0)),
            ),
            latency_ms=round(latency_ms, 2),
            finish_reason=str(cand.get("finishReason") or "STOP").lower(),
        )
