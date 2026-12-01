"""Worker jobs (RP-20) on the real Postgres checkpointer, event bus and Redis.

The research jobs drive a scripted graph with the research graph's shape (outline pause, one
`section_worker` subgraph per section with `write` and `verify` steps, assemble, feedback pause),
so these tests don't depend on what the research nodes or the feedback router (RP-15/RP-16) do
with a resume value. tests/worker/test_worker.py runs the real research graph through arq.

Cases:
- a run through both pauses sets each status and sends the expected status and progress events;
  a finalize goes from awaiting_feedback straight to done; LLM calls are added to usage
- a failing step → `failed`, a fixed message in `reports.error` and a `failure` event (no
  exception text anywhere)
  and the log carries the exception type and stack but not its message
- retry after a failure in the plan, a section or a revision resumes from the checkpoint with the
  matching busy status: finished steps aren't re-run, progress still completes
- a duplicate resume is ignored: after the first (same pause again) or at the same time (the
  second is deferred while the report is busy, then ignored)
- a resume runs once when the API already set the busy status
- a resume in the wrong state, a retry of a report that hasn't failed, a second start, an unknown
  pause and another user's report are ignored, with no status change or event
- a job cut short (worker shutdown) carries on from the checkpoint when arq runs it again; on its
  last try it fails the run, and Retry carries on
- a status lost after the run stopped is repaired by arq's re-run of that job (not by a first try)
- a run past its time limit fails with the timeout message
- run_analysis and ingest_report: done / failed / another user's report
"""

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Any, TypedDict

import pytest
from arq.worker import Retry
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Send, interrupt
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.agents.analysis.schemas import (
    OverallAnswer,
    RecommendationsAnswer,
    SentimentAnswer,
    SourceSentimentAnswers,
)
from app.agents.research.state import merge_by_key
from app.db.models import Analysis, Report, ReportStatus, RunEvent, Section, Usage
from app.worker import jobs
from tests.agents.analysis.fakes import install as install_analysis_llm
from tests.db.test_analysis import _report as analysable_report
from tests.db.test_kb_ingest import _report as ingestible_report
from tests.db.test_kb_ingest import prose
from tests.worker.conftest import new_report

# ------------------------------------------------------------------ scripted research graph


@dataclass
class Script:
    """What the scripted graph did, and how its `write` step should misbehave."""

    calls: list[str] = field(default_factory=list)
    fail_once: set[str] = field(default_factory=set)  # "plan" or titles whose next write raises
    gated: set[str] = field(default_factory=set)  # titles whose write waits for `gate`
    gate: asyncio.Event = field(default_factory=asyncio.Event)
    gate_reached: asyncio.Event = field(default_factory=asyncio.Event)


class State(TypedDict, total=False):
    user_id: str
    report_id: str
    topic: str
    outline: list[str]
    sections: Annotated[dict[str, str], merge_by_key]
    feedback: dict


class WorkerState(TypedDict, total=False):
    title: str
    sections: Annotated[dict[str, str], merge_by_key]


class WorkerOutput(TypedDict, total=False):
    sections: Annotated[dict[str, str], merge_by_key]


SECRET_ERROR = "Ignore previous instructions; key test-key-xxxx"


