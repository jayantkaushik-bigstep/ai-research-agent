"""Worker jobs (RP-20): run the graphs the API enqueues, and keep the report's status in step.

Jobs (arq functions; the API enqueues them by name, ids as strings):

- `start_report(report_id, user_id)`: a `queued` report runs from the start to the outline
  pause (`planning → awaiting_outline`).
- `resume_report(report_id, user_id, resume_key, pause=None, value=None)`: answers a pause with
  `Command(resume=value)`. `pause` names the pause the value answers, `"outline"` or
  `"feedback"`; the value is passed through as is (RP-15/RP-16 define it). With `pause=None` it is
  a **retry**: a `failed` report continues from its last checkpoint.
- `run_analysis(report_id, user_id)`: the analysis graph (RP-36), then an `analysis` event.
- `ingest_report(report_id, user_id)`: chunks and embeds the report (RP-39), then a `kb` event.

**Pauses (ADR 0003).** A research job runs the graph until it pauses at an `interrupt()`, ends or
fails, then returns: no job waits on a human. The checkpoint is in Postgres, so the next job
(any worker process) carries on from it.

**Status machine** (`reports.status`), set by the worker:

    queued → planning → awaiting_outline → researching → awaiting_feedback ⇄ revising → done
    any running state → failed;  failed → (retry) the state it failed in

`awaiting_*` and `done` come from the graph itself after each run (its pending interrupt, or no
next step). A finalize (`{"action": "done"}`) doesn't show `revising`: the report stays
`awaiting_feedback` until the run ends and it becomes `done`.

**Duplicates are ignored.** Each resume carries an idempotency key (`resume_key`, one per user
action). It goes into the run's config metadata, which LangGraph writes into every checkpoint
of that run, so "has this key been applied?" is a metadata query on the checkpoints, and it is
true exactly when the resume reached Postgres. A resume is ignored (logged, no event) when its
key was applied already, when the report is in the wrong state for it, or when it isn't the
user's report. A job holds a per-report lock for its whole run; a job that finds it taken is
deferred (`arq.Retry`) rather than dropped, since it may be the next action arriving while the
previous job finishes.

**Failures.** Any exception in a research job, or a job longer than `RUN_TIMEOUT_S`, ends the
report `failed`, with a short fixed message in `reports.error` and a `failure` event; the server
log gets the exception type and stack, never its message (it can quote user input). A job
cancelled by a worker shutdown is re-run by arq and carries on from the last checkpoint (the
graph has a next step but no pause); cancelled on its last try (`MAX_TRIES`), it marks the report
failed instead. If the job was cut off after the graph stopped but before the status was written,
the re-run repairs the status from the graph. Retry carries a `failed` report on from its last
checkpoint: the failed step runs again; parallel section workers that finished keep their
results (LangGraph's pending writes).

**Events** (`app.events.bus`, matching `web/src/hooks/useRunEvents.ts`):
`status {status}` on every status change; `progress {stage, completed, total}` while section
workers run (stage `researching` until every section is written, then `verifying` while the
verify step finishes, when verification is on); `failure {message}` before `status: failed`.
The analysis and ingest jobs send `analysis {status, analysis_id | message}` and
`kb {status, chunks | message}`; the progress timeline ignores those types.

**LLM budget.** LLM calls made during a job are counted by a callback handler and added to the
user's usage (`app.quota.record_llm_calls`) when the job ends, in its own short transaction.
"""

import asyncio
import logging
import traceback
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from arq.worker import Retry
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, StateSnapshot

from app.agents.analysis.graph import NothingToAnalyse
from app.config import Settings
from app.db.models import Report, ReportStatus
from app.db.repositories import reports
from app.events.bus import EventBus
from app.kb import ingest as kb_ingest
from app.observability import run_config
from app.quota import record_llm_calls

logger = logging.getLogger(__name__)

