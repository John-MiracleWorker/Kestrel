"""Zero-oracle retrieval benchmark regression guard: Kestrel v2 must beat flat TF-IDF across scenarios."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.run_memory_benchmark import run_benchmark  # noqa: E402


def test_kestrel_v2_beats_flat_tfidf_on_zero_oracle_breadth_benchmark() -> None:
    summary = run_benchmark(embedder_mode="hash", k=5, seed=42, checkpoint=2)
    wins = 0
    for _scen, arms in summary.items():
        assert arms["kestrel_v2"]["recall"] >= 0.98
        if arms["kestrel_v2"]["mrr"] >= arms["tfidf"]["mrr"] - 1e-6:
            wins += 1
    assert wins == len(summary)
    assert summary["baseline"]["kestrel_v2"]["mrr"] > summary["baseline"]["tfidf"]["mrr"]
    assert summary["recency"]["kestrel_v2"]["mrr"] > summary["recency"]["tfidf"]["mrr"]
