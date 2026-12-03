"""Honest, zero-oracle memory benchmark comparing Kestrel v2 SQLite MemoryStore vs TF-IDF & Flat Transcript.

Uses the exact preserved v0.5 breadth scenarios (`memory_corpus_breadth.py`) with NO oracle layer hints:
every query searches across all 6 memory layers simultaneously.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[0]))

from baseline_rag import BaselineRAG
from datasets_corpus.memory_corpus_breadth import SCENARIOS, build_breadth_corpus
from adapters.flat_transcript import FlatTranscriptMemory

from kestrel.memory import (
    DeterministicHashEmbedder,
    FastEmbedder,
    MemoryKind,
    MemoryLayer,
    MemoryRecord,
    MemoryStore,
    RetrievalQuery,
)


def _layer_from_str(name: str) -> MemoryLayer:
    mapping = {
        "working": MemoryLayer.WORKING,
        "episodic": MemoryLayer.EPISODIC,
        "semantic": MemoryLayer.SEMANTIC,
        "procedural": MemoryLayer.PROCEDURAL,
        "self": MemoryLayer.SELF,
        "soul": MemoryLayer.SELF,
        "policy": MemoryLayer.POLICY,
    }
    return mapping.get(name.lower(), MemoryLayer.EPISODIC)


def _metrics(retrieved: list[str], expected: list[str]) -> tuple[float, float]:
    exp_set = set(expected)
    recall = len(set(retrieved) & exp_set) / len(exp_set) if exp_set else 0.0
    mrr = 0.0
    for idx, doc_id in enumerate(retrieved, start=1):
        if doc_id in exp_set:
            mrr = 1.0 / idx
            break
    return recall, mrr


def run_benchmark(*, embedder_mode: str = "hash", k: int = 5, seed: int = 42, checkpoint: int = 2) -> dict[str, Any]:
    embedder: Any = None
    if embedder_mode == "hash":
        embedder = DeterministicHashEmbedder()
    elif embedder_mode == "fastembed":
        embedder = FastEmbedder()

    summary: dict[str, dict[str, dict[str, float]]] = {}
    for scenario in SCENARIOS:
        corpus = build_breadth_corpus(scenario, seed=seed, checkpoint=checkpoint)
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "memory.db", embedder=embedder)
            tfidf = BaselineRAG()
            transcript = FlatTranscriptMemory()
            tfidf_id_map: dict[str, str] = {}

            for doc in corpus.documents:
                doc_id = str(doc["id"])
                doc_text = str(doc["text"])
                doc_layer = str(doc["layer"])
                layer = _layer_from_str(doc_layer)
                store.put(
                    MemoryRecord(
                        id=doc_id,
                        title=doc_text[:48].strip() or "record",
                        content=doc_text,
                        layer=layer,
                        kind=MemoryKind.FACT if layer == MemoryLayer.SEMANTIC else MemoryKind.EVENT,
                        confidence=0.85 if layer in {MemoryLayer.SEMANTIC, MemoryLayer.PROCEDURAL, MemoryLayer.POLICY} else 0.55,
                    )
                )
                tid = tfidf.ingest(doc_text, metadata={"doc_id": doc_id})
                tfidf_id_map[tid] = doc_id
                transcript.ingest(doc_id, doc_text, layer=doc_layer)

            arms: dict[str, list[tuple[float, float, float]]] = {"kestrel_v2": [], "tfidf": [], "transcript": []}
            for q in corpus.queries:
                # Kestrel v2: ZERO oracle hints — searches all 6 layers simultaneously!
                t0 = time.perf_counter()
                k_hits = store.search(
                    RetrievalQuery(query=q.query, layers=tuple(MemoryLayer), k=k, mode="hybrid" if embedder else "lex"),
                    update_telemetry=False,
                )
                k_ms = (time.perf_counter() - t0) * 1000.0
                kr, km = _metrics([h.record.id for h in k_hits], q.expected_doc_ids)
                arms["kestrel_v2"].append((kr, km, k_ms))

                t0 = time.perf_counter()
                t_hits = tfidf.retrieve(q.query, k=k)
                t_ms = (time.perf_counter() - t0) * 1000.0
                tr, tm = _metrics([tfidf_id_map[h.doc.id] for h in t_hits], q.expected_doc_ids)
                arms["tfidf"].append((tr, tm, t_ms))

                t0 = time.perf_counter()
                f_hits = transcript.retrieve(q.query, k=k)
                f_ms = (time.perf_counter() - t0) * 1000.0
                fr, fm = _metrics([h.doc_id for h in f_hits], q.expected_doc_ids)
                arms["transcript"].append((fr, fm, f_ms))

            store.close()
            summary[scenario] = {
                arm: {
                    "recall": round(sum(r for r, _, _ in vals) / len(vals), 4),
                    "mrr": round(sum(m for _, m, _ in vals) / len(vals), 4),
                    "avg_ms": round(sum(ms for _, _, ms in vals) / len(vals), 3),
                }
                for arm, vals in arms.items()
            }
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Honest zero-oracle Kestrel v2 memory benchmark")
    parser.add_argument("--embedder", choices=("none", "hash", "fastembed"), default="hash")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--checkpoint", type=int, default=2)
    args = parser.parse_args()

    res = run_benchmark(embedder_mode=args.embedder, k=args.k, checkpoint=args.checkpoint)
    print(f"\n=== Kestrel v2 Memory Benchmark (embedder={args.embedder}, k={args.k}, checkpoint={args.checkpoint}, NO oracle) ===")
    print(f"{'Scenario':<14} | {'Kestrel v2 MRR/R@k':<20} | {'TF-IDF MRR/R@k':<18} | {'Transcript MRR/R@k':<18} | {'Winner'}")
    print("-" * 92)
    wins = 0
    for scen, arms in res.items():
        k_m, k_r = arms["kestrel_v2"]["mrr"], arms["kestrel_v2"]["recall"]
        t_m, t_r = arms["tfidf"]["mrr"], arms["tfidf"]["recall"]
        f_m, f_r = arms["transcript"]["mrr"], arms["transcript"]["recall"]
        best = max(k_m, t_m, f_m)
        winner = "kestrel_v2" if k_m >= best - 1e-6 else ("tfidf" if t_m >= f_m else "transcript")
        if k_m >= best - 1e-6:
            wins += 1
        print(
            f"{scen:<14} | {k_m:.3f} / {k_r:.3f} ({arms['kestrel_v2']['avg_ms']:.2f}ms) | "
            f"{t_m:.3f} / {t_r:.3f}      | {f_m:.3f} / {f_r:.3f}      | {winner}"
        )
    print(f"\nKestrel v2 won or tied {wins}/{len(res)} scenario families (v0.5 won 1/8).")


if __name__ == "__main__":
    main()