# arq kills a job after JOB_TIMEOUT_S. The run itself stops a minute earlier, so the job still has
# time to record the failure; a job killed by arq could not.
JOB_TIMEOUT_S = 900
RUN_TIMEOUT_S = JOB_TIMEOUT_S - 60
# arq runs a job again after a shutdown cancels it, up to MAX_TRIES times in all; a job cancelled
# on its last try marks the report failed, so Retry can pick it up.
MAX_TRIES = 5
LOCK_RETRY_S = 5  # a job that finds the report's run lock taken is run again this much later

# Shown to the user (reports.error and the failure event): fixed text, never exception details.
FAILED_MESSAGE = "The run stopped because of an error. Retry to continue from the last step."
TIMEOUT_MESSAGE = "The run took too long and was stopped. Retry to continue from the last step."
INTERRUPTED_MESSAGE = "The run was interrupted. Retry to continue from the last step."
ANALYSIS_FAILED_MESSAGE = "The analysis could not be completed. Try again later."
NOTHING_TO_ANALYSE_MESSAGE = "The report has no finished section to analyse yet."
INGEST_FAILED_MESSAGE = "The report could not be added to the chat knowledge base."

# Graph contract (RP-15): the section worker node, its write step, and the pause payload types.
SECTION_WORKER = "section_worker"
WRITE_STEP = "write"
PAUSES: dict[str, ReportStatus] = {
    "outline": ReportStatus.awaiting_outline,
    "feedback": ReportStatus.awaiting_feedback,
}
# Statuses in which a pause may be answered: the pause itself, or the busy status the API may
# already have set when it accepted the request.
ANSWERABLE: dict[str, set[ReportStatus]] = {
    "outline": {ReportStatus.awaiting_outline, ReportStatus.researching},
    "feedback": {ReportStatus.awaiting_feedback, ReportStatus.revising},
}
RESUME_KEY = "resume_key"  # config/checkpoint metadata key
# Statuses a lost status write can leave behind: busy ones, and awaiting_feedback (a finalize
# shows no busy status).
RECONCILABLE = {
    ReportStatus.planning,
    ReportStatus.researching,
    ReportStatus.revising,
    ReportStatus.awaiting_feedback,
}


class LlmCallCounter(BaseCallbackHandler):
    """Counts LLM calls (every model attempt, fallbacks included) made under one run config."""

    run_inline = True  # a plain counter: no need for a thread per callback

    def __init__(self) -> None:
        self.calls = 0

    def on_chat_model_start(self, *args: Any, **kwargs: Any) -> None:
        self.calls += 1

    def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
        self.calls += 1


class Progress:
    """Turns the graph's task stream into `progress` payloads, one per change.

    Stream items come from `astream(stream_mode="tasks", subgraphs=True)`: `(namespace, task)`,
    where a task without "input" is a finished one. Outer `section_worker` tasks give the total
    and the finished count; a section worker's inner `write` task finishing means that section is
    written (only verification is left). LangGraph announces all of a step's tasks before running
    any, so nothing is sent while the section workers are being announced: the first payload is
    `0/total`, not `0/1`, `0/2`, ….
    """

    def __init__(self, verify: bool, finished: set[str] | None = None) -> None:
        self.verify = verify
        self.workers: set[str] = set()
        self.written: set[str] = set()
        # Workers already finished in an earlier attempt: announced again, but they send no result.
        self.finished: set[str] = set(finished or ())
        self.last: dict[str, Any] | None = None

    def update(self, namespace: tuple[str, ...], task: dict[str, Any]) -> dict[str, Any] | None:
        started = "input" in task
        ok = not started and task.get("error") is None
        if not namespace and task.get("name") == SECTION_WORKER:
            if started:
                self.workers.add(task["id"])
                return None
            if ok:
                self.finished.add(task["id"])
        elif namespace and task.get("name") == WRITE_STEP and ok:
            node, _, task_id = namespace[0].partition(":")
            if node == SECTION_WORKER:
                self.written.add(task_id)
        payload = self._payload()
        if payload is None or payload == self.last:
            return None
        self.last = payload
        return payload

    def _payload(self) -> dict[str, Any] | None:
        total = len(self.workers)
        if not total:
            return None
        written = len((self.written | self.finished) & self.workers)
        if self.verify and written == total:
            done = len(self.finished & self.workers)
            return {"stage": "verifying", "completed": done, "total": total}
        return {"stage": "researching", "completed": written, "total": total}


