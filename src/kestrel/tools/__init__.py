"""Built-in tools, worktree sandbox, and approval-gated ToolRegistry."""

from ..memory import MemoryStore, NestedLearningEngine
from ..state import StateStore
from .base import ApprovalCallback, RiskLevel, Tool, ToolContext, ToolResult, ToolSpec
from .git_worktree import GitDiffTool, GitStatusTool, WorktreeSandbox, is_git_repo
from .memory_tools import (
    MemoryCorrectTool,
    MemoryPlaybooksTool,
    MemoryRollbackTool,
    MemorySearchTool,
    MemoryWriteTool,
)
from .registry import ToolRegistry
from .shell import ShellRunTool
from .workspace import (
    FileListTool,
    FilePatchTool,
    FileReadTool,
    FileWriteTool,
    RepoMapTool,
    RepoSearchTool,
)


def build_default_registry(
    *,
    memory: MemoryStore,
    learning: NestedLearningEngine,
    state: StateStore | None = None,
    approval_mode: str = "ask",
) -> ToolRegistry:
    reg = ToolRegistry(state=state, approval_mode=approval_mode)  # type: ignore[arg-type]
    for tool in (
        FileReadTool(),
        FileWriteTool(),
        FilePatchTool(),
        FileListTool(),
        RepoSearchTool(),
        RepoMapTool(),
        GitStatusTool(),
        GitDiffTool(),
        ShellRunTool(),
        MemorySearchTool(memory),
        MemoryWriteTool(memory),
        MemoryCorrectTool(memory, learning),
        MemoryPlaybooksTool(memory),
        MemoryRollbackTool(learning),
    ):
        reg.register(tool)
    return reg


__all__ = [
    "ApprovalCallback",
    "RiskLevel",
    "Tool",
    "ToolContext",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "WorktreeSandbox",
    "build_default_registry",
    "is_git_repo",
]
