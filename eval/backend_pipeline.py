"""Drives the ResearchPilot backend for the eval runner (T48), in-process.

A real run executes in the backend's environment (`uv run --project ../backend`, see
run_eval.py), so `app.*` is imported only inside `BackendPipeline` and `configure_backend`; the
pure helpers below (and eval's tests, in eval's own environment) never need it.

One topic, headless, like a user would through the UI (minus the worker queue):
1. A report row for the eval user is created, and the research graph starts on a Postgres
   checkpointer (the worker's), tagged by `run_config()` with `pipeline:v1|v2`, the run's tag
   and the root run name `research`.
2. At the outline pause the planned outline is approved unchanged.
3. At the feedback pause one scripted edit is sent for the first drafted section
   (`EDIT_INSTRUCTIONS`); the sections and labels are read before and after, to check the edit
   stayed in its section (Contract 2). Then `done` ends the run.
4. `ingest` puts the finished report into its knowledge base (`app.kb.ingest`).

The feedback resume value follows whichever contract the installed backend has: RP-15's
`FeedbackAction` (`{"action": "edit_section", "section_ids", "instructions"}`) on main today, or
RP-16's `FeedbackRequest` (`{"message", "section_id"}`) once it merges; both target the section
explicitly, so neither calls the feedback classifier.

5. `chat` asks one question in a fresh conversation: the chat graph runs without a
   checkpointer (empty history), and its final state becomes a `ChatTurnSnapshot`
   (`turn_snapshot`): `refused` comes from the answer's `not_found` flag, never from the reply
   text; `contexts` are the graph's retrieved passages, or, when the score gate refused (no
   passages), the same top-k retrieved again without the gate, so retrieval is still graded.

Quotas are not applied (the runner calls the graph directly, not the API).
"""

import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from dataset_schema import Topic
from evaluators.chat import ChatTurnSnapshot
from evaluators.report import ReportSnapshot

# A user of its own, so eval reports never show up in the local user's list.
EVAL_USER_ID = uuid.UUID("00000000-0000-4000-8000-0000000000e7")
EVAL_USER_EMAIL = "eval@researchpilot.invalid"
RUN_NAME = "research"  # root run name of the research graph, for system_metrics `root_names`
EDIT_INSTRUCTIONS = "Add more detail and one concrete example, keeping every statement cited."
SKIPPED_SECTION = "insufficient_sources"

ChatFn = Callable[[str, str, list[dict[str, Any]]], Awaitable[ChatTurnSnapshot]]
# Resume value in (None to start), next pause's value out (None when the run has ended).
Advance = Callable[[Any], Awaitable[dict[str, Any] | None]]
ReadReport = Callable[[], Awaitable[dict[str, Any]]]


# ---------------------------------------------------------------- pure helpers


def feedback_resume(section_id: str, instructions: str, *, routed: bool) -> dict[str, Any]:
    """The resume value for an explicit edit of one section (see the module docstring)."""
    if routed:
        return {"message": instructions, "section_id": section_id}
    return {"action": "edit_section", "section_ids": [section_id], "instructions": instructions}


def pick_edit_target(sections: list[dict[str, Any]]) -> str | None:
    """Id of the first section (by position) that was drafted; None if there is none."""
    for s in sorted(sections, key=lambda s: s["position"]):
        if s["status"] != SKIPPED_SECTION and s["content"].strip():
            return s["id"]
    return None


def edit_check(before: dict[str, Any], after: dict[str, Any], target: str) -> dict[str, Any]:
    """Did the edit change its section and leave every other section and label as it was?"""
    old = {s["id"]: s for s in before["sections"]}
    new = {s["id"]: s for s in after["sections"]}

    def same(a: dict | None, b: dict | None) -> bool:
        keys = ("title", "content", "version")
        return a is not None and b is not None and all(a[k] == b[k] for k in keys)

    others = [i for i in old if i != target]
    return {
        "section_id": target,
        "target_changed": target in new and not same(old.get(target), new[target]),
        "target_version": [old[target]["version"], new.get(target, {}).get("version")],
        "others_unchanged": set(new) == set(old) and all(same(old[i], new[i]) for i in others),
        "labels_stable": all(
            after["labels"].get(url) == label for url, label in before["labels"].items()
        ),
    }