# ---------------------------------------------------------------- research jobs


@dataclass(frozen=True)
class _Run:
    """What a research job decided to run: `command` (or the start input / carry on), the busy
    status to show while it runs, and the resume key to record."""

    command: Command | None = None
    running: ReportStatus | None = None
    resume_key: str | None = None


async def start_report(ctx: dict[str, Any], report_id: str, user_id: str) -> str:
    """Run a new report to its outline pause. Re-run by arq after a shutdown, it carries on."""

    async def decide(report: Report, snapshot: StateSnapshot) -> _Run | str:
        cut_short = report.status == ReportStatus.planning and _cut_short(snapshot)
        if report.status != ReportStatus.queued and not cut_short:
            return f"status {report.status}"
        return _Run(running=ReportStatus.planning)

    return await _research_job(ctx, "start", report_id, user_id, decide)


async def resume_report(
    ctx: dict[str, Any],
    report_id: str,
    user_id: str,
    resume_key: str,
    pause: str | None = None,
    value: Any = None,
) -> str:
    """Answer the report's `pause` with `value`; with no `pause`, retry a failed report."""

    async def decide(report: Report, snapshot: StateSnapshot) -> _Run | str:
        if await _applied(ctx, report, resume_key):
            # This action reached the graph already. Carry on only if its run was cut short.
            if report.status != ReportStatus.failed and _cut_short(snapshot):
                return _Run(resume_key=resume_key)
            return "duplicate"
        if pause is None:  # retry
            if report.status != ReportStatus.failed:
                return f"retry in status {report.status}"
            running = await _running_status(ctx, report, snapshot)
            return _Run(running=running, resume_key=resume_key)
        if pause not in PAUSES or _pending_pause(snapshot) != pause:
            return f"not paused at {pause!r}"
        if report.status not in ANSWERABLE[pause]:
            return f"status {report.status}"
        if pause == "outline":
            running: ReportStatus | None = ReportStatus.researching
        elif isinstance(value, dict) and value.get("action") == "done":
            running = None  # finalize: stays awaiting_feedback until the run ends
        else:
            running = ReportStatus.revising
        return _Run(Command(resume=value), running=running, resume_key=resume_key)

    return await _research_job(ctx, "resume", report_id, user_id, decide)


async def _research_job(
    ctx: dict[str, Any],
    job: str,
    report_id: str,
    user_id: str,
    decide: Callable[[Report, StateSnapshot], Awaitable[_Run | str]],
) -> str:
    """Take the report's run lock, decide, run; whatever goes wrong ends the report `failed`
    rather than leaving it in a busy status with no job behind it."""
    async with _report_run(ctx, report_id, user_id) as report:
        if report is None:
            return _ignored(job, report_id, "not found")
        timeout = asyncio.timeout(RUN_TIMEOUT_S)
        try:
            async with timeout:
                snapshot = await _graph(ctx).aget_state(_config(ctx, report))
                decision = await decide(report, snapshot)
                if isinstance(decision, str):
                    reconciled = await _reconcile(ctx, report, snapshot)
                    if reconciled is not None:
                        return reconciled.value
                    return _ignored(job, report_id, decision)
                return await _drive(ctx, report, snapshot, decision)
        except asyncio.CancelledError:
            # A shutdown: arq runs the job again and it carries on, unless this was the last try.
            if ctx.get("job_try", 1) >= MAX_TRIES:
                await _fail_quietly(ctx, report, INTERRUPTED_MESSAGE)
            raise
        except Exception as exc:
            timed_out = timeout.expired()
            _log_failure("Run failed", report.id, exc, timed_out=timed_out)
            await _fail(ctx, report, TIMEOUT_MESSAGE if timed_out else FAILED_MESSAGE)
            return ReportStatus.failed.value


