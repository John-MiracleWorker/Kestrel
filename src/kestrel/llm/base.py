"""Clean provider-agnostic LLM interfaces with streaming support for Kestrel v2."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

TokenCallback = Callable[[str], None]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ChatMessage:
    role: str  # system | user | assistant | tool
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class LLMResponse:
    content: str
    model: str
    provider: str
    tool_calls: tuple[ToolCall, ...] = ()
    usage: Usage = field(default_factory=Usage)
    latency_ms: float = 0.0
    finish_reason: str = "stop"


class ProviderError(RuntimeError):
    """Raised when an LLM HTTP call fails or returns an invalid payload."""


class LLMProvider(ABC):
    """Minimal LLM provider interface supporting both sync generate() and streaming."""

    @abstractmethod
    def generate(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4096,
    ) -> LLMResponse:
        raise NotImplementedError

    def generate_stream(
        self,
        messages: list[ChatMessage],
        *,
        on_token: TokenCallback | None = None,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4096,
    ) -> LLMResponse:
        """Stream tokens to on_token when supported; default falls back cleanly to generate()."""
        resp = self.generate(messages, tools=tools, temperature=temperature, max_tokens=max_tokens)
        if on_token is not None and resp.content and not resp.tool_calls:
            for chunk in _chunk_text(resp.content, 24):
                on_token(chunk)
        return resp


def _chunk_text(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]
