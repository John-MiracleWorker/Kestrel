# Kestrel v2

**A local-first AI engineering agent with 6-tier SQLite memory, reversible Playbooks, stdio MCP tools, and live Adaptive Flock routing.**

Kestrel v2 replaces 857,818 lines of over-engineered v0.5 infrastructure and gated Memvid `.mv2` files (50 MB paywall) with a focused, zero-theater **~7,900-line Python codebase** (43 files, every module under 500 lines) where every shipped subsystem is wired into the CLI, FastAPI workbench, and runtime.

---

## What Changed in v2

- **Unified 6-Tier SQLite Memory (`~/.kestrel/memory.db`)**: All 6 memory tiers (`working`, `episodic`, `semantic`, `procedural`, `self`, `policy`) live in a single portable WAL-mode SQLite file with shared-corpus **FTS5 BM25** + **`sqlite-vec` / NumPy hybrid vector search** (unlimited capacity, zero daemon, in-place telemetry, atomic supersession/rollback, optional local `fastembed` ONNX embeddings).
- **Verified Zero-Oracle Retrieval Gains**: Across the full **144-cell breadth matrix** (3 seeds × 2 `k` × 3 checkpoints × 8 scenario families, zero oracle layer hints), Kestrel v2 wins **8/8 scenario families** (up from 1/8 in v0.5): **144/144 cells (100.0%)** with hybrid hashing and **139/144 cells (96.5%)** with pure FTS5 (`~0.84ms` avg query latency). On the **665-doc / 136-query large corpus**, Kestrel v2 outperforms both flat TF-IDF and recency-biased flat transcripts across `none`, `hash`, and real ONNX `fastembed` (`BAAI/bge-small-en-v1.5`).
- **Unified Playbooks (`procedural` + `policy` + `SKILL.md`)**: Failure-to-fix recoveries in governed worktree missions automatically extract triggered Playbooks with exact match reasons, track `helpful_count`/`harmful_count`, auto-demote after 2 consecutive failures, roll back in one command while preserving audit trails, and export/import Hermes/Claude-compatible `SKILL.md` files (plus safe OpenClaw/Obsidian Markdown import).
- **Live Adaptive Flock**: Hard eligibility filters (locality/privacy, tool support, context window, cost cap, independent reviewer model family) followed by an exponentially decayed empirical `success / cost` UCB bandit — wired directly into `kestrel chat` and `kestrel mission`.
- **Real Safety, Zero Theater (12-Invariant Harness)**:
  - Retrieved memories and tool outputs enter prompts inside XML-escaped `<untrusted_memory_evidence>` / `<untrusted_tool_output>` boundaries.
  - Secrets across 6 credential formats are redacted before logging, SQLite storage, and prompts.
  - Code edits execute inside isolated `git worktree` sandboxes until tests pass and an independent model family approves.
  - Destructive tools, MCP servers (by default), and `policy`-tier mutations require exact-call approval bound to `(tool_name, args_sha256)` with tamper + replay protection.

---

## Quick Start

```bash
uv venv
uv pip install -e ".[all]"

# 1. Watch the deterministic Two-Task Learning + Adaptive Flock + Rollback proof (zero API keys)
kestrel demo

# 2. Initialize ~/.kestrel/config.toml (auto-detects env keys + local Ollama/LM Studio)
kestrel init

# 3. Check environment health (SQLite FTS5, sqlite-vec, git, configured models, MCP tools)
kestrel doctor

# 4. Interactive streaming chat or governed git-worktree mission
kestrel chat
kestrel chat -m "Explain the memory ranking formula" --stream
kestrel mission "Fix the failing parser unit test" --test-cmd "pytest -q"

# 5. Launch the local FastAPI SSE workbench (chat streaming, diff viewer, approvals, memory, Flock)
kestrel ui
```

---

## CLI Reference

| Command | Purpose |
| --- | --- |
| `kestrel init [--force] [--no-probe]` | Create `~/.kestrel/config.toml` from env keys & local Ollama/LM Studio probe (never writes raw API secrets) |
| `kestrel demo [--json]` | Run deterministic Two-Task Learning + Adaptive Flock + Rollback proof (zero external dependencies) |
| `kestrel chat [-m "..."] [--stream] [--session ID]` | Multi-turn streaming REPL or one-shot chat (`Remember: ...` promotes validated semantic facts directly) |
| `kestrel mission "<obj>" [--test-cmd CMD] [--apply]` | Governed Plan → Isolated Git Worktree → Validate → Independent Reviewer → Auto-Playbook extraction |
| `kestrel approvals [--status pending\|all]` | Inspect pending/decided exact-call tool approvals with `args_sha256` digests |
| `kestrel approve <id>` / `kestrel deny <id>` | Verify digest and execute (or deny) a pending exact-call tool approval |
| `kestrel policy list` / `kestrel policy add "<title>" "<rule>"` | Manage strictly human-approved `policy`-tier constraints |
| `kestrel memory search\|stats\|verify\|compact\|import-md` | Hybrid FTS5+vector search, SQLite integrity check, TTL compaction, and safe Markdown vault import |
| `kestrel playbooks list\|rollback\|export-skill\|import-skill` | Manage triggered procedural Playbooks and `SKILL.md` interoperability |
| `kestrel flock preview "<obj>"` / `kestrel flock outcomes` | Preview Planner/Executor/Reviewer routing & inspect empirical bandit outcomes |
| `kestrel models list\|discover\|add` | Manage local/cloud models in `config.toml` |
| `kestrel mcp list` | Inspect configured stdio MCP servers and adapted `mcp.<server>.<tool>` tools |
| `kestrel ui [--host 127.0.0.1] [--port 8420]` | Launch local FastAPI + SSE workbench |
| `kestrel doctor` | Print JSON health diagnostics |