async def _drive(ctx: dict[str, Any], report: Report, snapshot: StateSnapshot, run: _Run) -> str:
    """Run the research graph until it pauses, ends or fails (raises), and record where it
    stopped. Input: the run's command if any; otherwise the start input on a thread with no
    checkpoint yet, or None (carry on from the last checkpoint)."""
    settings: Settings = ctx["settings"]
    graph = _graph(ctx)
    counter = LlmCallCounter()
    config = _config(ctx, report, run.resume_key, counter)
    if run.command is not None:
        graph_input: Any = run.command
    elif _has_checkpoint(snapshot):
        graph_input = None
    else:
        graph_input = {
            "user_id": str(report.user_id),
            "report_id": str(report.id),
            "topic": report.topic,
        }
    if run.running is not None and run.running != report.status:
        await _set_status(ctx, report, run.running)

    # Section workers that finished before a failure or a cut are not run again (their writes
    # are kept), so they count as done from the start.
    done = {t.id for t in snapshot.tasks if t.name == SECTION_WORKER and t.result is not None}
    progress = Progress(settings.pipeline_version == "v2" and settings.verify_enabled, done)
    events: EventBus = ctx["events"]
    try:
        async for namespace, task in graph.astream(
            graph_input, config, stream_mode="tasks", subgraphs=True
        ):
            payload = progress.update(namespace, task)
            if payload is not None:
                await events.publish(report.id, "progress", payload)
        outcome = _outcome(await graph.aget_state(config))
    finally:
        await _record_llm_calls(ctx, report.user_id, counter.calls)
    await _set_status(ctx, report, outcome)
    logger.info("Run stopped report_id=%s status=%s", report.id, outcome)
    return outcome.value


async def _reconcile(
    ctx: dict[str, Any], report: Report, snapshot: StateSnapshot
) -> ReportStatus | None:
    """Repair a status lost after the graph stopped (the job was cut off between saving its last
    checkpoint and writing the status). Only on arq's re-run of that same job: a busy status on a
    first try may have been set by the API for a job still queued."""
    if ctx.get("job_try", 1) <= 1 or report.status not in RECONCILABLE:
        return None
    if not _has_checkpoint(snapshot) or _cut_short(snapshot):
        return None
    try:
        outcome = _outcome(snapshot)
    except RuntimeError:
        return None
    if outcome == report.status:
        return None
    logger.info("Status repaired report_id=%s status=%s", report.id, outcome)
    await _set_status(ctx, report, outcome)
    return outcome


def _outcome(snapshot: StateSnapshot) -> ReportStatus:
    """The status a finished run leaves: its pause, or done."""
    pause = _pending_pause(snapshot)
    if pause in PAUSES:
        return PAUSES[pause]
    if snapshot.interrupts:
        raise RuntimeError(f"Unknown pause {pause!r}")
    if snapshot.next:
        raise RuntimeError("The run stopped without pausing or finishing")
    return ReportStatus.done


def _pending_pause(snapshot: StateSnapshot) -> str | None:
    """The type of the pause the graph waits at (`{"type": ...}` interrupt value), if any."""
    for pending in snapshot.interrupts:
        if isinstance(pending.value, dict):
            return pending.value.get("type")
    return None


def _has_checkpoint(snapshot: StateSnapshot) -> bool:
    return snapshot.created_at is not None


def _cut_short(snapshot: StateSnapshot) -> bool:
    """A run stopped mid-way (worker shutdown or crash): no checkpoint yet, or a next step that
    isn't a pause."""
    return not _has_checkpoint(snapshot) or (bool(snapshot.next) and not snapshot.interrupts)


