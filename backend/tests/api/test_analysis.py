"""Analysis API (RP-37) against the throwaway test Postgres + Redis (`make test-deps`).

Uses the API test app and fake queue (`tests/api/conftest.py`). Analyses are stored
through the analysis graph's own `store.save_analysis`, so the API reads what the graph writes.

Covered here:
- `POST`: accepted (202) on a written report (`awaiting_feedback`, `done`): one `run_analysis`
  job under the report's fixed job id, one analysis counted, the report's status unchanged;
  wrong state → 409 even with completed sections; no completed section → 409; one already
  queued or running → 409, not counted, and accepted again once it ended; over
  `ANALYSES_PER_DAY` → 429 with `reset_at`; enqueue failure → 503 with the analysis given back
- `GET`: null before any analysis; the newest analysis in the public shape (missing parts
  included); `stale` false until a section changes, then true
Also covered in `test_reports.py`: unknown or foreign report → 404 on both endpoints; the global
LLM budget → 429 with nothing counted.
"""

import uuid
from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import Engine, select, update

from app.agents.analysis import schemas as graph
from app.agents.analysis import store
from app.db.models import Report, ReportStatus, Section, SectionStatus, Usage
from app.deps import LOCAL_USER_ID
from app.quota import next_reset
from app.worker.queue import RUN_ANALYSIS, analysis_job_id
from tests.api.conftest import Api, _api, _settings
from tests.api.test_reports import _assembled_report, _status

ANALYSABLE = [ReportStatus.awaiting_feedback, ReportStatus.done]


def _complete(engine: Engine, *section_ids: uuid.UUID) -> None:
    with engine.begin() as conn:
        conn.execute(
            update(Section).where(Section.id.in_(section_ids)).values(status=SectionStatus.ready)
        )


def _written_report(engine: Engine, user_id: uuid.UUID, status: ReportStatus) -> dict[str, Any]:
    """`_assembled_report` with both sections completed."""
    report = _assembled_report(engine, user_id, status)
    _complete(engine, report["first"], report["second"])
    return report


def _analyses_used(engine: Engine) -> int:
    with engine.connect() as conn:
        used = conn.scalar(select(Usage.analyses).where(Usage.user_id == LOCAL_USER_ID))
    return used or 0


async def _save(api: Api, report_id: uuid.UUID, result: graph.AnalysisResult) -> uuid.UUID:
    """Store an analysis as the graph does: against the report's current hash."""
    async with api.app.state.sessionmaker() as session:
        snapshot = await store.load_snapshot(session, LOCAL_USER_ID, report_id)
        return await store.save_analysis(session, report_id, store.report_hash(snapshot), result)


# ----------------------------------------------------------------------------------- POST


@pytest.mark.parametrize("status", ANALYSABLE)
async def test_post_queues_the_analysis_and_counts_it(
    api: Api, engine: Engine, local_user: uuid.UUID, status: ReportStatus
) -> None:
    report = _written_report(engine, local_user, status)

    response = await api.client.post(f"/api/reports/{report['id']}/analysis")

    assert (response.status_code, response.content) == (202, b"")
    args = (str(report["id"]), str(LOCAL_USER_ID))
    assert api.queue.jobs == [(RUN_ANALYSIS, args, f"analysis:{report['id']}")]
    assert _analyses_used(engine) == 1
    assert _status(engine, report["id"]) == status


