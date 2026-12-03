"""Provider factory mapping ModelSpec -> LLMProvider."""

from __future__ import annotations

from ..config import ModelSpec
from .anthropic import AnthropicProvider
from .base import LLMProvider
from .gemini import GeminiProvider
from .mock import MockLLMProvider
from .openai_compat import OpenAICompatProvider


def build_provider(spec: ModelSpec) -> LLMProvider:
    if spec.provider == "mock":
        return MockLLMProvider(model=spec.model)
    if spec.provider in {"openai", "openai_compat"}:
        return OpenAICompatProvider(spec)
    if spec.provider == "anthropic":
        return AnthropicProvider(spec)
    if spec.provider == "gemini":
        return GeminiProvider(spec)
    raise ValueError(f"Unsupported provider: {spec.provider}")
