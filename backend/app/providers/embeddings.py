"""Text embeddings (RP-8).

`get_embedder()` returns the configured embedder:

- `fastembed` (default): `BAAI/bge-small-en-v1.5` through fastembed's ONNX runtime, so no torch,
  a small image and low RAM. The model (~67 MB) is downloaded **once**, ahead of time, with
  `make embedding-model` (or `python -m app.providers.embeddings`), into a persistent cache
  (`EMBEDDING_CACHE_DIR`, default `data/fastembed/` in the repo). Requests only ever load it
  from that cache (`local_files_only=True`): if it's missing they fail at once with
  `EmbeddingModelMissing` instead of downloading mid-request. Loaded lazily, once per process.
- `fake`: deterministic, offline vectors for tests and keyless runs (not allowed in prod).

The model is a constant, not a setting: it fixes the `vector(384)` column in `kb_chunks`, and
changing it is a one-way door (a migration plus re-embedding every report).

fastembed is CPU-bound and synchronous, so the async methods run it in a worker thread.
"""

import asyncio
import hashlib
import math
import threading
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Protocol

from fastembed import TextEmbedding

from app.config import REPO_ROOT, Settings, get_settings
from app.db.models import EMBEDDING_DIM

EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
BATCH_SIZE = 64
DEFAULT_CACHE_DIR = REPO_ROOT / "data" / "fastembed"

Vector = list[float]


class EmbeddingModelMissing(RuntimeError):
    """The model isn't in the local cache. Run `make embedding-model` once to download it."""


class Embedder(Protocol):
    dim: int

    def embed_documents(self, texts: Sequence[str]) -> list[Vector]: ...

    def embed_query(self, text: str) -> Vector: ...

    async def aembed_documents(self, texts: Sequence[str]) -> list[Vector]: ...

    async def aembed_query(self, text: str) -> Vector: ...


def _check_batch(texts: Sequence[str]) -> list[str]:
    if isinstance(texts, str):  # a str is a Sequence[str]: it would embed one vector per char
        raise TypeError("embed_documents takes a list of texts, not a single string")
    return list(texts)


class _AsyncMixin:
    async def aembed_documents(self, texts: Sequence[str]) -> list[Vector]:
        return await asyncio.to_thread(self.embed_documents, texts)  # type: ignore[attr-defined]

    async def aembed_query(self, text: str) -> Vector:
        return await asyncio.to_thread(self.embed_query, text)  # type: ignore[attr-defined]


class FastEmbedder(_AsyncMixin):
    """bge-small via fastembed, loaded from the local cache on first use."""

    dim = EMBEDDING_DIM

    def __init__(self, cache_dir: Path | str = DEFAULT_CACHE_DIR) -> None:
        self._cache_dir = str(cache_dir)
        self._model: TextEmbedding | None = None
        self._lock = threading.Lock()

    def _get_model(self) -> TextEmbedding:
        with self._lock:  # two threads must not load the model twice
            if self._model is None:
                try:
                    self._model = TextEmbedding(
                        EMBEDDING_MODEL, cache_dir=self._cache_dir, local_files_only=True
                    )
                except Exception as exc:  # fastembed raises ValueError when files are missing
                    raise EmbeddingModelMissing(
                        f"Embedding model {EMBEDDING_MODEL} is not in {self._cache_dir}. "
                        "Run `make embedding-model` once to download it."
                    ) from exc
            return self._model

    def embed_documents(self, texts: Sequence[str]) -> list[Vector]:
        batch = _check_batch(texts)
        if not batch:
            return []
        vectors = self._get_model().passage_embed(batch, batch_size=BATCH_SIZE)
        return [self._checked(v.tolist()) for v in vectors]

    def embed_query(self, text: str) -> Vector:
        (vector,) = self._get_model().query_embed(text)
        return self._checked(vector.tolist())

    def _checked(self, vector: Vector) -> Vector:
        if len(vector) != self.dim:  # guards the vector(384) column
            raise ValueError(f"Embedding has {len(vector)} dimensions, expected {self.dim}")
        return vector


class FakeEmbedder(_AsyncMixin):
    """Deterministic unit vectors derived from a hash of the text. Same text, same vector."""

    dim = EMBEDDING_DIM

    def embed_documents(self, texts: Sequence[str]) -> list[Vector]:
        return [self._vector(t) for t in _check_batch(texts)]

    def embed_query(self, text: str) -> Vector:
        return self._vector(text)

    def _vector(self, text: str) -> Vector:
        raw: list[float] = []
        counter = 0
        while len(raw) < self.dim:
            digest = hashlib.sha256(f"{counter}:{text}".encode()).digest()
            raw += [(b - 127.5) / 127.5 for b in digest]
            counter += 1
        raw = raw[: self.dim]
        norm = math.sqrt(sum(x * x for x in raw)) or 1.0
        return [x / norm for x in raw]


def cache_dir(settings: Settings | None = None) -> Path:
    s = settings or get_settings()
    return Path(s.embedding_cache_dir) if s.embedding_cache_dir else DEFAULT_CACHE_DIR


def download_model(settings: Settings | None = None) -> Path:
    """Download the model into the cache (network). Safe to rerun; a cached model is reused."""
    target = cache_dir(settings)
    target.mkdir(parents=True, exist_ok=True)
    TextEmbedding(EMBEDDING_MODEL, cache_dir=str(target))
    return target


def get_embedder(settings: Settings | None = None) -> Embedder:
    s = settings or get_settings()
    return _embedder(s.embedding_provider, str(cache_dir(s)))


@lru_cache
def _embedder(provider: str, cache_path: str) -> Embedder:
    """One embedder per process and config, so the model is loaded once."""
    if provider == "fake":
        return FakeEmbedder()
    return FastEmbedder(cache_path)


if __name__ == "__main__":
    print(f"Embedding model {EMBEDDING_MODEL} ready in {download_model()}")
