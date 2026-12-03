# Kestrel v2 Engineering Principles

Kestrel is a local-first, single-user AI engineering agent built around:
1. **6-tier SQLite memory (`memory.db`)**: `working`, `episodic`, `semantic`, `procedural` (Playbooks), `self`, and `policy`, with shared-corpus FTS5 BM25 + vector KNN (`sqlite-vec` / NumPy fallback), zero size caps, and atomic supersession/rollback.
2. **Operational state (`state.db`)**: projects, runs, events, approvals, and Adaptive Flock route outcomes.
3. **Unified Playbooks**: `procedural` and `policy` memory records act as triggered, outcome-tracked behavior rules that auto-demote on regression and export to `SKILL.md`.
4. **Live Adaptive Flock**: deterministic hard eligibility filters (locality, tools, context, cost, independent reviewer family) followed by an exponentially decayed empirical `success / cost` router.
5. **Real Safety, Zero Theater**:
   - Retrieved memory and tool outputs enter prompts inside `<untrusted_evidence>` boundaries.
   - Secrets are redacted before logging, memory storage, or model prompts.
   - Code mutations execute inside isolated `git worktree` sandboxes until explicitly approved.
   - Destructive tools and policy-tier writes require exact-call interactive approval bound to `(tool_name, args_sha256)`.
   - No same-UID local HMAC signing keyrings, no `O_NOFOLLOW`/inode gymnastics, no unwired subsystems.

## Code Discipline
- Keep every module focused and under ~500 lines.
- Every shipped subsystem must be wired into `kestrel` CLI or runtime — no dead "recovery-only" or permanently disabled frameworks.
- Keep deterministic mock tests fast and offline; run `pytest -q`, `ruff check`, and `mypy src` after every phase.
- Never commit raw multi-megabyte benchmark dumps to Git.
