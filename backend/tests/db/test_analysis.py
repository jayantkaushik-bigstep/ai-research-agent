"""The analysis graph (RP-36) end to end against the migrated test database, with a fake LLM.

Cases:
- A run analyses only completed sections and only the labelled sources they cite (an uncited
  label and an unlabelled source never reach a prompt), uses the fast tier for section/source
  sentiment and the strong tier for overall and recommendations, drops a recommendation citing
  a source its section doesn't cite, shows a source only through claims of the current section
  version, lists a cited source no claim cites as missing, and
  stores the result with the current `report_hash`.
- `latest_analysis` is fresh after the run and stale after a section edit.
- Another user's report → `ReportNotFound` (Contract 3); no completed section →
  `NothingToAnalyse` before any LLM call.
"""

import uuid

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.analysis import graph
from app.agents.analysis.schemas import (
    OverallAnswer,
    RecommendationsAnswer,
    SentimentAnswer,
    SourceSentimentAnswers,
)
from app.agents.analysis.store import latest_analysis, load_snapshot, report_hash
from app.db.models import (
    Analysis,
    Claim,
    PipelineVersion,
    Report,
    Section,
    SectionSource,
    SectionStatus,
    Source,
)
from app.quota import ReportNotFound
from tests.agents.analysis.fakes import install


async def _report(s: AsyncSession, user_id: uuid.UUID) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """Sections: Market (ready, version 2, cites S1 S2 and an unlabelled source, plus an old
    version-1 claim), Risks (weak, links S2 S4, claims only S2), Outlook (insufficient_sources,
    empty). S3 is labelled but uncited."""
    report_id = await s.scalar(
        insert(Report)
        .values(user_id=user_id, topic="EVs", thread_id=uuid.uuid4().hex, pipeline_version="v2")
        .returning(Report.id)
    )
    sources = {}
    for key, label in [("S1", "S1"), ("S2", "S2"), ("S3", "S3"), ("S4", "S4"), ("bad", None)]:
        sources[key] = await s.scalar(
            insert(Source)
            .values(
                report_id=report_id,
                label=label,
                url=f"https://example.test/{report_id}/{key}",
                domain="example.test",
                fetched_ok=label is not None,
            )
            .returning(Source.id)
        )
    sections = []
    for position, (title, status, version, content, cites, claims) in enumerate(
        [
            (
                "Market",
                SectionStatus.ready,
                2,
                "Sales grew [1]. Prices fell [2].",
                ["S1", "S2", "bad"],
                [(2, "Sales grew.", "S1"), (2, "Prices fell.", "S2"), (1, "Old claim.", "S1")],
            ),
            (
                "Risks",
                SectionStatus.weak,
                1,
                "Costs rose [2] [4].",
                ["S2", "S4"],
                [(1, "Costs rose.", "S2")],
            ),
            ("Outlook", SectionStatus.insufficient_sources, 1, "", [], []),
        ]
    ):
        section_id = await s.scalar(
            insert(Section)
            .values(
                report_id=report_id,
                position=position,
                title=title,
                status=status,
                version=version,
                content=content,
            )
            .returning(Section.id)
        )
        for key in cites:
            await s.execute(
                insert(SectionSource).values(section_id=section_id, source_id=sources[key])
            )
        for claim_version, sentence, key in claims:
            await s.execute(
                insert(Claim).values(
                    section_id=section_id,
                    section_version=claim_version,
                    sentence=sentence,
                    source_id=sources[key],
                )
            )
        sections.append(section_id)
    await s.commit()
    return report_id, sections


