"""Configuration management for Kestrel v2 (~/.kestrel/config.toml + project overrides)."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

FlockMode = Literal["off", "shadow", "adaptive"]
ApprovalMode = Literal["ask", "auto_read_only", "trust_all"]
EmbedderKind = Literal["none", "hash", "fastembed", "openai_compat"]
ProviderKind = Literal["mock", "openai", "openai_compat", "anthropic", "gemini"]


@dataclass(frozen=True)
class ModelSpec:
    """A configured local or cloud model target for chat and Adaptive Flock."""

    id: str
    provider: ProviderKind
    model: str
    base_url: str | None = None
    api_key_env: str | None = None
    local: bool = False
    supports_tools: bool = True
    supports_structured: bool = True
    context_window: int = 128_000
    cost_per_1k_input: float = 0.0
    cost_per_1k_output: float = 0.0
    quality_prior: float = 0.75
    roles: tuple[str, ...] = ("chat", "planner", "executor", "reviewer")
    family: str = ""

    def resolved_family(self) -> str:
        if self.family:
            return self.family.lower()
        name = self.model.lower()
        for prefix in ("claude", "gpt", "o1", "o3", "o4", "gemini", "qwen", "llama", "deepseek", "mistral", "codestral"):
            if prefix in name:
                return prefix
        return f"{self.provider}:{name.split(':', 1)[0]}"

    def api_key(self) -> str | None:
        if not self.api_key_env:
            return None
        value = os.environ.get(self.api_key_env, "").strip()
        return value or None

    def estimated_cost(self, input_tokens: int, output_tokens: int) -> float:
        return (input_tokens / 1000.0) * self.cost_per_1k_input + (
            output_tokens / 1000.0
        ) * self.cost_per_1k_output


@dataclass(frozen=True)
class MemoryConfig:
    db_path: Path
    embedder: EmbedderKind = "none"
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_base_url: str | None = None
    auto_consolidate: bool = True
    context_token_budget: int = 4_000
    max_active_playbooks: int = 6


@dataclass(frozen=True)
class FlockConfig:
    mode: FlockMode = "adaptive"
    require_independent_reviewer: bool = True
    local_only: bool = False
    max_task_cost_usd: float = 1.0
    exploration_weight: float = 0.35
    decay_half_life_days: float = 14.0


@dataclass(frozen=True)
class SafetyConfig:
    approval_mode: ApprovalMode = "ask"
    use_git_worktree: bool = True
    allow_shell: bool = True
    use_container_sandbox: bool = False
    container_image: str = "python:3.12-slim"
    command_timeout_seconds: int = 120


@dataclass(frozen=True)
class MCPServerSpec:
    """Managed stdio MCP server configuration."""

    name: str
    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    read_only: bool = False


@dataclass(frozen=True)
class KestrelConfig:
    home_dir: Path
    workspace: Path
    memory: MemoryConfig
    state_db_path: Path
    flock: FlockConfig = field(default_factory=FlockConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    default_model_id: str = "mock"
    models: tuple[ModelSpec, ...] = ()
    mcp_servers: tuple[MCPServerSpec, ...] = ()
    max_tool_rounds: int = 12

    def get_model(self, model_id: str | None = None) -> ModelSpec:
        target = model_id or self.default_model_id
        for spec in self.models:
            if spec.id == target or spec.model == target:
                return spec
        if self.models:
            return self.models[0]
        return default_mock_model()


def default_mock_model() -> ModelSpec:
    return ModelSpec(
        id="mock",
        provider="mock",
        model="kestrel-mock",
        local=True,
        quality_prior=0.70,
        family="mock",
    )


def default_home_dir() -> Path:
    override = os.environ.get("KESTREL_HOME")
    return Path(override).expanduser().resolve() if override else (Path.home() / ".kestrel")


def load_config(
    *,
    workspace: Path | None = None,
    home_dir: Path | None = None,
    config_file: Path | None = None,
) -> KestrelConfig:
    """Load configuration from ~/.kestrel/config.toml, optional .kestrel.toml, and env."""
    home = (home_dir or default_home_dir()).expanduser().resolve()
    ws = (workspace or Path.cwd()).expanduser().resolve()

    raw: dict[str, Any] = {}
    for candidate in (home / "config.toml", ws / ".kestrel.toml", config_file):
        if candidate is not None and candidate.is_file():
            with candidate.open("rb") as fh:
                parsed = tomllib.load(fh)
            _deep_merge(raw, parsed)

    mem_raw = raw.get("memory", {})
    flock_raw = raw.get("flock", {})
    safety_raw = raw.get("safety", {})
    models_raw = raw.get("models", [])

    models: list[ModelSpec] = []
    for item in models_raw:
        if not isinstance(item, dict) or "id" not in item or "provider" not in item or "model" not in item:
            continue
        models.append(
            ModelSpec(
                id=str(item["id"]),
                provider=item["provider"],
                model=str(item["model"]),
                base_url=item.get("base_url"),
                api_key_env=item.get("api_key_env"),
                local=bool(item.get("local", False)),
                supports_tools=bool(item.get("supports_tools", True)),
                supports_structured=bool(item.get("supports_structured", True)),
                context_window=int(item.get("context_window", 128_000)),
                cost_per_1k_input=float(item.get("cost_per_1k_input", 0.0)),
                cost_per_1k_output=float(item.get("cost_per_1k_output", 0.0)),
                quality_prior=float(item.get("quality_prior", 0.75)),
                roles=tuple(str(r) for r in item.get("roles", ("chat", "planner", "executor", "reviewer"))),
                family=str(item.get("family", "")),
            )
        )

    # Auto-register env-configured cloud/local providers if none defined in TOML.
    if not models:
        models.extend(_autodetect_env_models())
    if not models:
        models.append(default_mock_model())

    default_model_id = os.environ.get("KESTREL_MODEL") or str(raw.get("default_model", models[0].id))
    embedder_env = os.environ.get("KESTREL_EMBEDDER")
    embedder: EmbedderKind = (embedder_env or mem_raw.get("embedder", "none"))  # type: ignore[assignment]

    memory_db = Path(mem_raw.get("db_path", home / "memory.db")).expanduser()
    if not memory_db.is_absolute():
        memory_db = (home / memory_db).resolve()

    state_db = Path(raw.get("state_db_path", home / "state.db")).expanduser()
    if not state_db.is_absolute():
        state_db = (home / state_db).resolve()

    mcp_servers: list[MCPServerSpec] = []
    for srv in raw.get("mcp_servers", []):
        if not isinstance(srv, dict) or "name" not in srv or "command" not in srv:
            continue
        mcp_servers.append(
            MCPServerSpec(
                name=str(srv["name"]),
                command=str(srv["command"]),
                args=tuple(str(a) for a in srv.get("args", ())),
                env={str(k): str(v) for k, v in (srv.get("env") or {}).items()},
                enabled=bool(srv.get("enabled", True)),
                read_only=bool(srv.get("read_only", False)),
            )
        )

    return KestrelConfig(
        home_dir=home,
        workspace=ws,
        memory=MemoryConfig(
            db_path=memory_db,
            embedder=embedder,
            embedding_model=str(mem_raw.get("embedding_model", "BAAI/bge-small-en-v1.5")),
            embedding_base_url=mem_raw.get("embedding_base_url"),
            auto_consolidate=bool(mem_raw.get("auto_consolidate", True)),
            context_token_budget=int(mem_raw.get("context_token_budget", 4_000)),
            max_active_playbooks=int(mem_raw.get("max_active_playbooks", 6)),
        ),
        state_db_path=state_db,
        flock=FlockConfig(
            mode=os.environ.get("KESTREL_FLOCK_MODE", flock_raw.get("mode", "adaptive")),
            require_independent_reviewer=bool(flock_raw.get("require_independent_reviewer", True)),
            local_only=bool(flock_raw.get("local_only", False)),
            max_task_cost_usd=float(flock_raw.get("max_task_cost_usd", 1.0)),
            exploration_weight=float(flock_raw.get("exploration_weight", 0.35)),
            decay_half_life_days=float(flock_raw.get("decay_half_life_days", 14.0)),
        ),
        safety=SafetyConfig(
            approval_mode=safety_raw.get("approval_mode", "ask"),
            use_git_worktree=bool(safety_raw.get("use_git_worktree", True)),
            allow_shell=bool(safety_raw.get("allow_shell", True)),
            use_container_sandbox=bool(safety_raw.get("use_container_sandbox", False)),
            container_image=str(safety_raw.get("container_image", "python:3.12-slim")),
            command_timeout_seconds=int(safety_raw.get("command_timeout_seconds", 120)),
        ),
        default_model_id=default_model_id,
        models=tuple(models),
        mcp_servers=tuple(mcp_servers),
        max_tool_rounds=int(raw.get("max_tool_rounds", 12)),
    )


def render_config_toml(cfg: KestrelConfig) -> str:
    """Serialize KestrelConfig cleanly to TOML (never writes raw API secrets)."""
    lines = [
        "# Kestrel v2 configuration (API keys are referenced by env var name only)",
        f'default_model = "{cfg.default_model_id}"',
        f"max_tool_rounds = {cfg.max_tool_rounds}",
        "",
        "[memory]",
        f'embedder = "{cfg.memory.embedder}"',
        f'embedding_model = "{cfg.memory.embedding_model}"',
        f"auto_consolidate = {'true' if cfg.memory.auto_consolidate else 'false'}",
        f"context_token_budget = {cfg.memory.context_token_budget}",
        "",
        "[flock]",
        f'mode = "{cfg.flock.mode}"',
        f"require_independent_reviewer = {'true' if cfg.flock.require_independent_reviewer else 'false'}",
        f"local_only = {'true' if cfg.flock.local_only else 'false'}",
        f"max_task_cost_usd = {cfg.flock.max_task_cost_usd}",
        "",
        "[safety]",
        f'approval_mode = "{cfg.safety.approval_mode}"',
        f"use_git_worktree = {'true' if cfg.safety.use_git_worktree else 'false'}",
        f"allow_shell = {'true' if cfg.safety.allow_shell else 'false'}",
        f"use_container_sandbox = {'true' if cfg.safety.use_container_sandbox else 'false'}",
    ]
    for m in cfg.models:
        lines.extend(
            [
                "",
                "[[models]]",
                f'id = "{m.id}"',
                f'provider = "{m.provider}"',
                f'model = "{m.model}"',
                *( [f'base_url = "{m.base_url}"'] if m.base_url else [] ),
                *( [f'api_key_env = "{m.api_key_env}"'] if m.api_key_env else [] ),
                f"local = {'true' if m.local else 'false'}",
                f"supports_tools = {'true' if m.supports_tools else 'false'}",
                f"context_window = {m.context_window}",
                f"cost_per_1k_input = {m.cost_per_1k_input}",
                f"cost_per_1k_output = {m.cost_per_1k_output}",
                f"quality_prior = {m.quality_prior}",
                f'roles = [{", ".join(f"{chr(34)}{r}{chr(34)}" for r in m.roles)}]',
                *( [f'family = "{m.family}"'] if m.family else [] ),
            ]
        )
    for srv in cfg.mcp_servers:
        lines.extend(
            [
                "",
                "[[mcp_servers]]",
                f'name = "{srv.name}"',
                f'command = "{srv.command}"',
                f'args = [{", ".join(f"{chr(34)}{a}{chr(34)}" for a in srv.args)}]',
                f"enabled = {'true' if srv.enabled else 'false'}",
                f"read_only = {'true' if srv.read_only else 'false'}",
            ]
        )
    return "\n".join(lines) + "\n"


def save_config_toml(cfg: KestrelConfig, path: Path | None = None) -> Path:
    target = path or (cfg.home_dir / "config.toml")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_config_toml(cfg), encoding="utf-8")
    return target


def _autodetect_env_models() -> list[ModelSpec]:
    detected: list[ModelSpec] = []
    if os.environ.get("OPENAI_API_KEY"):
        detected.append(
            ModelSpec(
                id="openai-default",
                provider="openai",
                model=os.environ.get("OPENAI_MODEL", "gpt-4.1"),
                api_key_env="OPENAI_API_KEY",
                cost_per_1k_input=0.002,
                cost_per_1k_output=0.008,
                quality_prior=0.88,
                family="gpt",
            )
        )
    if os.environ.get("ANTHROPIC_API_KEY"):
        detected.append(
            ModelSpec(
                id="anthropic-default",
                provider="anthropic",
                model=os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-20250514"),
                api_key_env="ANTHROPIC_API_KEY",
                cost_per_1k_input=0.003,
                cost_per_1k_output=0.015,
                quality_prior=0.90,
                family="claude",
            )
        )
    if os.environ.get("GEMINI_API_KEY"):
        detected.append(
            ModelSpec(
                id="gemini-default",
                provider="gemini",
                model=os.environ.get("GEMINI_MODEL", "gemini-2.5-pro"),
                api_key_env="GEMINI_API_KEY",
                cost_per_1k_input=0.00125,
                cost_per_1k_output=0.01,
                quality_prior=0.88,
                family="gemini",
            )
        )
    if os.environ.get("OLLAMA_HOST") or os.environ.get("KESTREL_LOCAL_BASE_URL"):
        base = os.environ.get("KESTREL_LOCAL_BASE_URL") or (
            os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/") + "/v1"
        )
        detected.append(
            ModelSpec(
                id="local-default",
                provider="openai_compat",
                model=os.environ.get("KESTREL_LOCAL_MODEL", "qwen2.5-coder:14b"),
                base_url=base,
                local=True,
                quality_prior=0.76,
            )
        )
    return detected


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> None:
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], val)
        else:
            base[key] = val
