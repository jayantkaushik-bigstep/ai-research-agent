"""Kb ingest API (RP-56) against the throwaway test Postgres + Redis (`make test-deps`).

Uses the API test app and fake queue (`tests/api/conftest.py`). The job itself (chunking,
embedding, setting `kb_ingested`) is covered in `tests/worker/test_jobs.py` and
`tests/db/test_kb_ingest.py`; here only the accept-work contract is covered.

Covered:
- accepted (202) on a written report (`awaiting_feedback`, `done`): one `ingest_report` job
  under the report's fixed job id, the report's status unchanged
- wrong state → 409, nothing enqueued
- one already queued or running → 409, accepted again once it ended
- enqueue failure → 503
Unknown or foreign report → 404 is covered in `test_reports.py`
(`test_unknown_or_another_users_report_is_404_everywhere`).
"""

import uuid

import pytest
from sqlalchemy import Engine

from app.db.models import ReportStatus
from app.worker.queue import INGEST_REPORT, ingest_job_id
from tests.api.conftest import Api
from tests.api.test_reports import _report, _status

INGESTABLE = [ReportStatus.awaiting_feedback, ReportStatus.done]


@pytest.mark.parametrize("status", INGESTABLE)
async def test_post_queues_the_ingest(
    api: Api, engine: Engine, local_user: uuid.UUID, status: ReportStatus
) -> None:
    report_id = _report(engine, local_user, status)

    response = await api.client.post(f"/api/reports/{report_id}/kb")

    assert (response.status_code, response.content) == (202, b"")
    args = (str(report_id), str(local_user))
    assert api.queue.jobs == [(INGEST_REPORT, args, ingest_job_id(report_id))]
    assert _status(engine, report_id) == status


async def test_post_in_the_wrong_state_is_409(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    for status in (s for s in ReportStatus if s not in INGESTABLE):
        report_id = _report(engine, local_user, status)

        response = await api.client.post(f"/api/reports/{report_id}/kb")

        assert response.status_code == 409, status
        assert response.json()["error"] == (
            "The report can be added to the knowledge base once it is written and not being "
            "revised."
        )
        assert _status(engine, report_id) == status
    assert api.queue.jobs == []


async def test_post_while_an_ingest_is_queued_or_running_is_409(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report_id = _report(engine, local_user, ReportStatus.done)
    url = f"/api/reports/{report_id}/kb"
    assert (await api.client.post(url)).status_code == 202

    again = await api.client.post(url)  # the first job is still queued (or running)

    assert again.status_code == 409
    assert again.json()["error"] == "The report is already being added to the knowledge base."
    assert len(api.queue.jobs) == 1

    api.queue.jobs.clear()  # the job ended (it keeps no result, so its id is free again)
    assert (await api.client.post(url)).status_code == 202
    assert api.queue.jobs[0][2] == ingest_job_id(report_id)


async def test_post_enqueue_failure_is_503(api: Api, engine: Engine, local_user: uuid.UUID) -> None:
    report_id = _report(engine, local_user, ReportStatus.awaiting_feedback)
    api.queue.fail = True

    response = await api.client.post(f"/api/reports/{report_id}/kb")

    assert response.status_code == 503
    assert set(response.json()) == {"error", "request_id"}

    api.queue.fail = False
    assert (await api.client.post(f"/api/reports/{report_id}/kb")).status_code == 202