---

## Architecture & Two-DB Split

```text
~/.kestrel/memory.db  (Portable 6-tier memory: FTS5 + sqlite-vec / NumPy vectors + edges + activations)
~/.kestrel/state.db   (Disposable operational state: projects, runs, session_messages, events, approvals, route_outcomes)
```

| Tier | Role | Write / Promotion Rule |
| --- | --- | --- |
| `working` | Volatile scratchpad & active errors (2d TTL) | Direct agent writes |
| `episodic` | Run outcomes, failures, imported notes (90d TTL) | Automatic post-turn / post-mission |
| `semantic` | Validated repo facts, endpoints, configs | Passing tests/review or explicit `"Remember: ..."` |
| `procedural` | Triggered Playbooks (BehaviorDeltas + `SKILL.md`) | Validated recoveries; auto-demotes after 2 consecutive failures |
| `self` | User workflow & style preferences | Explicit user preference / validated reflection |
| `policy` | Hard safety & behavioral constraints | **Explicit human instruction + confirmation only** |

---

## Configuration (`~/.kestrel/config.toml`)

```toml
default_model = "coder-local"

[memory]
embedder = "fastembed"          # "none" | "hash" | "fastembed" | "openai_compat"
auto_consolidate = true

[flock]
mode = "adaptive"               # "off" | "shadow" | "adaptive"
require_independent_reviewer = true
local_only = false

[[models]]
id = "coder-local"
provider = "openai_compat"
model = "qwen2.5-coder:14b"
base_url = "http://127.0.0.1:11434/v1"
local = true
quality_prior = 0.80

[[models]]
id = "planner-cloud"
provider = "openai"
model = "gpt-4.1"
api_key_env = "OPENAI_API_KEY"
cost_per_1k_input = 0.002
cost_per_1k_output = 0.008
quality_prior = 0.90

[[models]]
id = "reviewer-claude"
provider = "anthropic"
model = "claude-sonnet-4-20250514"
api_key_env = "ANTHROPIC_API_KEY"
cost_per_1k_input = 0.003
cost_per_1k_output = 0.015
quality_prior = 0.91

[[mcp_servers]]
name = "docs"
command = "python3"
args = ["my_mcp_server.py"]
enabled = true
read_only = false               # Approval-gated (RiskLevel.EXEC) unless read_only = true
```

---

## Verified Zero-Oracle Benchmarks

All runs use zero oracle layer hints (every query searches all 6 memory tiers simultaneously):

| Suite | Kestrel v2 | Flat TF-IDF | Flat Transcript |
| --- | --- | --- | --- |
| **144-Cell Breadth Matrix** (`embedder=hash`) | **144/144 cells won/tied (100.0%)**, 8/8 families (`baseline` 0.959 MRR / 1.000 R@k; `recency` 0.935 / 1.000) | `baseline` 0.870 / 0.967; `recency` 0.816 / 0.967 | `baseline` 0.857 / 0.983; `recency` 0.759 / 0.933 |
| **144-Cell Breadth Matrix** (`embedder=none`, FTS5) | **139/144 cells won/tied (96.5%)**, 8/8 families (`~0.84ms` avg latency) | `baseline` 0.870 / 0.967 | `baseline` 0.857 / 0.983 |
| **8-Scenario Breadth Slice** (`embedder=fastembed` ONNX, `k=5`) | **7/8 families won/tied**, **1.000 R@5 across all 8/8** (`baseline` 0.925; `overlap` 0.930; `16.4ms`) | `baseline` 0.878; `overlap` 0.860 | `baseline` 0.851; `overlap` 0.840 |
| **665-Doc / 136-Query Large Corpus** (`embedder=none`) | **0.2507 MRR / 0.4706 R@5** (`3.06ms`) | 0.1586 MRR / 0.2794 R@5 (`4.91ms`) | 0.2113 MRR / 0.3824 R@5 (`10.05ms`) |
| **665-Doc / 136-Query Large Corpus** (`embedder=hash`) | **0.2336 MRR / 0.4706 R@5** (`9.57ms`) | 0.1586 MRR / 0.2794 R@5 (`5.03ms`) | 0.2113 MRR / 0.3824 R@5 (`10.12ms`) |
| **665-Doc / 136-Query Large Corpus** (`embedder=fastembed` ONNX) | **0.2319 MRR / 0.4632 R@5** (`36.2ms`) | 0.1586 MRR / 0.2794 R@5 | 0.2113 MRR / 0.3824 R@5 |

---

## Development & Verification

```bash
pytest -v
ruff check src tests benchmarks/run_memory_benchmark.py
mypy src
python benchmarks/run_memory_benchmark.py --embedder hash --full --large
```

*(The complete legacy v0.5.8 repository is preserved untouched on the `archive/v0.5` and `main` branches.)*