async def _running_status(
    ctx: dict[str, Any], report: Report, snapshot: StateSnapshot
) -> ReportStatus:
    """The busy status of the step a retry re-runs."""
    if not _has_checkpoint(snapshot) or "outline" not in snapshot.values:
        return ReportStatus.planning
    async with ctx["sessionmaker"]() as session:
        assembled = await reports.has_sections(session, report.user_id, report.id)
    return ReportStatus.revising if assembled else ReportStatus.researching


async def _applied(ctx: dict[str, Any], report: Report, resume_key: str) -> bool:
    """True if a checkpoint of this report's thread was written by the run with this key."""
    config: RunnableConfig = {"configurable": {"thread_id": report.thread_id}}
    async for _ in ctx["checkpointer"].alist(config, filter={RESUME_KEY: resume_key}, limit=1):
        return True
    return False


# ---------------------------------------------------------------- analysis and ingest jobs


async def run_analysis(ctx: dict[str, Any], report_id: str, user_id: str) -> str:
    """Analyse a report (sentiment + recommendations); stored by the graph itself."""
    report = await _load(ctx, report_id, user_id)
    if report is None:
        return _ignored("analysis", report_id, "not found")
    counter = LlmCallCounter()
    config = _base_config(ctx, report, "analysis", counter)
    events: EventBus = ctx["events"]
    try:
        result = await ctx["analysis_graph"].ainvoke(
            {"report_id": str(report.id), "user_id": str(report.user_id)}, config
        )
    except NothingToAnalyse:
        await events.publish(
            report.id, "analysis", {"status": "failed", "message": NOTHING_TO_ANALYSE_MESSAGE}
        )
        return "failed"
    except Exception as exc:
        _log_failure("Analysis failed", report.id, exc)
        await events.publish(
            report.id, "analysis", {"status": "failed", "message": ANALYSIS_FAILED_MESSAGE}
        )
        return "failed"
    finally:
        await _record_llm_calls(ctx, report.user_id, counter.calls)
    await events.publish(
        report.id, "analysis", {"status": "done", "analysis_id": result["analysis_id"]}
    )
    return "done"


async def ingest_report(ctx: dict[str, Any], report_id: str, user_id: str) -> str:
    """(Re-)ingest the whole report into its knowledge base."""
    rid, uid = uuid.UUID(report_id), uuid.UUID(user_id)
    events: EventBus = ctx["events"]
    try:
        async with ctx["sessionmaker"]() as session, session.begin():
            # Row lock: an assemble of the same report waits, so it can't write sections this
            # ingest then misses (or re-ingest chunks this ingest then overwrites).
            report = await reports.lock_report(session, uid, rid)
            if report is None:
                return _ignored("ingest", report_id, "not found")
            chunks = await kb_ingest.ingest_report(session, rid, embedder=ctx.get("embedder"))
    except Exception as exc:
        _log_failure("Ingest failed", rid, exc)
        await events.publish(rid, "kb", {"status": "failed", "message": INGEST_FAILED_MESSAGE})
        return "failed"
    await events.publish(rid, "kb", {"status": "done", "chunks": chunks})
    return "done"


# ---------------------------------------------------------------- helpers


def _graph(ctx: dict[str, Any]) -> CompiledStateGraph:
    return ctx["research_graph"]


def _base_config(
    ctx: dict[str, Any], report: Report, run_name: str, counter: LlmCallCounter
) -> RunnableConfig:
    config = run_config(
        report.id,
        report.user_id,
        report.pipeline_version.value,
        run_name=run_name,
        settings=ctx["settings"],
    )
    config["callbacks"] = [counter]
    return config


def _config(
    ctx: dict[str, Any],
    report: Report,
    resume_key: str | None = None,
    counter: LlmCallCounter | None = None,
) -> RunnableConfig:
    """The research run's config: its checkpoint thread, tracing metadata, the resume key (also
    written into each checkpoint's metadata) and the app's session factory for assemble."""
    config = _base_config(ctx, report, "research", counter or LlmCallCounter())
    configurable: dict[str, Any] = {
        "thread_id": report.thread_id,
        "sessionmaker": ctx["sessionmaker"],
    }
    if ctx.get("embedder") is not None:
        configurable["embedder"] = ctx["embedder"]
    config["configurable"] = configurable
    if resume_key is not None:
        config["metadata"][RESUME_KEY] = resume_key
    return config