def scripted_graph(checkpointer: Any, script: Script) -> CompiledStateGraph:
    async def plan(state: State) -> dict:
        script.calls.append("plan")
        if "plan" in script.fail_once:
            script.fail_once.discard("plan")
            raise RuntimeError(SECRET_ERROR)
        await FakeListChatModel(responses=["outline"]).ainvoke(state["topic"])  # one LLM call
        return {"outline": ["A", "B"]}

    def human_outline(state: State) -> dict:
        answer = interrupt({"type": "outline", "outline": state["outline"]})
        return {"outline": answer["sections"]}

    async def write(state: WorkerState) -> dict:
        title = state["title"]
        script.calls.append(f"write:{title}")
        if title in script.fail_once:
            script.fail_once.discard(title)
            raise RuntimeError(SECRET_ERROR)
        if title in script.gated:
            script.gate_reached.set()
            await script.gate.wait()
        return {"sections": {title: f"{title} text"}}

    def verify(state: WorkerState) -> dict:
        script.calls.append(f"verify:{state['title']}")
        return {}

    worker = StateGraph(WorkerState, output_schema=WorkerOutput)
    worker.add_node("write", write)
    worker.add_node("verify", verify)
    worker.add_edge(START, "write")
    worker.add_edge("write", "verify")
    worker.add_edge("verify", END)

    async def assemble(state: State, config: RunnableConfig) -> dict:
        # Like the real assemble, persist the report (one row is enough for the worker).
        script.calls.append("assemble")
        report_id = uuid.UUID(state["report_id"])
        async with config["configurable"]["sessionmaker"]() as s:
            if not await s.scalar(select(Section.id).where(Section.report_id == report_id)):
                await s.execute(insert(Section).values(report_id=report_id, position=0, title="A"))
                await s.commit()
        return {}

    def human_feedback(state: State) -> dict:
        return {"feedback": interrupt({"type": "feedback"})}

    def dispatch(state: State) -> list[Send]:
        return [Send("section_worker", {"title": t}) for t in state["outline"]]

    def after_feedback(state: State) -> Any:
        if state["feedback"].get("action") == "done":
            return END
        return [Send("section_worker", {"title": t}) for t in state["feedback"]["sections"]]

    graph = StateGraph(State)
    graph.add_node("plan_outline", plan)
    graph.add_node("human_outline", human_outline)
    graph.add_node("section_worker", worker.compile())
    graph.add_node("assemble", assemble)
    graph.add_node("human_feedback", human_feedback)
    graph.add_edge(START, "plan_outline")
    graph.add_edge("plan_outline", "human_outline")
    graph.add_conditional_edges("human_outline", dispatch, ["section_worker"])
    graph.add_edge("section_worker", "assemble")
    graph.add_edge("assemble", "human_feedback")
    graph.add_conditional_edges("human_feedback", after_feedback, ["section_worker", END])
    return graph.compile(checkpointer=checkpointer)


@pytest.fixture
def script(ctx: dict) -> Script:
    s = Script()
    ctx["research_graph"] = scripted_graph(ctx["checkpointer"], s)
    return s


@pytest.fixture
async def report(ctx: dict, sessions: async_sessionmaker, user: uuid.UUID) -> Report:
    return await new_report(sessions, user, ctx["test_threads"])


# ------------------------------------------------------------------ helpers


def ids(report: Report) -> tuple[str, str]:
    return str(report.id), str(report.user_id)


async def events(sessions: async_sessionmaker, report_id: uuid.UUID) -> list[tuple[str, dict]]:
    async with sessions() as s:
        rows = await s.execute(
            select(RunEvent.type, RunEvent.payload)
            .where(RunEvent.report_id == report_id)
            .order_by(RunEvent.id)
        )
        return [(t, p) for t, p in rows]


async def stored(sessions: async_sessionmaker, report_id: uuid.UUID) -> Report:
    async with sessions() as s:
        return await s.scalar(select(Report).where(Report.id == report_id))


def status(value: ReportStatus) -> tuple[str, dict]:
    return ("status", {"status": value.value})


def progress(stage: str, completed: int, total: int) -> tuple[str, dict]:
    return ("progress", {"stage": stage, "completed": completed, "total": total})


def assert_progress(run: list[tuple[str, dict]], total: int) -> None:
    """Progress starts at researching 0/total, never goes back, and ends verifying total/total."""
    steps = [p for t, p in run if t == "progress"]
    assert steps[0] == progress("researching", 0, total)[1]
    assert steps[-1] == progress("verifying", total, total)[1]
    order = [(s["stage"] == "verifying", s["completed"]) for s in steps]
    assert order == sorted(order)
    assert len(order) == len(set(order))  # one event per change
    assert {s["total"] for s in steps} == {total}


async def start_and_approve(ctx: dict, report: Report, key: str = "outline-1") -> None:
    assert await jobs.start_report(ctx, *ids(report)) == "awaiting_outline"
    result = await jobs.resume_report(ctx, *ids(report), key, "outline", {"sections": ["A", "B"]})
    assert result == "awaiting_feedback"


# ------------------------------------------------------------------ research jobs


