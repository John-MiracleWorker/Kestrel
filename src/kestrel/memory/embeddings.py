"""Lightweight, pluggable text embedders for hybrid SQLite memory search."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

import httpx
import numpy as np

_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]{2,}")


@runtime_checkable
class Embedder(Protocol):
    model_name: str
    dimension: int

    def embed(self, text: str) -> np.ndarray:
        """Return a 1-D L2-normalized float32 vector."""
        ...

    def embed_batch(self, texts: Sequence[str]) -> list[np.ndarray]:
        ...


def normalize_vector(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    if not math.isfinite(norm) or norm < 1e-12:
        return np.zeros_like(arr, dtype=np.float32)
    return (arr / norm).astype(np.float32)


class DeterministicHashEmbedder:
    """Zero-dependency hashed word + character-trigram embedder for tests and offline use."""

    def __init__(self, dimension: int = 384) -> None:
        self.model_name = f"kestrel-hash-{dimension}"
        self.dimension = dimension

    def embed(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dimension, dtype=np.float32)
        tokens = _TOKEN_RE.findall(text.lower())
        if not tokens:
            return vec
        for tok in tokens:
            self._accum(vec, f"w:{tok}", 1.5)
            padded = f"^{tok}$"
            for i in range(max(0, len(padded) - 2)):
                self._accum(vec, f"g:{padded[i : i + 3]}", 0.35)
        for i in range(len(tokens) - 1):
            self._accum(vec, f"b:{tokens[i]}_{tokens[i + 1]}", 1.0)
        return normalize_vector(vec)

    def embed_batch(self, texts: Sequence[str]) -> list[np.ndarray]:
        return [self.embed(t) for t in texts]

    def _accum(self, vec: np.ndarray, feature: str, weight: float) -> None:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % self.dimension
        sign = 1.0 if (digest[4] & 1) else -1.0
        vec[idx] += sign * weight


class FastEmbedder:
    """ONNX-based local dense embedder via fastembed (~60 MB, no PyTorch)."""

    def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5", dimension: int = 384) -> None:
        self.model_name = model_name
        self.dimension = dimension
        self._model: Any | None = None

    def _load(self) -> Any:
        if self._model is None:
            from fastembed import TextEmbedding

            self._model = TextEmbedding(model_name=self.model_name)
        return self._model

    def embed(self, text: str) -> np.ndarray:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: Sequence[str]) -> list[np.ndarray]:
        if not texts:
            return []
        model = self._load()
        out = [normalize_vector(np.asarray(v, dtype=np.float32)) for v in model.embed(list(texts))]
        if out:
            self.dimension = int(out[0].shape[0])
        return out


class OpenAICompatEmbedder:
    """Calls any OpenAI-compatible /embeddings endpoint (Ollama, LM Studio, OpenAI)."""

    def __init__(
        self,
        *,
        base_url: str,
        model_name: str,
        api_key: str | None = None,
        dimension: int = 768,
        timeout: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model_name = model_name
        self.api_key = api_key
        self.dimension = dimension
        self.timeout = timeout

    def embed(self, text: str) -> np.ndarray:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: Sequence[str]) -> list[np.ndarray]:
        if not texts:
            return []
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        resp = httpx.post(
            f"{self.base_url}/embeddings",
            headers=headers,
            json={"model": self.model_name, "input": list(texts)},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = sorted(resp.json()["data"], key=lambda item: item["index"])
        vecs = [normalize_vector(np.asarray(item["embedding"], dtype=np.float32)) for item in data]
        if vecs:
            self.dimension = int(vecs[0].shape[0])
        return vecs


def make_embedder(
    kind: str,
    *,
    model_name: str = "BAAI/bge-small-en-v1.5",
    base_url: str | None = None,
    api_key: str | None = None,
) -> Embedder | None:
    if kind == "none":
        return None
    if kind == "hash":
        return DeterministicHashEmbedder()
    if kind == "fastembed":
        return FastEmbedder(model_name=model_name)
    if kind == "openai_compat":
        if not base_url:
            raise ValueError("openai_compat embedder requires embedding_base_url")
        return OpenAICompatEmbedder(base_url=base_url, model_name=model_name, api_key=api_key)
    raise ValueError(f"Unknown embedder kind: {kind}")