async def drive_report(
    advance: Advance, read_report: ReadReport, *, routed: bool, clock=time.monotonic
) -> dict[str, Any]:
    """Run one report through both pauses: approve the outline, edit one section, finish.

    Returns the edit measurement (`edit_check` plus `seconds`), or `{"skipped": reason}`.
    """
    pause = await advance(None)
    if not pause or pause.get("type") != "outline":
        raise RuntimeError(f"expected the outline pause, got {_kind(pause)}")
    pause = await advance(pause["outline"])  # approved as planned
    _expect_feedback(pause)

    before = await read_report()
    target = pick_edit_target(before["sections"])
    if target is None:
        edit: dict[str, Any] = {"skipped": "no drafted section to edit"}
    else:
        start = clock()
        pause = await advance(feedback_resume(target, EDIT_INSTRUCTIONS, routed=routed))
        _expect_feedback(pause)
        if pause.get("clarification"):
            raise RuntimeError("the scripted edit was answered with a clarification question")
        edit = edit_check(before, await read_report(), target) | {"seconds": clock() - start}

    pause = await advance({"action": "done"})
    if pause is not None:
        raise RuntimeError(f"expected the run to end after done, got {_kind(pause)}")
    return edit


def _expect_feedback(pause: dict[str, Any] | None) -> None:
    if not pause or pause.get("type") != "feedback":
        raise RuntimeError(f"expected the feedback pause, got {_kind(pause)}")


def _kind(pause: dict[str, Any] | None) -> str:
    return "the end of the run" if pause is None else repr(pause.get("type"))


def turn_snapshot(
    question: str, answer: dict[str, Any], chunks: list[dict[str, Any]]
) -> ChatTurnSnapshot:
    """The `ChatTurnSnapshot` evaluators grade, from one chat turn.

    `answer` is the graph's `ChatAnswer` as JSON (`content`, `citations`, `not_found`); `chunks`
    are the retrieved chunks in rank order (`content`, `section_id`, `section_title`, `score`).
    The graph cites per (section, source label); the snapshot has one citation per section with
    its labels in first-cited order.
    """
    by_section: dict[str, dict[str, Any]] = {}
    for c in answer["citations"]:
        cited = by_section.setdefault(
            c["section_id"],
            {"section_id": c["section_id"], "section_title": c["section_title"], "labels": []},
        )
        if c["source_label"] not in cited["labels"]:
            cited["labels"].append(c["source_label"])
    return ChatTurnSnapshot(
        question=question,
        answer=answer["content"],
        refused=answer["not_found"],
        contexts=[
            {
                "text": c["content"],
                "section_id": c["section_id"],
                "section_title": c["section_title"] or c["section_id"],
                "score": c["score"],
            }
            for c in chunks
        ],
        citations=[
            {
                "section_id": c["section_id"],
                "section_title": c["section_title"],
                "source_labels": c["labels"],
            }
            for c in by_section.values()
        ],
    )


def snapshot_from_state(
    topic: Topic,
    report: dict[str, Any],
    drafts: dict[str, dict[str, Any]],
    sources: dict[str, dict[str, Any]],
) -> ReportSnapshot:
    """The `ReportSnapshot` evaluators grade, from the stored report and the final graph state.

    `report` is what `read_report` returns (sections as stored, sources with their labels);
    `drafts` and `sources` are the state's `sections` and `sources`, as JSON. Section text is
    the stored, rendered content. A claim is a draft sentence with the evidence passages it
    cites, labelled by the stored label of the passage's source; a sentence left with no
    labelled citation is dropped, as assemble drops it (Contract 1). Uncited sources (no label)
    are left out.
    """
    labels = {s["url"]: s["label"] for s in report["sources"] if s["label"]}
    sections = []
    for stored in sorted(report["sections"], key=lambda s: s["position"]):
        draft = drafts.get(stored["id"], {})
        evidence = {e["id"]: e for e in draft.get("evidence", [])}
        claims = []
        for sentence in draft.get("sentences", []):
            citations = []
            for eid in sentence["evidence_ids"]:
                passage = evidence.get(eid)
                source = sources.get(passage["source_key"]) if passage else None
                label = labels.get(source["url"]) if source else None
                if label:
                    citations.append({"source_label": label, "evidence": passage["text"]})
            if citations:
                claims.append({"sentence": sentence["text"], "citations": citations})
        sections.append({"title": stored["title"], "text": stored["content"], "claims": claims})
    return ReportSnapshot(
        topic_id=topic.id,
        topic=topic.topic,
        sections=sections,
        sources=[
            {k: s[k] for k in ("label", "url", "domain", "fetched_ok")}
            for s in report["sources"]
            if s["label"]
        ],
    )


