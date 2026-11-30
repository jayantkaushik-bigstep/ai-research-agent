"""Embeddings (RP-8).

The real-model tests run bge-small locally from `data/fastembed/`. If it isn't there yet the
module fixture downloads it once (~67 MB), like `make embedding-model`; after that the tests are
offline. CI should cache `data/fastembed/`.
"""

import math
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest

from app.config import Settings
from app.db.models import EMBEDDING_DIM
from app.providers import embeddings
from app.providers.embeddings import (
    EmbeddingModelMissing,
    FakeEmbedder,
    FastEmbedder,
    download_model,
    get_embedder,
)


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


@pytest.fixture(autouse=True)
def _fresh_embedders() -> Iterator[None]:
    embeddings._embedder.cache_clear()
    yield
    embeddings._embedder.cache_clear()


@pytest.fixture(scope="module")
def real() -> FastEmbedder:
    download_model(Settings(_env_file=None))  # no-op when already cached
    return FastEmbedder()


# ---------------------------------------------------------------- real model


def test_real_model_dimension_and_repeatability(real: FastEmbedder) -> None:
    first = real.embed_query("electric two-wheelers in India")
    assert len(first) == EMBEDDING_DIM
    assert first == real.embed_query("electric two-wheelers in India")
    docs = real.embed_documents(["battery swapping", "charging stations", "subsidy policy"])
    assert [len(d) for d in docs] == [EMBEDDING_DIM] * 3
    assert math.isclose(sum(x * x for x in first), 1.0, rel_tol=1e-3)  # normalized


def test_real_model_ranks_related_text_higher(real: FastEmbedder) -> None:
    query = real.embed_query("How long does an electric scooter battery last?")
    related, unrelated = real.embed_documents(
        [
            "Lithium-ion batteries in e-scooters usually last three to five years.",
            "Add the flour and bake the chocolate cake for forty minutes.",
        ]
    )
    assert cosine(query, related) > cosine(query, unrelated) + 0.1


async def test_real_model_async(real: FastEmbedder) -> None:
    assert await real.aembed_query("x") == real.embed_query("x")
    assert len(await real.aembed_documents(["a", "b"])) == 2


# ---------------------------------------------------------------- loading behaviour


class _CountingModel:
    instances = 0

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        time.sleep(0.05)  # widen the race window so a missing lock would load twice
        type(self).instances += 1

    def passage_embed(self, texts: list[str], batch_size: int) -> list[np.ndarray]:
        return [np.zeros(EMBEDDING_DIM) for _ in texts]

    def query_embed(self, text: str) -> list[np.ndarray]:
        return [np.zeros(EMBEDDING_DIM)]


def test_model_loads_lazily_and_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _CountingModel.instances = 0
    monkeypatch.setattr(embeddings, "TextEmbedding", _CountingModel)
    embedder = FastEmbedder()
    assert _CountingModel.instances == 0  # nothing loaded at construction
    assert embedder.embed_documents([]) == []  # nor for an empty batch
    assert _CountingModel.instances == 0

    threads = [threading.Thread(target=embedder.embed_query, args=("q",)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert _CountingModel.instances == 1


def test_missing_model_fails_fast_without_downloading(tmp_path: Path) -> None:
    started = time.monotonic()
    with pytest.raises(EmbeddingModelMissing, match="make embedding-model"):
        FastEmbedder(tmp_path / "empty-cache").embed_query("q")
    assert time.monotonic() - started < 5  # no network retries


@pytest.mark.parametrize("embedder", [FakeEmbedder(), FastEmbedder()], ids=["fake", "fastembed"])
def test_single_string_batch_is_rejected(embedder: FakeEmbedder | FastEmbedder) -> None:
    with pytest.raises(TypeError, match="not a single string"):
        embedder.embed_documents("hello")  # type: ignore[arg-type]


def test_wrong_dimension_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    class WrongDim(_CountingModel):
        def query_embed(self, text: str) -> list[np.ndarray]:
            return [np.zeros(EMBEDDING_DIM - 1)]

    monkeypatch.setattr(embeddings, "TextEmbedding", WrongDim)
    with pytest.raises(ValueError, match="expected 384"):
        FastEmbedder().embed_query("q")


# ---------------------------------------------------------------- fake and selection


async def test_fake_embedder_is_deterministic_unit_length_and_offline() -> None:
    fake = FakeEmbedder()
    a, b = fake.embed_documents(["alpha", "beta"])
    assert len(a) == EMBEDDING_DIM
    assert a == fake.embed_query("alpha") == await fake.aembed_query("alpha")
    assert a != b
    assert math.isclose(sum(x * x for x in a), 1.0, rel_tol=1e-9)
    assert fake.embed_documents([]) == []
    assert await fake.aembed_documents(["alpha"]) == [a]


@pytest.mark.parametrize(("provider", "cls"), [("fake", FakeEmbedder), ("fastembed", FastEmbedder)])
def test_get_embedder_selects_and_reuses(provider: str, cls: type) -> None:
    settings = Settings(_env_file=None, embedding_provider=provider)
    embedder = get_embedder(settings)
    assert isinstance(embedder, cls)
    assert get_embedder(settings) is embedder  # one per process, so the model loads once
