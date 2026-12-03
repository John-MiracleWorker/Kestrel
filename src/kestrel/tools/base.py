"""Core Tool interfaces and risk levels for Kestrel v2."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class RiskLevel(StrEnum):
    READ = "read"
    WRITE = "write"
    EXEC = "exec"
    POLICY = "policy"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    risk: RiskLevel
    parameters: dict[str, Any]

    def to_llm_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }


@dataclass(frozen=True)
class ToolContext:
    workspace: Path
    run_id: str
    project_id: str | None = None
    allow_writes_without_prompt: bool = False  # True inside isolated git worktree!
    allow_shell: bool = True
    use_container_sandbox: bool = False
    container_image: str = "python:3.12-slim"
    command_timeout_seconds: int = 120


@dataclass(frozen=True)
class ToolResult:
    tool_name: str
    ok: bool
    output: str
    error: str | None = None
    approval_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


ApprovalCallback = Callable[[str, dict[str, Any], RiskLevel], bool]


class Tool(ABC):
    spec: ToolSpec

    @abstractmethod
    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raise NotImplementedError
