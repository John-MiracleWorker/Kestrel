"""Bounded shell/test execution tool with optional Docker/Podman networkless containment."""

from __future__ import annotations

import shutil
import subprocess
from typing import Any

from .base import RiskLevel, Tool, ToolContext, ToolResult, ToolSpec

_MAX_OUTPUT_CHARS = 16_000


class ShellRunTool(Tool):
    spec = ToolSpec(
        name="shell.run",
        description="Run a shell command (such as pytest or ruff) inside the workspace.",
        risk=RiskLevel.EXEC,
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout_seconds": {"type": "integer"},
            },
            "required": ["command"],
        },
    )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if not ctx.allow_shell:
            return ToolResult(self.spec.name, False, "", error="shell_disabled_by_config")
        command = str(args["command"]).strip()
        if not command:
            return ToolResult(self.spec.name, False, "", error="empty_command")
        timeout = min(ctx.command_timeout_seconds, max(1, int(args.get("timeout_seconds", ctx.command_timeout_seconds))))

        try:
            if ctx.use_container_sandbox:
                engine = shutil.which("docker") or shutil.which("podman")
                if not engine:
                    return ToolResult(
                        self.spec.name,
                        False,
                        "",
                        error="container_sandbox_enabled_but_no_docker_or_podman_found",
                    )
                proc = subprocess.run(
                    [
                        engine,
                        "run",
                        "--rm",
                        "--network=none",
                        "-v",
                        f"{ctx.workspace.resolve()}:/workspace",
                        "-w",
                        "/workspace",
                        ctx.container_image,
                        "sh",
                        "-lc",
                        command,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            else:
                proc = subprocess.run(
                    ["sh", "-lc", command],
                    cwd=ctx.workspace,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
        except subprocess.TimeoutExpired:
            return ToolResult(self.spec.name, False, "", error=f"command_timeout_after_{timeout}s")

        combined = (proc.stdout + ("\n" + proc.stderr if proc.stderr else "")).strip()
        if len(combined) > _MAX_OUTPUT_CHARS:
            combined = combined[:_MAX_OUTPUT_CHARS] + "\n... [output truncated]"
        return ToolResult(
            tool_name=self.spec.name,
            ok=(proc.returncode == 0),
            output=combined or f"(exit code {proc.returncode})",
            error=None if proc.returncode == 0 else f"exit_code:{proc.returncode}",
            metadata={"returncode": proc.returncode, "command": command},
        )