# ---------------------------------------------------------------- backend


def configure_backend(version: str) -> Any:
    """Point the backend at pipeline `version` (v1: verify off, v2: on) and set up tracing.

    Must run before any backend code reads its settings. Returns the backend `Settings`.
    """
    os.environ["PIPELINE_VERSION"] = version
    os.environ["VERIFY_ENABLED"] = "true" if version == "v2" else "false"
    from app.config import get_settings
    from app.observability import configure_tracing

    get_settings.cache_clear()
    settings = get_settings()
    configure_tracing(settings)
    return settings


def app_model_env(settings: Any) -> dict[str, str]:
    """The app's strong models, for the judge's self-grading guard: `.env` values the backend
    read from its file are not in `os.environ`."""
    models = {
        "MODEL_STRONG": settings.model_strong,
        "FALLBACK_MODEL_STRONG": settings.fallback_model_strong,
    }
    return {k: v for k, v in models.items() if v}


class BackendPipeline:
    """The runner's pipeline on the real backend. Open with `BackendPipeline.open(settings)`."""

    chat_skip_reason = ""  # never skipped: `chat` is always set

    def __init__(
        self, settings: Any, graph: Any, chat_graph: Any, sessionmaker: Any, *, routed: bool
    ) -> None:
        self.settings = settings
        self.graph = graph
        self.chat_graph = chat_graph
        self.sessionmaker = sessionmaker
        self.routed = routed
        self.chat: ChatFn | None = self._chat_turn
        self.tracing = settings.langsmith_api_key is not None
        self.langsmith_project = settings.langsmith_project

    @classmethod
    @asynccontextmanager
    async def open(cls, settings: Any) -> AsyncIterator["BackendPipeline"]:
        from app.agents.chat.graph import build_chat_graph
        from app.agents.research import state as research_state
        from app.agents.research.graph import build_graph, postgres_checkpointer
        from app.db.session import get_engine, get_sessionmaker

        async with postgres_checkpointer(settings.database_url) as saver:
            routed = hasattr(research_state, "FeedbackRequest")  # RP-16's resume contract
            try:
                yield cls(
                    settings,
                    build_graph(saver),
                    build_chat_graph(),  # no checkpointer: every question starts a fresh chat
                    get_sessionmaker(),
                    routed=routed,
                )
            finally:
                await get_engine().dispose()

    async def generate(self, topic: Topic, run_tag: str) -> dict[str, Any]:
        """Generate, edit and finish one report; returns its id, snapshot and edit check."""
        from app.db.models import ReportStatus
        from app.observability import run_config
        from langgraph.types import Command

        report_id = await self._new_report(topic)
        config = run_config(
            report_id,
            EVAL_USER_ID,
            self.settings.pipeline_version,
            run_name=RUN_NAME,
            extra_tags=[run_tag],
            settings=self.settings,
        )
        config["configurable"] = {"thread_id": report_id.hex}
        start = {"user_id": str(EVAL_USER_ID), "report_id": str(report_id), "topic": topic.topic}

        async def advance(resume: Any) -> dict[str, Any] | None:
            payload = start if resume is None else Command(resume=resume)
            result = await self.graph.ainvoke(payload, config)
            pending = result.get("__interrupt__")
            return pending[0].value if pending else None

        try:
            edit = await drive_report(advance, lambda: self._read(report_id), routed=self.routed)
        except BaseException:
            await self._set_status(report_id, ReportStatus.failed)
            raise
        values = (await self.graph.aget_state(config)).values
        snapshot = snapshot_from_state(
            topic,
            await self._read(report_id),
            {k: v.model_dump(mode="json") for k, v in values.get("sections", {}).items()},
            {k: v.model_dump(mode="json") for k, v in values.get("sources", {}).items()},
        )
        await self._set_status(report_id, ReportStatus.done)
        return {"report_id": str(report_id), "report": snapshot.model_dump(), "edit": edit}

    async def ingest(self, report_id: str) -> int:
        from app.kb.ingest import ingest_report

        async with self.sessionmaker() as session, session.begin():
            return await ingest_report(session, uuid.UUID(report_id))

    async def _chat_turn(
        self, report_id: str, question: str, history: list[dict[str, Any]]
    ) -> ChatTurnSnapshot:
        """Ask one question about an ingested report, as the chat API would (minus quotas)."""
        from app.kb.retriever import retrieve
        from app.observability import run_config
        from app.providers.embeddings import get_embedder

        if history:
            raise ValueError("eval questions are asked in a fresh conversation")
        rid = uuid.UUID(report_id)
        embedder = get_embedder(self.settings)
        config = run_config(
            rid,
            EVAL_USER_ID,
            self.settings.pipeline_version,
            run_name="chat",
            settings=self.settings,
        )
        config["configurable"] = {
            "sessionmaker": self.sessionmaker,
            "embedder": embedder,
            "settings": self.settings,
        }
        state = await self.chat_graph.ainvoke(
            {"user_id": str(EVAL_USER_ID), "report_id": report_id, "question": question}, config
        )
        chunks = [
            {
                "content": p.content,
                "section_id": p.section_id,
                "section_title": p.section_title,
                "score": p.score,
            }
            for p in state.get("passages", [])
        ]
        if not chunks:  # the score gate refused: grade what retrieval found without it
            ungated = self.settings.model_copy(update={"chat_min_score": None})
            async with self.sessionmaker() as session:
                found = await retrieve(
                    session, EVAL_USER_ID, rid, question, embedder=embedder, settings=ungated
                )
            chunks = [
                {
                    "content": c.content,
                    "section_id": str(c.section_id),
                    "section_title": c.section_title,
                    "score": c.score,
                }
                for c in found
            ]
        return turn_snapshot(question, state["answer"].model_dump(mode="json"), chunks)

    async def _new_report(self, topic: Topic) -> uuid.UUID:
        from app.db.models import Report, User
        from sqlalchemy.dialects.postgresql import insert

        report_id = uuid.uuid4()
        async with self.sessionmaker() as session, session.begin():
            await session.execute(
                insert(User)
                .values(id=EVAL_USER_ID, email=EVAL_USER_EMAIL, password_hash="!")  # no login
                .on_conflict_do_nothing(index_elements=[User.id])
            )
            await session.execute(
                insert(Report).values(
                    id=report_id,
                    user_id=EVAL_USER_ID,
                    topic=topic.topic,
                    thread_id=report_id.hex,
                    pipeline_version=self.settings.pipeline_version,
                )
            )
        return report_id

    async def _set_status(self, report_id: uuid.UUID, status: Any) -> None:
        from app.db.models import Report
        from sqlalchemy import update

        async with self.sessionmaker() as session, session.begin():
            await session.execute(
                update(Report)
                .where(Report.id == report_id, Report.user_id == EVAL_USER_ID)
                .values(status=status)
            )

    async def _read(self, report_id: uuid.UUID) -> dict[str, Any]:
        """The stored sections and sources of an eval report (ids as outline hex ids)."""
        from app.db.models import Report, Section, Source
        from sqlalchemy import select

        async with self.sessionmaker() as session:
            owned = select(Report.id).where(Report.id == report_id, Report.user_id == EVAL_USER_ID)
            sections = await session.execute(
                select(
                    Section.id,
                    Section.position,
                    Section.title,
                    Section.content,
                    Section.version,
                    Section.status,
                ).where(Section.report_id.in_(owned))
            )
            sources = await session.execute(
                select(Source.url, Source.domain, Source.label, Source.fetched_ok).where(
                    Source.report_id.in_(owned)
                )
            )
            stored = [row._asdict() for row in sources]
            return {
                "sections": [
                    {
                        "id": row.id.hex,
                        "position": row.position,
                        "title": row.title,
                        "content": row.content,
                        "version": row.version,
                        "status": str(row.status),
                    }
                    for row in sections
                ],
                "sources": stored,
                "labels": {s["url"]: s["label"] for s in stored if s["label"]},
            }
