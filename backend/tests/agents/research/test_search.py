"""search node (RP-11).

Behaviours (listed first, per testing rules; none fits an existing test: `tests/providers/
test_search.py` covers one provider call, these are about merging several queries):
- domain cap: at most 2 candidates per host, with `www.` folded into the bare host
- total cap: at most 8 candidates, taken round-robin so every query contributes
- dedupe across queries, after URL normalization; non-http(s) hits dropped
- every query of the section is searched, each asked for 8 results; logs carry no query or URL
- no hits from any query → no candidates (the read node then marks the section)
"""

import logging

import pytest

from app.agents.research.nodes import search
from app.agents.research.nodes.search import (
    MAX_CANDIDATES,
    RESULTS_PER_QUERY,
    search_section,
    select_candidates,
)
from app.agents.research.state import Candidate, OutlineSection
from app.providers.search import SearchHit


def hit(url: str, title: str = "t") -> SearchHit:
    return SearchHit(url=url, title=title, snippet="", provider="scripted")


class ScriptedSearch:
    """Returns fixed hits per query and records each call."""

    def __init__(self, results: dict[str, list[SearchHit]]) -> None:
        self.results = results
        self.calls: list[tuple[str, int]] = []

    async def search(self, query: str, k: int) -> list[SearchHit]:
        self.calls.append((query, k))
        return self.results.get(query, [])


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch):
    def install(results: dict[str, list[SearchHit]]) -> ScriptedSearch:
        fake = ScriptedSearch(results)
        monkeypatch.setattr(search, "get_search_provider", lambda: fake)
        return fake

    return install


def section(*queries: str) -> OutlineSection:
    return OutlineSection(id="sec1", title="Title", subtopics=["a", "b"], queries=list(queries))


async def test_every_query_searched_and_candidates_returned(
    provider, caplog: pytest.LogCaptureFixture
) -> None:
    fake = provider(
        {
            "q1": [hit("https://a.test/1", " A one "), hit("https://b.test/1", "")],
            "q2": [hit("https://c.test/1", "C one")],
        }
    )
    caplog.set_level(logging.DEBUG)
    out = await search_section({"section": section("q1", "q2"), "report_id": "r1"})
    # Logs carry ids and counts, never queries or URLs (Contract 6).
    assert "report_id=r1" in caplog.text
    assert not any(marker in caplog.text for marker in ("q1", "q2", ".test"))
    assert sorted(fake.calls) == [("q1", RESULTS_PER_QUERY), ("q2", RESULTS_PER_QUERY)]
    assert out["candidates"] == [
        Candidate(url="https://a.test/1", domain="a.test", title="A one"),
        Candidate(url="https://c.test/1", domain="c.test", title="C one"),
        Candidate(url="https://b.test/1", domain="b.test", title=None),
    ]


async def test_no_hits_gives_no_candidates(provider) -> None:
    provider({})
    assert await search_section({"section": section("q1", "q2")}) == {"candidates": []}


def test_domain_cap_folds_www() -> None:
    hits = [
        hit("https://www.a.test/1"),
        hit("https://a.test/2"),
        hit("https://A.test/3"),  # third on a.test: over the cap
        hit("https://b.test/1"),
        hit("https://sub.a.test/1"),  # another host, its own cap
    ]
    urls = [c.url for c in select_candidates([hits])]
    assert urls == ["https://www.a.test/1", "https://a.test/2", "https://b.test/1",
                    "https://sub.a.test/1"]  # fmt: skip


def test_total_cap_round_robin_across_queries() -> None:
    results = [[hit(f"https://q{q}-{i}.test/") for i in range(6)] for q in range(3)]
    candidates = select_candidates(results)
    assert len(candidates) == MAX_CANDIDATES
    assert [c.domain for c in candidates] == [
        "q0-0.test", "q1-0.test", "q2-0.test",
        "q0-1.test", "q1-1.test", "q2-1.test",
        "q0-2.test", "q1-2.test",
    ]  # fmt: skip


def test_dedupe_across_queries_after_normalization() -> None:
    results = [
        [hit("https://a.test/page/"), hit("ftp://a.test/file"), hit("not a url")],
        [hit("https://A.test/page?utm_source=x#top"), hit("https://b.test/x")],
    ]
    assert [c.url for c in select_candidates(results)] == [
        "https://a.test/page",
        "https://b.test/x",
    ]
