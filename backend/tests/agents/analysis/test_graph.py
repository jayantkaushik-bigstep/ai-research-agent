"""Analysis graph nodes (RP-36), without a database. The full graph against Postgres, including
"stale after a section edit", is in tests/db/test_analysis.py.

Cases:
- validate_refs keeps an item whose refs resolve (ids and labels trimmed and de-duplicated) and
  drops one with an unknown section id, an unknown label, a label its sections don't cite, no
  section ids, no labels or blank text; at most MAX_ITEMS survive per category.
- Labels are limited to positive / neutral / negative: a section answer with another label is
  retried once, then the section is listed as missing (never stored); a valid retry is kept.
- A source batch keeps only its own labels, once each; a label the model skipped is missing.
- A failed provider call degrades without a retry: overall is None and listed as missing.
- report_hash changes with a section's content, version or cited labels, not otherwise.
"""

import uuid

import pytest

from app.agents.analysis import graph
from app.agents.analysis.schemas import (
    Missing,
    OverallAnswer,
    RecommendationItem,
    RecommendationsAnswer,
    ReportSnapshot,
    SectionSnapshot,
    SentimentAnswer,
    SourceSentiment,
    SourceSentimentAnswers,
    SourceSnapshot,
)
from app.agents.analysis.store import report_hash
from tests.agents.analysis.fakes import install, sequence

A, B = uuid.uuid4(), uuid.uuid4()


def _snapshot(**changes: object) -> ReportSnapshot:
    sections = [
        SectionSnapshot(
            id=A,
            position=0,
            title="Market",
            content="Sales grew [1].",
            version=1,
            status="ready",
            source_labels=["S1"],
        ),
        SectionSnapshot(
            id=B,
            position=1,
            title="Risks",
            content="Costs rose [2].",
            version=1,
            status="ready",
            source_labels=["S2"],
        ),
    ]
    sections[0] = sections[0].model_copy(update=changes)
    sources = [
        SourceSnapshot(label=f"S{n}", url=f"https://example.test/{n}", domain="example.test")
        for n in (1, 2)
    ]
    return ReportSnapshot(report_id=uuid.uuid4(), topic="EVs", sections=sections, sources=sources)


def _item(section_ids: list[str], labels: list[str], text: str = "Do it") -> RecommendationItem:
    return RecommendationItem(text=text, section_ids=section_ids, source_labels=labels)


@pytest.mark.parametrize(
    "item",
    [
        _item([str(uuid.uuid4())], ["S1"]),  # unknown section id
        _item([str(A)], ["S9"]),  # unknown label
        _item([str(A)], ["S2"]),  # S2 exists but section A doesn't cite it
        _item([], ["S1"]),
        _item([str(A)], []),
        _item([str(A)], ["S1"], text="  "),
    ],
    ids=[
        "unknown-section",
        "unknown-label",
        "label-not-cited",
        "no-sections",
        "no-labels",
        "blank",
    ],
)
def test_validate_refs_drops_items_with_bad_refs(item: RecommendationItem) -> None:
    good = _item([f" {A} ", str(B), str(A)], ["S2", "S1 ", "S1"], text=" Keep ")
    answer = RecommendationsAnswer(takeaways=[item, good], risks=[item])

    kept, dropped = graph.validate_refs(answer, _snapshot())

    assert dropped == 2
    assert kept.takeaways == [_item([str(A), str(B)], ["S2", "S1"], text="Keep")]
    assert kept.risks == kept.opportunities == kept.next_steps == []


def test_validate_refs_keeps_at_most_max_items() -> None:
    answer = RecommendationsAnswer(
        next_steps=[_item([str(A)], ["S1"], text=f"{i}") for i in range(9)]
    )

    kept, dropped = graph.validate_refs(answer, _snapshot())

    assert [i.text for i in kept.next_steps] == [str(i) for i in range(graph.MAX_ITEMS)]
    assert dropped == 0


def _section_task() -> graph.SectionTask:
    return {"report_id": "r1", "topic": "EVs", "section": _snapshot().sections[0]}


async def test_section_label_outside_the_set_is_never_stored(monkeypatch) -> None:
    mixed = {"sentiment": "mixed", "rationale": "both"}
    calls = install(monkeypatch, {SentimentAnswer: sequence(mixed, mixed)})

    out = await graph.section_sentiment(_section_task())

    assert out == {"missing": [Missing(part=f"section:{A}", reason=graph.MALFORMED)]}
    assert [(name, tier) for name, tier, _ in calls] == [("SentimentAnswer", "fast")] * 2
    assert "<topic>EVs</topic>" in calls[0][2]
    assert "Sales grew [1]." in calls[0][2]


async def test_section_label_retry_with_a_valid_label_is_kept(monkeypatch) -> None:
    install(
        monkeypatch,
        {
            SentimentAnswer: sequence(
                {"sentiment": "Mixed", "rationale": "x"},
                {"sentiment": "negative", "rationale": "Costs rose."},
            )
        },
    )

    out = await graph.section_sentiment(_section_task())

    assert out["section_sentiments"][0].model_dump() == {
        "section_id": str(A),
        "sentiment": "negative",
        "rationale": "Costs rose.",
    }


async def test_source_batch_keeps_only_its_own_labels(monkeypatch) -> None:
    answer = {
        "sources": [
            {"label": "S1 ", "sentiment": "positive", "rationale": "upbeat"},
            {"label": "S1", "sentiment": "negative", "rationale": "repeat"},
            {"label": "S9", "sentiment": "neutral", "rationale": "invented"},
        ]
    }
    calls = install(monkeypatch, {SourceSentimentAnswers: sequence(answer)})
    sources = [s.model_copy(update={"claims": ["<b>page</b>"]}) for s in _snapshot().sources]

    out = await graph.source_sentiment({"report_id": "r1", "topic": "EVs", "sources": sources})

    assert out == {
        "source_sentiments": [
            SourceSentiment(label="S1", sentiment="positive", rationale="upbeat")
        ],
        "missing": [
            Missing(part="source:S2", reason="the model returned no sentiment for this source")
        ],
    }
    assert calls[0][1] == "fast"
    assert "&lt;b&gt;page&lt;/b&gt;" in calls[0][2]  # source text is escaped data


async def test_failed_overall_call_degrades_without_retry(monkeypatch) -> None:
    calls = install(monkeypatch, {OverallAnswer: sequence(RuntimeError("429"))})
    state: graph.AnalysisState = {"report_id": "r1", "snapshot": _snapshot()}

    out = await graph.overall_sentiment(state)

    assert out == {
        "overall": None,
        "missing": [Missing(part="overall", reason="the model call failed (RuntimeError)")],
    }
    assert [(name, tier) for name, tier, _ in calls] == [("OverallAnswer", "strong")]


@pytest.mark.parametrize(
    "change",
    [{"content": "Sales fell [1]."}, {"version": 2}, {"source_labels": ["S1", "S2"]}],
    ids=["content", "version", "labels"],
)
def test_report_hash_changes_with_a_section_edit(change: dict[str, object]) -> None:
    base = _snapshot()
    same = base.model_copy(update={"report_id": uuid.uuid4()})

    assert report_hash(same) == report_hash(base)
    assert report_hash(_snapshot(**change)) != report_hash(base)
