"""ToolRegistry with exact-call approval gates and secret redaction."""

from __future__ import annotations

from typing import Any

from ..config import ApprovalMode
from ..security import redact_text
from ..state import StateStore, canonical_args_hash
from .base import ApprovalCallback, RiskLevel, Tool, ToolContext, ToolResult


class ToolRegistry:
    """Central execution boundary enforcing approvals and output redaction."""

    def __init__(
        self,
        *,
        state: StateStore | None = None,
        approval_mode: ApprovalMode = "ask",
    ) -> None:
        self._tools: dict[str, Tool] = {}
        self.state = state
        self.approval_mode = approval_mode

    def register(self, tool: Tool) -> None:
        self._tools[tool.spec.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def schemas(self) -> list[dict[str, Any]]:
        return [t.spec.to_llm_schema() for t in self._tools.values()]

    def names(self) -> list[str]:
        return sorted(self._tools)

    def execute(
        self,
        name: str,
        args: dict[str, Any],
        ctx: ToolContext,
        *,
        approval_callback: ApprovalCallback | None = None,
        approved_hashes: frozenset[str] = frozenset(),
    ) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(tool_name=name, ok=False, output="", error=f"unknown_tool:{name}")

        risk = tool.spec.risk
        if self._requires_approval(risk, ctx):
            call_hash = canonical_args_hash(name, args)
            if call_hash not in approved_hashes:
                if approval_callback is not None:
                    granted = approval_callback(name, args, risk)
                    if not granted:
                        return ToolResult(
                            tool_name=name,
                            ok=False,
                            output="",
                            error="approval_denied",
                        )
                else:
                    approval_id: str | None = None
                    if self.state is not None:
                        req = self.state.create_approval(
                            run_id=ctx.run_id,
                            tool_name=name,
                            args=args,
                            risk_level=risk.value,
                            reason=f"Exact-call approval required for {name} ({risk.value})",
                        )
                        approval_id = req.approval_id
                    return ToolResult(
                        tool_name=name,
                        ok=False,
                        output=f"Approval required before executing {name} (risk={risk.value}).",
                        error="approval_required",
                        approval_id=approval_id,
                        metadata={"args_sha256": call_hash},
                    )

        try:
            res = tool.run(args, ctx)
        except Exception as exc:
            return ToolResult(
                tool_name=name,
                ok=False,
                output="",
                error=redact_text(f"{type(exc).__name__}: {exc}"),
            )

        return ToolResult(
            tool_name=res.tool_name,
            ok=res.ok,
            output=redact_text(res.output),
            error=redact_text(res.error) if res.error else None,
            approval_id=res.approval_id,
            metadata=res.metadata,
        )

    def _requires_approval(self, risk: RiskLevel, ctx: ToolContext) -> bool:
        if risk == RiskLevel.POLICY:
            return True  # Policy mutations ALWAYS require explicit approval
        if risk == RiskLevel.READ:
            return False
        if self.approval_mode == "trust_all":
            return False
        if risk == RiskLevel.WRITE and ctx.allow_writes_without_prompt:
            return False  # Isolated git worktree writes are safe and reviewed as a diff before applying!
        return True
