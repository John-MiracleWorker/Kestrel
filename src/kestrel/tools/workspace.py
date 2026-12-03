"""Safe workspace file and structural repository tools."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..repo import RepoMap
from .base import RiskLevel, Tool, ToolContext, ToolResult, ToolSpec

_MAX_READ_CHARS = 32_000


def _resolve_in_workspace(workspace: Path, raw_path: str) -> Path:
    root = workspace.resolve()
    target = (root / raw_path).resolve()
    if target != root and root not in target.parents:
        raise ValueError(f"Path escapes workspace root: {raw_path}")
    return target


class FileReadTool(Tool):
    spec = ToolSpec(
        name="file.read",
        description="Read a text file inside the workspace (optional start_line/end_line).",
        risk=RiskLevel.READ,
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "start_line": {"type": "integer"},
                "end_line": {"type": "integer"},
            },
            "required": ["path"],
        },
    )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        target = _resolve_in_workspace(ctx.workspace, str(args["path"]))
        if not target.is_file():
            return ToolResult(self.spec.name, False, "", error=f"File not found: {args['path']}")
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, int(args.get("start_line", 1)))
        end = min(len(lines), int(args.get("end_line", len(lines))))
        snippet = "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))
        if len(snippet) > _MAX_READ_CHARS:
            snippet = snippet[:_MAX_READ_CHARS] + "\n... [truncated]"
        return ToolResult(self.spec.name, True, snippet, metadata={"path": str(args["path"]), "lines": len(lines)})


class FileWriteTool(Tool):
    spec = ToolSpec(
        name="file.write",
        description="Create or overwrite a file inside the workspace.",
        risk=RiskLevel.WRITE,
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        target = _resolve_in_workspace(ctx.workspace, str(args["path"]))
        target.parent.mkdir(parents=True, exist_ok=True)
        content = str(args["content"])
        target.write_text(content, encoding="utf-8")
        return ToolResult(self.spec.name, True, f"Wrote {len(content)} bytes to {args['path']}")


class FilePatchTool(Tool):
    spec = ToolSpec(
        name="file.patch",
        description="Replace an exact text snippet inside a workspace file.",
        risk=RiskLevel.WRITE,
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
            },
            "required": ["path", "old_text", "new_text"],
        },
    )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        target = _resolve_in_workspace(ctx.workspace, str(args["path"]))
        if not target.is_file():
            return ToolResult(self.spec.name, False, "", error=f"File not found: {args['path']}")
        original = target.read_text(encoding="utf-8")
        old_text = str(args["old_text"])
        new_text = str(args["new_text"])
        count = original.count(old_text)
        if count == 0:
            return ToolResult(self.spec.name, False, "", error="old_text not found in file")
        if count > 1:
            return ToolResult(self.spec.name, False, "", error=f"old_text matched {count} times; provide more context")
        target.write_text(original.replace(old_text, new_text, 1), encoding="utf-8")
        return ToolResult(self.spec.name, True, f"Patched {args['path']}")


class FileListTool(Tool):
    spec = ToolSpec(
        name="file.list",
        description="List files inside a workspace directory.",
        risk=RiskLevel.READ,
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string"}, "max_entries": {"type": "integer"}},
        },
    )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        base = _resolve_in_workspace(ctx.workspace, str(args.get("path", ".")))
        max_entries = min(200, int(args.get("max_entries", 100)))
        entries: list[str] = []
        skip = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache"}
        for p in sorted(base.rglob("*")):
            if any(part in skip for part in p.relative_to(ctx.workspace.resolve()).parts):
                continue
            if p.is_file():
                entries.append(p.relative_to(ctx.workspace.resolve()).as_posix())
                if len(entries) >= max_entries:
                    break
        return ToolResult(self.spec.name, True, "\n".join(entries) or "(empty)")


class RepoSearchTool(Tool):
    spec = ToolSpec(
        name="repo.search",
        description="Search for a regex or text pattern across repository files.",
        risk=RiskLevel.READ,
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string"}, "max_hits": {"type": "integer"}},
            "required": ["query"],
        },
    )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        query = str(args["query"])
        max_hits = min(50, int(args.get("max_hits", 25)))
        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error:
            pattern = re.compile(re.escape(query), re.IGNORECASE)
        hits: list[str] = []
        skip = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache"}
        root = ctx.workspace.resolve()
        for p in sorted(root.rglob("*")):
            if any(part in skip for part in p.relative_to(root).parts) or not p.is_file():
                continue
            if p.stat().st_size > 256 * 1024:
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
            for idx, line in enumerate(text.splitlines(), start=1):
                if pattern.search(line):
                    hits.append(f"{p.relative_to(root).as_posix()}:{idx}: {line.strip()[:140]}")
                    if len(hits) >= max_hits:
                        return ToolResult(self.spec.name, True, "\n".join(hits))
        return ToolResult(self.spec.name, True, "\n".join(hits) or "No matches found.")


class RepoMapTool(Tool):
    spec = ToolSpec(
        name="repo.map",
        description="Return a structural outline of files and AST symbols in the workspace.",
        risk=RiskLevel.READ,
        parameters={
            "type": "object",
            "properties": {"symbol": {"type": "string"}, "max_chars": {"type": "integer"}},
        },
    )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        rmap = RepoMap(ctx.workspace)
        symbol = str(args.get("symbol", "")).strip()
        if symbol:
            found = rmap.find_symbol(symbol)
            out = "\n".join(f"{s.path}:{s.line} [{s.kind}] {s.signature or s.name}" for s in found)
            return ToolResult(self.spec.name, True, out or f"No symbols matching '{symbol}'.")
        return ToolResult(self.spec.name, True, rmap.render_prompt_map(max_chars=int(args.get("max_chars", 4000))))