async def test_run_stores_a_validated_analysis_that_goes_stale_after_an_edit(
    sessions: async_sessionmaker, user: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with sessions() as s:
        report_id, (market, risks, _outlook) = await _report(s, user)
    calls = install(
        monkeypatch,
        {
            SentimentAnswer: lambda text: {
                "sentiment": "positive" if "Market" in text else "negative",
                "rationale": "r",
            },
            SourceSentimentAnswers: lambda _text: {
                "sources": [
                    {"label": "S1", "sentiment": "positive", "rationale": "up"},
                    {"label": "S2", "sentiment": "negative", "rationale": "down"},
                ]
            },
            OverallAnswer: lambda _text: {"sentiment": "neutral", "justification": "Mixed."},
            RecommendationsAnswer: lambda _text: {
                "takeaways": [
                    {"text": "Growth", "section_ids": [str(market)], "source_labels": ["S1"]},
                    {"text": "Bad ref", "section_ids": [str(risks)], "source_labels": ["S1"]},
                ],
                "risks": [{"text": "Costs", "section_ids": [str(risks)], "source_labels": ["S4"]}],
            },
        },
    )

    out = await graph.build_analysis_graph(sessions).ainvoke(
        {"report_id": str(report_id), "user_id": str(user)}
    )

    result = out["result"].model_dump(mode="json")
    assert result == {
        "sections": [
            {"section_id": str(market), "sentiment": "positive", "rationale": "r"},
            {"section_id": str(risks), "sentiment": "negative", "rationale": "r"},
        ],
        "sources": [
            {"label": "S1", "sentiment": "positive", "rationale": "up"},
            {"label": "S2", "sentiment": "negative", "rationale": "down"},
        ],
        "overall": {"sentiment": "neutral", "justification": "Mixed."},
        "recommendations": {
            "takeaways": [
                {"text": "Growth", "section_ids": [str(market)], "source_labels": ["S1"]}
            ],
            "opportunities": [],
            "risks": [{"text": "Costs", "section_ids": [str(risks)], "source_labels": ["S4"]}],
            "next_steps": [],
        },
        "missing": [{"part": "source:S4", "reason": graph.NO_CLAIMS}],
        "dropped_items": 1,
    }
    assert sorted((name, tier) for name, tier, _ in calls) == [
        ("OverallAnswer", "strong"),
        ("RecommendationsAnswer", "strong"),
        ("SentimentAnswer", "fast"),
        ("SentimentAnswer", "fast"),
        ("SourceSentimentAnswers", "fast"),
    ]
    assert not any("S3" in t or "Outlook" in t or "Old claim" in t for _, _, t in calls)
    source_prompt = next(t for name, _, t in calls if name == "SourceSentimentAnswers")
    assert "- Sales grew." in source_prompt and "- Costs rose." in source_prompt

    async with sessions() as s:
        row = await s.scalar(select(Analysis).where(Analysis.report_id == report_id))
        assert row is not None
        assert (str(row.id), row.report_hash, row.result) == (
            out["analysis_id"],
            out["report_hash"],
            result,
        )
        assert row.report_hash == report_hash(await load_snapshot(s, user, report_id))
        latest = await latest_analysis(s, user, report_id)
        assert latest is not None and latest.analysis.id == row.id and not latest.stale

        await s.execute(
            update(Section)
            .where(Section.id == risks)
            .values(content="Costs fell [2].", version=Section.version + 1)
        )
        await s.commit()
        latest = await latest_analysis(s, user, report_id)
        assert latest is not None and latest.stale


async def test_foreign_or_unfinished_report_is_refused_before_any_llm_call(
    sessions: async_sessionmaker, user: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = install(monkeypatch, {})
    async with sessions() as s:
        report_id, _ = await _report(s, user)
        empty = await s.scalar(
            insert(Report)
            .values(
                user_id=user,
                topic="EVs",
                thread_id=uuid.uuid4().hex,
                pipeline_version=PipelineVersion.v2,
            )
            .returning(Report.id)
        )
        await s.execute(insert(Section).values(report_id=empty, position=0, title="Pending"))
        await s.commit()
        stranger = uuid.uuid4()
        with pytest.raises(ReportNotFound):
            await latest_analysis(s, stranger, report_id)

    analysis = graph.build_analysis_graph(sessions)
    with pytest.raises(ReportNotFound):
        await analysis.ainvoke({"report_id": str(report_id), "user_id": str(stranger)})
    with pytest.raises(graph.NothingToAnalyse):
        await analysis.ainvoke({"report_id": str(empty), "user_id": str(user)})
    assert calls == []
