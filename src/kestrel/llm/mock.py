"""Deterministic mock LLM provider for offline tests, CLI demos, and zero-key onboarding."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from .base import ChatMessage, LLMProvider, LLMResponse, ToolCall, Usage

ScriptStep = LLMResponse | Callable[[list[ChatMessage], list[dict[str, Any]] | None], LLMResponse]


class MockLLMProvider(LLMProvider):
    """Deterministic provider supporting both scripted sequences and heuristic fallback."""

    def __init__(
        self,
        *,
        model: str = "kestrel-mock",
        script: Iterable[ScriptStep] | None = None,
    ) -> None:
        self.model = model
        self._script: list[ScriptStep] = list(script or ())
        self._cursor = 0
        self.calls: list[list[ChatMessage]] = []

    def generate(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4096,
    ) -> LLMResponse:
        self.calls.append(list(messages))
        if self._cursor < len(self._script):
            step = self._script[self._cursor]
            self._cursor += 1
            if callable(step):
                return step(messages, tools)
            return step

        last_user = next((m.content for m in reversed(messages) if m.role == "user"), "")
        system_text = "\n".join(m.content for m in messages if m.role == "system")
        tool_results = [m.content for m in messages if m.role == "tool"]

        # Role-aware deterministic mock responses so missions/reviews work out of the box
        if "INDEPENDENT REVIEWER" in system_text:
            return LLMResponse(
                content=(
                    "VERDICT: APPROVE\n"
                    "Summary: Changes are scoped to the objective, tests passed, and no unsafe host mutations were detected."
                ),
                model=self.model,
                provider="mock",
                usage=Usage(input_tokens=180, output_tokens=36),
                latency_ms=2.0,
            )

        if "MISSION PLANNER" in system_text:
            return LLMResponse(
                content=(
                    "1. Inspect the relevant repository files and run the baseline test command.\n"
                    "2. Apply the minimal targeted fix inside the isolated git worktree.\n"
                    "3. Re-run tests to verify the fix and inspect the diff."
                ),
                model=self.model,
                provider="mock",
                usage=Usage(input_tokens=150, output_tokens=45),
                latency_ms=2.0,
            )

        if tool_results:
            return LLMResponse(
                content=f"[Demo mode] Completed tool step. Latest tool output:\n{tool_results[-1][:400]}",
                model=self.model,
                provider="mock",
                usage=Usage(input_tokens=140, output_tokens=40),
                latency_ms=1.5,
            )

        if "Triggered Verified Playbooks" in system_text:
            return LLMResponse(
                content=(
                    f"[Demo mode] Received: {last_user[:160]}\n"
                    "Active verified Playbook context was loaded and applied."
                ),
                model=self.model,
                provider="mock",
                usage=Usage(input_tokens=120, output_tokens=32),
                latency_ms=1.5,
            )

        return LLMResponse(
            content=(
                f"[Demo mode — no live API key configured] I received: '{last_user[:160]}'. "
                "Configure OPENAI_API_KEY, ANTHROPIC_API_KEY, GEMINI_API_KEY, or a local Ollama/LM Studio endpoint in ~/.kestrel/config.toml to connect a live model."
            ),
            model=self.model,
            provider="mock",
            usage=Usage(input_tokens=90, output_tokens=45),
            latency_ms=1.0,
        )


def make_tool_call_response(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    call_id: str = "call_1",
    thought: str = "",
    model: str = "kestrel-mock",
) -> LLMResponse:
    return LLMResponse(
        content=thought,
        model=model,
        provider="mock",
        tool_calls=(ToolCall(id=call_id, name=tool_name, arguments=arguments),),
        usage=Usage(input_tokens=100, output_tokens=30),
        latency_ms=1.5,
        finish_reason="tool_calls",
    )