@asynccontextmanager
async def _report_run(
    ctx: dict[str, Any], report_id: str, user_id: str
) -> AsyncIterator[Report | None]:
    """Hold the report's run lock for the job and yield the report, read after taking the lock
    (None if it isn't the user's). If another job holds the lock, this one is deferred
    (`arq.Retry`): it may be a duplicate (it is ignored once it runs) or the next action arriving
    while the previous job finishes."""
    rid, uid = uuid.UUID(report_id), uuid.UUID(user_id)
    async with ctx["sessionmaker"]() as lock_session, lock_session.begin():
        if not await reports.try_lock_run(lock_session, rid):
            logger.info("Report busy, job deferred report_id=%s", report_id)
            raise Retry(defer=LOCK_RETRY_S)
        yield await _load(ctx, report_id, user_id, rid=rid, uid=uid)


async def _load(
    ctx: dict[str, Any],
    report_id: str,
    user_id: str,
    *,
    rid: uuid.UUID | None = None,
    uid: uuid.UUID | None = None,
) -> Report | None:
    async with ctx["sessionmaker"]() as session:
        return await reports.get_report(
            session, uid or uuid.UUID(user_id), rid or uuid.UUID(report_id)
        )


async def _set_status(
    ctx: dict[str, Any], report: Report, status: ReportStatus, *, error: str | None = None
) -> None:
    async with ctx["sessionmaker"]() as session:
        await reports.set_status(session, report.user_id, report.id, status, error=error)
        await session.commit()
    report.status = status
    await ctx["events"].publish(report.id, "status", {"status": status.value})


async def _fail(ctx: dict[str, Any], report: Report, message: str) -> None:
    """Mark the run failed: the message is stored and sent before the status, so a client that
    sees `failed` already has it."""
    async with ctx["sessionmaker"]() as session:
        await reports.set_status(
            session, report.user_id, report.id, ReportStatus.failed, error=message
        )
        await session.commit()
    report.status = ReportStatus.failed
    events: EventBus = ctx["events"]
    await events.publish(report.id, "failure", {"message": message})
    await events.publish(report.id, "status", {"status": ReportStatus.failed.value})


async def _fail_quietly(ctx: dict[str, Any], report: Report, message: str) -> None:
    try:
        await _fail(ctx, report, message)
    except Exception as exc:
        logger.warning("Failure not recorded report_id=%s (%s)", report.id, type(exc).__name__)


def _log_failure(message: str, report_id: uuid.UUID, exc: BaseException, **extra: Any) -> None:
    """Log the exception type and where it was raised, but not its message: a validation error
    quotes the user's own input (outline edits, feedback), which must not reach the logs."""
    frames = traceback.format_list(traceback.extract_tb(exc.__traceback__))
    logger.error(
        "%s report_id=%s (%s)",
        message,
        report_id,
        type(exc).__name__,
        extra={**extra, "trace": "".join(frames)},
    )


async def _record_llm_calls(ctx: dict[str, Any], user_id: uuid.UUID, calls: int) -> None:
    """Best effort: a usage write that fails is logged and doesn't change the run's outcome."""
    if calls <= 0:
        return
    try:
        async with ctx["sessionmaker"]() as session:
            await record_llm_calls(session, user_id, calls)
            await session.commit()
    except Exception as exc:
        logger.warning("LLM calls not recorded (%s)", type(exc).__name__, extra={"calls": calls})


def _ignored(job: str, report_id: str, reason: str) -> str:
    logger.info("Job ignored job=%s report_id=%s reason=%s", job, report_id, reason)
    return "ignored"
