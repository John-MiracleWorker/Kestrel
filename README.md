# Kestrel v2

**A local-first AI engineering agent with 6-tier SQLite memory, reversible playbooks, and governed multi-model routing.**

Kestrel is built for developers who want a local coding agent that remembers what broke, turns validated fixes into reversible playbooks, isolates edits in Git worktrees, and routes planning, execution, and independent review across local and cloud models — without 800,000 lines of enterprise theater or gated proprietary storage formats.

---

## What Changed in v2

- **Replaced Memvid (50 MB paywall) with unified SQLite (`memory.db`)**: All 6 memory tiers (`working`, `episodic`, `semantic`, `procedural`, `self`, `policy`) now live in a single WAL-mode SQLite database with shared-corpus **FTS5 BM25** + **`sqlite-vec` / NumPy hybrid vector search** (unlimited capacity, zero daemon, instant in-place telemetry updates, atomic supersession).
- **Fixed retrieval & learning math**: On the exact zero-oracle 8-scenario breadth benchmark (`benchmarks/run_memory_benchmark.py`), Kestrel v2 wins **8/8 scenario families with 1.000 Recall@5** (up from 1/8 in v0.5), beating both flat TF-IDF and recency-biased flat transcripts.
- **Unified Playbooks (= Procedural Memory + BehaviorDeltas + `SKILL.md`)**: Validated fixes promote automatically into triggered playbooks with exact match reasons, track `helpful_count`/`harmful_count`, auto-demote on consecutive failures, roll back in one command, and export/import Hermes/Claude-compatible `SKILL.md` files.
- **Live Adaptive Flock**: Hard eligibility filters (locality/privacy, tools, context size, cost cap, independent reviewer family) followed by an exponentially decayed empirical `success / cost` UCB bandit — wired directly into `kestrel chat` and `kestrel mission`.
- **Clean ~3,000-line Python core**: Down from 857,818 lines in `archive/v0.5`.

---

## Quick Start

```bash
uv venv
uv pip install -e ".[all]"

# 1. Watch the deterministic Two-Task Learning + Adaptive Flock + Rollback proof (zero API keys)
kestrel demo

# 2. Check environment health (SQLite FTS5, sqlite-vec, git, configured models)
kestrel doctor

# 3. Chat interactively or launch a governed worktree mission
kestrel chat
kestrel mission "Fix the failing parser unit test" --test-cmd "pytest -q"

# 4. Launch the lightweight local web workbench
kestrel ui
```

---

## Architecture

```text
~/.kestrel/memory.db  (Portable 6-tier memory: FTS5 + sqlite-vec / NumPy vectors + edges + activations)
~/.kestrel/state.db   (Operational state: projects, runs, run_events, approvals, route_outcomes)
```

| Tier | Role | Write / Promotion Rule |
| --- | --- | --- |
| `working` | Volatile scratchpad & active errors (2d TTL) | Direct agent writes |
| `episodic` | Run outcomes, failures, fixes (90d TTL) | Automatic post-turn / post-mission |
| `semantic` | Validated repo facts, endpoints, configs | Passing tests/review or explicit user confirmation |
| `procedural` | Triggered Playbooks (BehaviorDeltas + `SKILL.md`) | Validated fixes; auto-demotes after 2 consecutive failures |
| `self` | User workflow & style preferences | Explicit user preference / validated reflection |
| `policy` | Hard safety & behavioral constraints | **Explicit human instruction + interactive approval only** |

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
```

Discover local Ollama/LM Studio models with one command:

```bash
kestrel models discover http://127.0.0.1:11434
```

---

## Running Tests & Benchmarks

```bash
pytest -q
ruff check src tests
mypy src
python benchmarks/run_memory_benchmark.py --embedder hash
```

*(The complete legacy v0.5.8 repository is preserved untouched on the `archive/v0.5` branch.)*