async def test_post_in_the_wrong_state_is_409_even_with_completed_sections(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    for status in (s for s in ReportStatus if s not in ANALYSABLE):
        report = _written_report(engine, local_user, status)

        response = await api.client.post(f"/api/reports/{report['id']}/analysis")

        assert response.status_code == 409, status
        assert response.json()["error"] == (
            "The report can be analysed once it is written and not being revised."
        )
        assert _status(engine, report["id"]) == status
    assert api.queue.jobs == []
    assert _analyses_used(engine) == 0


async def test_post_without_a_completed_section_is_409(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    pending = _assembled_report(engine, local_user, ReportStatus.awaiting_feedback)
    blank = _assembled_report(engine, local_user, ReportStatus.done)
    _complete(engine, blank["first"])
    with engine.begin() as conn:  # completed but empty: nothing to analyse either
        conn.execute(update(Section).where(Section.id == blank["first"]).values(content="  \n"))

    for report in (pending, blank):
        response = await api.client.post(f"/api/reports/{report['id']}/analysis")

        assert response.status_code == 409
        assert response.json()["error"] == "The report has no completed section to analyse yet."
    assert api.queue.jobs == []
    assert _analyses_used(engine) == 0

    _complete(engine, pending["first"])  # one completed section is enough
    response = await api.client.post(f"/api/reports/{pending['id']}/analysis")
    assert response.status_code == 202


async def test_post_over_the_daily_cap_is_429_with_reset_at(
    engine: Engine, database_url: str, redis_url: str, local_user: uuid.UUID
) -> None:
    report = _written_report(engine, local_user, ReportStatus.done)
    async with _api(_settings(database_url, redis_url, analyses_per_day=1)) as api:
        accepted = await api.client.post(f"/api/reports/{report['id']}/analysis")
        api.queue.jobs.clear()  # that job ended: only the cap can refuse the next one
        refused = await api.client.post(f"/api/reports/{report['id']}/analysis")

    assert (accepted.status_code, refused.status_code) == (202, 429)
    body = refused.json()
    assert body["error"] == "Daily analysis limit reached"
    assert datetime.fromisoformat(body["reset_at"]) == next_reset()
    assert int(refused.headers["Retry-After"]) > 0
    assert api.queue.jobs == []
    assert _analyses_used(engine) == 1


async def test_post_while_an_analysis_is_queued_or_running_is_409_and_not_counted(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report = _written_report(engine, local_user, ReportStatus.done)
    url = f"/api/reports/{report['id']}/analysis"
    assert (await api.client.post(url)).status_code == 202

    again = await api.client.post(url)  # the first job is still queued (or running)

    assert again.status_code == 409
    assert again.json()["error"] == "An analysis of this report is already running."
    assert len(api.queue.jobs) == 1
    assert _analyses_used(engine) == 1

    api.queue.jobs.clear()  # the job ended (it keeps no result, so its id is free again)
    assert (await api.client.post(url)).status_code == 202
    assert _analyses_used(engine) == 2
    assert api.queue.jobs[0][2] == analysis_job_id(report["id"])


async def test_post_enqueue_failure_is_503_and_gives_the_analysis_back(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report = _written_report(engine, local_user, ReportStatus.awaiting_feedback)
    api.queue.fail = True

    response = await api.client.post(f"/api/reports/{report['id']}/analysis")

    assert response.status_code == 503
    assert set(response.json()) == {"error", "request_id"}
    assert _analyses_used(engine) == 0

    api.queue.fail = False  # the use was given back: the next request is counted from zero
    assert (await api.client.post(f"/api/reports/{report['id']}/analysis")).status_code == 202
    assert _analyses_used(engine) == 1


# ------------------------------------------------------------------------------------ GET


def _result(first: uuid.UUID, second: uuid.UUID) -> graph.AnalysisResult:
    item = graph.RecommendationItem(
        text="Watch tariffs.", section_ids=[str(second)], source_labels=["S1"]
    )
    return graph.AnalysisResult(
        sections=[
            graph.SectionSentiment(section_id=str(first), sentiment="positive", rationale="Works.")
        ],
        sources=[graph.SourceSentiment(label="S2", sentiment="neutral", rationale="Factual.")],
        overall=None,  # a part that failed: absent, and named in `missing`
        recommendations=graph.RecommendationsAnswer(risks=[item]),
        missing=[
            graph.Missing(part=f"section:{second}", reason="No answer"),
            graph.Missing(part="overall", reason="No answer"),
        ],
        dropped_items=1,
    )


async def test_get_is_null_before_any_analysis(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report = _written_report(engine, local_user, ReportStatus.done)

    response = await api.client.get(f"/api/reports/{report['id']}/analysis")

    assert response.status_code == 200
    assert response.json() is None


async def test_get_returns_the_newest_analysis_in_the_public_shape(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report = _written_report(engine, local_user, ReportStatus.done)
    first, second = report["first"], report["second"]
    await _save(api, report["id"], graph.AnalysisResult())
    newest = await _save(api, report["id"], _result(first, second))

    response = await api.client.get(f"/api/reports/{report['id']}/analysis")

    assert response.status_code == 200
    body = response.json()
    assert datetime.fromisoformat(body.pop("created_at"))
    assert body == {
        "id": str(newest),
        "stale": False,
        "overall": None,
        "sections": [{"section_id": str(first), "sentiment": "positive", "rationale": "Works."}],
        "sources": [{"label": "S2", "sentiment": "neutral", "rationale": "Factual."}],
        "recommendations": {
            "takeaways": [],
            "opportunities": [],
            "risks": [
                {"text": "Watch tariffs.", "section_ids": [str(second)], "source_labels": ["S1"]}
            ],
            "next_steps": [],
        },
        "missing": [
            {"part": f"section:{second}", "reason": "No answer"},
            {"part": "overall", "reason": "No answer"},
        ],
        "dropped_items": 1,
    }


async def test_get_is_stale_once_a_section_changes(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report = _written_report(engine, local_user, ReportStatus.awaiting_feedback)
    await _save(api, report["id"], _result(report["first"], report["second"]))
    url = f"/api/reports/{report['id']}/analysis"
    assert (await api.client.get(url)).json()["stale"] is False

    with engine.begin() as conn:  # a revision of the second section (as assemble writes it)
        conn.execute(
            update(Section)
            .where(Section.id == report["second"])
            .values(content="Costs fell. [1]", version=Section.version + 1)
        )
    with engine.connect() as conn:  # the report row itself is untouched
        assert conn.scalar(select(Report.status).where(Report.id == report["id"])) == (
            ReportStatus.awaiting_feedback
        )

    assert (await api.client.get(url)).json()["stale"] is True

    # A fresh analysis of the edited report is current again.
    await _save(api, report["id"], graph.AnalysisResult())
    assert (await api.client.get(url)).json()["stale"] is False


async def test_get_analysis_of_another_users_report_is_404_even_when_analysed(
    api: Api, engine: Engine, local_user: uuid.UUID, other_user: uuid.UUID
) -> None:
    theirs = _written_report(engine, other_user, ReportStatus.done)
    async with api.app.state.sessionmaker() as session:
        snapshot = await store.load_snapshot(session, other_user, theirs["id"])
        await store.save_analysis(
            session, theirs["id"], store.report_hash(snapshot), graph.AnalysisResult()
        )

    response = await api.client.get(f"/api/reports/{theirs['id']}/analysis")

    assert response.status_code == 404
    assert response.json()["error"] == "Not found"