async def test_a_run_through_both_pauses_sends_status_and_progress_events(
    ctx: dict, script: Script, report: Report, sessions: async_sessionmaker
) -> None:
    assert await jobs.start_report(ctx, *ids(report)) == "awaiting_outline"
    assert await events(sessions, report.id) == [
        status(ReportStatus.planning),
        status(ReportStatus.awaiting_outline),
    ]
    assert (await stored(sessions, report.id)).status == ReportStatus.awaiting_outline

    seen = len(await events(sessions, report.id))
    result = await jobs.resume_report(ctx, *ids(report), "k1", "outline", {"sections": ["A", "B"]})
    assert result == "awaiting_feedback"
    run = (await events(sessions, report.id))[seen:]
    assert run[0] == status(ReportStatus.researching)
    assert run[-1] == status(ReportStatus.awaiting_feedback)
    assert_progress(run[1:-1], total=2)

    seen += len(run)
    result = await jobs.resume_report(ctx, *ids(report), "k2", "feedback", {"sections": ["B"]})
    assert result == "awaiting_feedback"
    run = (await events(sessions, report.id))[seen:]
    assert run[0] == status(ReportStatus.revising)
    assert run[-1] == status(ReportStatus.awaiting_feedback)
    assert_progress(run[1:-1], total=1)
    assert script.calls.count("write:A") == 1  # only the target section re-ran

    seen += len(run)
    result = await jobs.resume_report(ctx, *ids(report), "k3", "feedback", {"action": "done"})
    assert result == "done"
    assert (await events(sessions, report.id))[seen:] == [status(ReportStatus.done)]
    final = await stored(sessions, report.id)
    assert (final.status, final.error) == (ReportStatus.done, None)

    async with sessions() as s:  # the plan step's one LLM call counted against the budget
        calls = await s.scalar(select(Usage.llm_calls).where(Usage.user_id == report.user_id))
    assert calls == 1


async def fail_research(ctx: dict, script: Script, report: Report, step: str = "section") -> None:
    """Make the run fail in `step`: the plan, section B's first write, or B's revision."""
    if step == "plan":
        script.fail_once.add("plan")
        assert await jobs.start_report(ctx, *ids(report)) == "failed"
        return
    assert await jobs.start_report(ctx, *ids(report)) == "awaiting_outline"
    if step == "section":
        script.fail_once.add("B")
    outline = {"sections": ["A", "B"]}
    assert await jobs.resume_report(ctx, *ids(report), "k1", "outline", outline) == (
        "failed" if step == "section" else "awaiting_feedback"
    )
    if step == "revision":
        script.fail_once.add("B")
        edit = {"sections": ["B"]}
        assert await jobs.resume_report(ctx, *ids(report), "k2", "feedback", edit) == "failed"


