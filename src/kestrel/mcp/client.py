"""Lean JSON-RPC 2.0 stdio MCP client adapting external MCP tools into Kestrel's ToolRegistry."""

from __future__ import annotations

import json
import os
import subprocess
from threading import RLock
from typing import Any

from ..config import MCPServerSpec
from ..tools.base import RiskLevel, Tool, ToolContext, ToolResult, ToolSpec


class MCPClientError(RuntimeError):
    """Raised when a stdio MCP server fails to start or returns an error."""


class MCPStdioClient:
    """Minimal, dependency-free JSON-RPC 2.0 stdio client for MCP tool servers."""

    def __init__(self, spec: MCPServerSpec, *, timeout: float = 15.0) -> None:
        self.spec = spec
        self.timeout = timeout
        self._proc: subprocess.Popen[str] | None = None
        self._lock = RLock()
        self._next_id = 1

    def start(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            env = {**os.environ, **self.spec.env}
            self._proc = subprocess.Popen(
                [self.spec.command, *self.spec.args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=env,
            )
            self._rpc(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "kestrel", "version": "2.0.0a1"},
                },
            )
            self._notify("notifications/initialized", {})

    def list_tools(self) -> list[dict[str, Any]]:
        self.start()
        result = self._rpc("tools/list", {})
        tools = result.get("tools", []) if isinstance(result, dict) else []
        return [t for t in tools if isinstance(t, dict) and t.get("name")]

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        self.start()
        result = self._rpc("tools/call", {"name": tool_name, "arguments": arguments})
        is_error = bool(result.get("isError", False)) if isinstance(result, dict) else False
        content = result.get("content", []) if isinstance(result, dict) else []
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            else:
                parts.append(json.dumps(item))
        text = "\n".join(parts) if parts else json.dumps(result)
        return (not is_error), text

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        frame = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n"
        self._proc.stdin.write(frame)
        self._proc.stdin.flush()

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            req_id = self._next_id
            self._next_id += 1
            frame = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n"
            self._proc.stdin.write(frame)
            self._proc.stdin.flush()
            while True:
                line = self._proc.stdout.readline()
                if not line:
                    err = self._proc.stderr.read() if self._proc.stderr else ""
                    raise MCPClientError(f"MCP server '{self.spec.name}' exited unexpectedly: {err[:300]}")
                line = line.strip()
                if not line:
                    continue
                msg = json.loads(line)
                if msg.get("id") != req_id:
                    continue
                if "error" in msg:
                    raise MCPClientError(f"MCP RPC error ({method}): {msg['error']}")
                res = msg.get("result", {})
                return res if isinstance(res, dict) else {"value": res}

    def close(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            if proc is None:
                return
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                proc.kill()


class MCPToolAdapter(Tool):
    """Wraps a discovered MCP tool as a first-class Kestrel Tool (approval-gated by default!)."""

    def __init__(self, client: MCPStdioClient, raw_tool: dict[str, Any]) -> None:
        self._client = client
        self._remote_name = str(raw_tool["name"])
        self.spec = ToolSpec(
            name=f"mcp.{client.spec.name}.{self._remote_name}",
            description=str(raw_tool.get("description") or f"MCP tool {self._remote_name}"),
            risk=RiskLevel.READ if client.spec.read_only else RiskLevel.EXEC,
            parameters=dict(raw_tool.get("inputSchema") or {"type": "object", "properties": {}}),
        )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            ok, output = self._client.call_tool(self._remote_name, args)
            return ToolResult(self.spec.name, ok, output, error=None if ok else "mcp_tool_error")
        except Exception as exc:
            return ToolResult(self.spec.name, False, "", error=f"mcp_error: {exc}")


class MCPManager:
    """Manages enabled stdio MCP servers and adapts their tools cleanly."""

    def __init__(self, specs: tuple[MCPServerSpec, ...] = ()) -> None:
        self._clients: dict[str, MCPStdioClient] = {}
        for spec in specs:
            if spec.enabled:
                self._clients[spec.name] = MCPStdioClient(spec)

    def discover_tools(self) -> list[Tool]:
        adapted: list[Tool] = []
        for client in self._clients.values():
            try:
                for raw in client.list_tools():
                    adapted.append(MCPToolAdapter(client, raw))
            except Exception:
                continue
        return adapted

    def close(self) -> None:
        for client in self._clients.values():
            client.close()
