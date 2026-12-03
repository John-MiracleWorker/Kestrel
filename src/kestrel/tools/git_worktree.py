"""Git tools and isolated git worktree sandbox for safe code missions."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .base import RiskLevel, Tool, ToolContext, ToolResult, ToolSpec


def is_git_repo(path: Path) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=path,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0 and proc.stdout.strip() == "true"


class WorktreeSandbox:
    """Isolated git worktree so Kestrel never dirties the user's working tree before approval."""

    def __init__(self, repo_root: Path, *, run_id: str) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.run_id = run_id
        self.branch = f"kestrel/{run_id}"
        self.path: Path | None = None
        self._temp_parent: Path | None = None

    def create(self) -> Path:
        if not is_git_repo(self.repo_root):
            raise RuntimeError(f"Not a git repository: {self.repo_root}")
        self._temp_parent = Path(tempfile.mkdtemp(prefix="kestrel-wt-"))
        target = self._temp_parent / self.run_id
        proc = subprocess.run(
            ["git", "worktree", "add", "-b", self.branch, str(target), "HEAD"],
            cwd=self.repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            shutil.rmtree(self._temp_parent, ignore_errors=True)
            raise RuntimeError(f"git worktree add failed: {proc.stderr.strip()}")
        self.path = target
        return target

    def diff(self) -> str:
        if self.path is None:
            return ""
        untracked = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=self.path,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.splitlines()
        cache_parts = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".venv", "node_modules"}
        addable = [
            rel
            for rel in untracked
            if rel
            and not rel.endswith((".pyc", ".pyo"))
            and not (set(Path(rel).parts) & cache_parts)
        ]
        if addable:
            subprocess.run(["git", "add", "-N", "--", *addable], cwd=self.path, capture_output=True, check=False)
        proc = subprocess.run(
            [
                "git",
                "diff",
                "HEAD",
                "--",
                ".",
                ":(exclude)*.pyc",
                ":(exclude)*.pyo",
                ":(exclude)__pycache__",
                ":(exclude)**/__pycache__/**",
                ":(exclude).pytest_cache/**",
                ":(exclude).mypy_cache/**",
                ":(exclude).ruff_cache/**",
            ],
            cwd=self.path,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.stdout

    def commit_worktree(self, message: str) -> str:
        """Commit validated changes on the isolated repair branch."""
        if self.path is None:
            raise RuntimeError("Worktree not created")
        subprocess.run(["git", "add", "-A"], cwd=self.path, check=True, capture_output=True)
        proc = subprocess.run(
            ["git", "commit", "-m", message],
            cwd=self.path,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"git commit failed: {proc.stderr.strip()}")
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=self.path,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        return sha

    def apply_patch_to_base(self) -> bool:
        """Apply the approved worktree diff cleanly to the user's base repository."""
        patch = self.diff()
        if not patch.strip():
            return False
        proc = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "-"],
            cwd=self.repo_root,
            input=patch,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"git apply failed: {proc.stderr.strip()}")
        return True

    def cleanup(self, *, delete_branch: bool = True) -> None:
        if self.path is not None:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(self.path)],
                cwd=self.repo_root,
                capture_output=True,
                check=False,
            )
            self.path = None
        if delete_branch:
            subprocess.run(
                ["git", "branch", "-D", self.branch],
                cwd=self.repo_root,
                capture_output=True,
                check=False,
            )
        if self._temp_parent is not None:
            shutil.rmtree(self._temp_parent, ignore_errors=True)
            self._temp_parent = None


class GitStatusTool(Tool):
    spec = ToolSpec(
        name="git.status",
        description="Show concise git status of the workspace.",
        risk=RiskLevel.READ,
        parameters={"type": "object", "properties": {}},
    )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        proc = subprocess.run(
            ["git", "status", "--short", "--branch"],
            cwd=ctx.workspace,
            capture_output=True,
            text=True,
            check=False,
        )
        return ToolResult(self.spec.name, proc.returncode == 0, proc.stdout.strip() or "(clean)", error=proc.stderr.strip() or None)


class GitDiffTool(Tool):
    spec = ToolSpec(
        name="git.diff",
        description="Show unstaged or HEAD git diff in the workspace.",
        risk=RiskLevel.READ,
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
    )

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        cmd = ["git", "diff", "HEAD"]
        if args.get("path"):
            cmd.extend(["--", str(args["path"])])
        proc = subprocess.run(cmd, cwd=ctx.workspace, capture_output=True, text=True, check=False)
        out = proc.stdout[:32_000] if proc.stdout else "(no diff)"
        return ToolResult(self.spec.name, proc.returncode == 0, out, error=proc.stderr.strip() or None)