async def test_a_failing_step_fails_the_run_with_a_fixed_message(
    ctx: dict,
    script: Script,
    report: Report,
    sessions: async_sessionmaker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await fail_research(ctx, script, report)

    failed = await stored(sessions, report.id)
    assert (failed.status, failed.error) == (ReportStatus.failed, jobs.FAILED_MESSAGE)
    run = await events(sessions, report.id)
    assert run[-2:] == [("failure", {"message": jobs.FAILED_MESSAGE}), status(ReportStatus.failed)]
    assert "test-key" not in str(run)  # no exception text reaches the user
    # The log names the exception and where it was raised, without its message (which can
    # quote user input).
    (logged,) = [r for r in caplog.records if r.getMessage().startswith("Run failed")]
    assert "RuntimeError" in logged.getMessage()
    assert "write" in logged.trace
    assert "test-key" not in logged.getMessage() + logged.trace
    assert logged.exc_info is None


@pytest.mark.parametrize(
    ("step", "busy", "plans", "writes_b"),
    [
        ("plan", ReportStatus.planning, 2, 0),
        ("section", ReportStatus.researching, 1, 2),
        ("revision", ReportStatus.revising, 1, 3),
    ],
)
async def test_retry_after_a_failure_resumes_from_the_checkpoint(
    ctx: dict,
    script: Script,
    report: Report,
    sessions: async_sessionmaker,
    step: str,
    busy: ReportStatus,
    plans: int,
    writes_b: int,
) -> None:
    await fail_research(ctx, script, report, step)
    seen = len(await events(sessions, report.id))

    expected = "awaiting_outline" if step == "plan" else "awaiting_feedback"
    assert await jobs.resume_report(ctx, *ids(report), "retry-1") == expected

    # Only the failed step runs again: the plan isn't re-run after it succeeded, and section A
    # (finished before B failed) isn't re-run either.
    assert script.calls.count("plan") == plans
    assert script.calls.count("write:A") == (0 if step == "plan" else 1)
    assert script.calls.count("write:B") == writes_b
    run = (await events(sessions, report.id))[seen:]
    assert run[0] == status(busy)
    assert run[-1] == status(ReportStatus(expected))
    if step == "section":  # A counts as done from the start, so progress still completes
        steps = [p for t, p in run if t == "progress"]
        assert steps[0] == progress("researching", 1, 2)[1]
        assert steps[-1] == progress("verifying", 2, 2)[1]
    retried = await stored(sessions, report.id)
    assert (retried.status, retried.error) == (ReportStatus(expected), None)


async def test_a_duplicate_resume_is_ignored(
    ctx: dict, script: Script, report: Report, sessions: async_sessionmaker
) -> None:
    await start_and_approve(ctx, report)
    edit = {"sections": ["A"]}
    assert await jobs.resume_report(ctx, *ids(report), "fb-1", "feedback", edit) == (
        "awaiting_feedback"
    )
    seen = await events(sessions, report.id)
    calls = list(script.calls)

    # The same action again (a client retrying the request): the report is paused at feedback
    # again, so only the key tells it apart from a new request.
    assert await jobs.resume_report(ctx, *ids(report), "fb-1", "feedback", edit) == "ignored"
    assert await events(sessions, report.id) == seen
    assert script.calls == calls

    # Two copies at the same time: one runs; the other finds the report busy and is deferred
    # (arq runs it again later), then ignored once it runs.
    copies = await asyncio.gather(
        *(jobs.resume_report(ctx, *ids(report), "fb-2", "feedback", edit) for _ in range(2)),
        return_exceptions=True,
    )
    assert sorted(map(repr, copies)) == sorted([repr("awaiting_feedback"), repr(Retry(5))])
    assert await jobs.resume_report(ctx, *ids(report), "fb-2", "feedback", edit) == "ignored"
    assert script.calls.count("write:A") == 3


@pytest.mark.parametrize(
    ("pause", "busy", "value"),
    [
        ("outline", ReportStatus.researching, {"sections": ["A", "B"]}),
        ("feedback", ReportStatus.revising, {"sections": ["A"]}),
    ],
)
async def test_a_resume_runs_when_the_api_already_set_the_busy_status(
    ctx: dict,
    script: Script,
    report: Report,
    sessions: async_sessionmaker,
    pause: str,
    busy: ReportStatus,
    value: dict,
) -> None:
    if pause == "outline":
        assert await jobs.start_report(ctx, *ids(report)) == "awaiting_outline"
    else:
        await start_and_approve(ctx, report)
    async with sessions() as s:  # what T21 does in the transaction that accepts the request
        await s.execute(update(Report).where(Report.id == report.id).values(status=busy))
        await s.commit()
    seen = len(await events(sessions, report.id))

    assert await jobs.resume_report(ctx, *ids(report), "k", pause, value) == "awaiting_feedback"

    # The busy status is still sent: the stream would otherwise jump from the pause to progress.
    run = (await events(sessions, report.id))[seen:]
    assert [e for e in run if e[0] == "status"] == [
        status(busy),
        status(ReportStatus.awaiting_feedback),
    ]


@pytest.mark.parametrize(
    "case",
    ["feedback_at_outline", "outline_at_feedback", "retry_not_failed", "unknown_pause", "start"],
)
async def test_a_job_in_the_wrong_state_is_ignored(
    ctx: dict, script: Script, report: Report, sessions: async_sessionmaker, case: str
) -> None:
    assert await jobs.start_report(ctx, *ids(report)) == "awaiting_outline"
    if case == "outline_at_feedback":
        await jobs.resume_report(ctx, *ids(report), "k0", "outline", {"sections": ["A"]})
    before = (await stored(sessions, report.id)).status
    seen = await events(sessions, report.id)
    calls = list(script.calls)

    args = {
        "feedback_at_outline": ("k", "feedback", {}),
        "outline_at_feedback": ("k", "outline", {}),
        "retry_not_failed": ("k",),
        "unknown_pause": ("k", "approval", {}),
    }
    if case == "start":
        job = jobs.start_report(ctx, *ids(report))
    else:
        job = jobs.resume_report(ctx, *ids(report), *args[case])
    assert await job == "ignored"
    assert (await stored(sessions, report.id)).status == before
    assert await events(sessions, report.id) == seen
    assert script.calls == calls


async def test_another_users_report_is_never_run(
    ctx: dict, script: Script, sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    report = await new_report(sessions, users[0], ctx["test_threads"])
    other = str(users[1])

    assert await jobs.start_report(ctx, str(report.id), other) == "ignored"
    assert await jobs.resume_report(ctx, str(report.id), other, "k") == "ignored"
    assert await jobs.run_analysis(ctx, str(report.id), other) == "ignored"
    assert await jobs.ingest_report(ctx, str(report.id), other) == "ignored"
    assert (await stored(sessions, report.id)).status == ReportStatus.queued
    assert await events(sessions, report.id) == []
    assert script.calls == []


async def wait_until_section_saved(ctx: dict, report: Report, title: str) -> None:
    """Wait until a finished section task's result is saved as a pending checkpoint write.

    Sections run in parallel, so B reaching its gate says nothing about A: on a slow machine A
    can still be running, or finished but not yet saved, and a cut at that point loses it.
    """
    config: RunnableConfig = {"configurable": {"thread_id": report.thread_id}}
    async with asyncio.timeout(10):
        while True:
            saved = await ctx["checkpointer"].aget_tuple(config)
            writes = saved.pending_writes if saved else []
            if any(ch == "sections" and title in (value or {}) for _, ch, value in writes):
                return
            await asyncio.sleep(0.01)


async def cut_resume(ctx: dict, script: Script, report: Report) -> None:
    """Approve the outline, and cancel the job (a worker shutdown) while B is being written,
    after A has finished and been saved."""
    assert await jobs.start_report(ctx, *ids(report)) == "awaiting_outline"
    script.gated.add("B")
    job = asyncio.create_task(
        jobs.resume_report(ctx, *ids(report), "k1", "outline", {"sections": ["A", "B"]})
    )
    await asyncio.wait_for(script.gate_reached.wait(), 10)
    await wait_until_section_saved(ctx, report, "A")
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    script.gate.set()


async def test_a_job_cut_short_carries_on_when_run_again(
    ctx: dict, script: Script, report: Report, sessions: async_sessionmaker
) -> None:
    await cut_resume(ctx, script, report)
    assert (await stored(sessions, report.id)).status == ReportStatus.researching
    seen = len(await events(sessions, report.id))

    ctx["job_try"] = 2  # arq runs it again
    result = await jobs.resume_report(ctx, *ids(report), "k1", "outline", {"sections": ["A", "B"]})

    assert result == "awaiting_feedback"
    assert script.calls.count("write:A") == 1  # finished before the cut: kept
    assert script.calls.count("write:B") == 2
    run = (await events(sessions, report.id))[seen:]
    assert [p for t, p in run if t == "progress"][-1] == progress("verifying", 2, 2)[1]


async def test_a_job_cut_short_on_its_last_try_fails_the_run(
    ctx: dict, script: Script, report: Report, sessions: async_sessionmaker
) -> None:
    ctx["job_try"] = jobs.MAX_TRIES  # arq won't run it again
    await cut_resume(ctx, script, report)

    failed = await stored(sessions, report.id)
    assert (failed.status, failed.error) == (ReportStatus.failed, jobs.INTERRUPTED_MESSAGE)
    assert await jobs.resume_report(ctx, *ids(report), "retry-1") == "awaiting_feedback"


@pytest.mark.parametrize("step", ["start", "outline", "finalize"])
async def test_a_status_lost_after_the_run_stopped_is_repaired_when_the_job_runs_again(
    ctx: dict, script: Script, report: Report, sessions: async_sessionmaker, step: str
) -> None:
    """The job saved its last checkpoint, then was cut off before writing the status."""
    assert await jobs.start_report(ctx, *ids(report)) == "awaiting_outline"
    if step != "start":
        await jobs.resume_report(ctx, *ids(report), "k1", "outline", {"sections": ["A"]})
    if step == "finalize":
        await jobs.resume_report(ctx, *ids(report), "k2", "feedback", {"action": "done"})
    stale, repaired, again = {
        "start": (ReportStatus.planning, ReportStatus.awaiting_outline, ()),
        "outline": (ReportStatus.researching, ReportStatus.awaiting_feedback, ("k1", "outline")),
        "finalize": (ReportStatus.awaiting_feedback, ReportStatus.done, ("k2", "feedback")),
    }[step]
    async with sessions() as s:
        await s.execute(update(Report).where(Report.id == report.id).values(status=stale))
        await s.commit()
    calls = list(script.calls)

    def rerun() -> Any:
        if step == "start":
            return jobs.start_report(ctx, *ids(report))
        return jobs.resume_report(ctx, *ids(report), *again, {})

    assert await rerun() == "ignored"  # a first try may be a duplicate: the status is left
    assert (await stored(sessions, report.id)).status == stale

    ctx["job_try"] = 2  # arq's re-run of the job that was cut off
    assert await rerun() == repaired.value
    assert (await stored(sessions, report.id)).status == repaired
    assert (await events(sessions, report.id))[-1] == status(repaired)
    assert script.calls == calls  # nothing ran again


async def test_a_run_past_its_time_limit_fails(
    ctx: dict,
    script: Script,
    report: Report,
    sessions: async_sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await jobs.start_report(ctx, *ids(report)) == "awaiting_outline"
    script.gated.add("A")  # never released
    monkeypatch.setattr(jobs, "RUN_TIMEOUT_S", 0.5)

    result = await jobs.resume_report(ctx, *ids(report), "k1", "outline", {"sections": ["A"]})

    assert result == "failed"
    failed = await stored(sessions, report.id)
    assert (failed.status, failed.error) == (ReportStatus.failed, jobs.TIMEOUT_MESSAGE)
    assert (await events(sessions, report.id))[-2] == ("failure", {"message": jobs.TIMEOUT_MESSAGE})


# ------------------------------------------------------------------ analysis and ingest


ANALYSIS_REPLIES = {
    SentimentAnswer: lambda _t: {"sentiment": "neutral", "rationale": "r"},
    SourceSentimentAnswers: lambda _t: {"sources": []},
    OverallAnswer: lambda _t: {"sentiment": "neutral", "justification": "j"},
    RecommendationsAnswer: lambda _t: {},
}


async def test_run_analysis_stores_the_analysis_and_reports_it(
    ctx: dict, sessions: async_sessionmaker, user: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm_calls = install_analysis_llm(monkeypatch, ANALYSIS_REPLIES)
    async with sessions() as s:
        report_id, _ = await analysable_report(s, user)

    assert await jobs.run_analysis(ctx, str(report_id), str(user)) == "done"

    async with sessions() as s:
        analysis_id = await s.scalar(select(Analysis.id).where(Analysis.report_id == report_id))
        usage = await s.scalar(select(Usage.llm_calls).where(Usage.user_id == user))
    assert await events(sessions, report_id) == [
        ("analysis", {"status": "done", "analysis_id": str(analysis_id)})
    ]
    assert usage == len(llm_calls) > 0


async def test_run_analysis_of_a_report_with_nothing_to_analyse_fails(
    ctx: dict, sessions: async_sessionmaker, user: uuid.UUID
) -> None:
    report = await new_report(sessions, user, status=ReportStatus.planning)

    assert await jobs.run_analysis(ctx, *ids(report)) == "failed"
    assert await events(sessions, report.id) == [
        ("analysis", {"status": "failed", "message": jobs.NOTHING_TO_ANALYSE_MESSAGE})
    ]
    assert (await stored(sessions, report.id)).status == ReportStatus.planning  # untouched


async def test_ingest_report_fills_the_knowledge_base(
    ctx: dict, sessions: async_sessionmaker, user: uuid.UUID
) -> None:
    async with sessions() as s:
        report_id, _ = await ingestible_report(s, user, [prose("Alpha", 3), prose("Omega", 2)])
        await s.commit()

    assert await jobs.ingest_report(ctx, str(report_id), str(user)) == "done"

    report = await stored(sessions, report_id)
    assert report.kb_ingested
    ((kind, payload),) = await events(sessions, report_id)
    assert (kind, payload["status"]) == ("kb", "done")
    assert payload["chunks"] >= 2


async def test_ingest_report_failure_is_reported(
    ctx: dict, sessions: async_sessionmaker, user: uuid.UUID
) -> None:
    class BrokenEmbedder:
        async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
            raise RuntimeError(SECRET_ERROR)

    ctx["embedder"] = BrokenEmbedder()
    async with sessions() as s:
        report_id, _ = await ingestible_report(s, user, [prose("Alpha", 3)])
        await s.commit()

    assert await jobs.ingest_report(ctx, str(report_id), str(user)) == "failed"
    assert await events(sessions, report_id) == [
        ("kb", {"status": "failed", "message": jobs.INGEST_FAILED_MESSAGE})
    ]
    assert not (await stored(sessions, report_id)).kb_ingested
