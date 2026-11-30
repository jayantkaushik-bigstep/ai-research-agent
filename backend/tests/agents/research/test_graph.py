"""Research graph wiring and HITL (RP-15), with a fake LLM, search, fetch and embeddings and an
in-memory checkpointer. The Postgres-checkpointer restart test is tests/db/test_graph_restart.py.

Cases: the run pauses at the outline with the planned outline; resuming with an edited outline
(one section removed, one added without queries) drafts exactly the edited sections, deriving the
new section's queries; the run then pauses at feedback after assembling; `done` ends the run.
Feedback (RP-16): feedback on one section re-runs only that section, with the previous draft and
the instructions, without asking the classifier; an unclear request pauses again with the
question; adding a section researches only the new one, at the chosen position; removing one
researches nothing and reassembles; asking a section for other sources searches again without
its old sources. A section with no usable source skips the writer; a fresh graph object on the
same checkpointer resumes the run; the Mermaid export writes the diagram between its markers and
keeps the rest of the file. Router details are in test_feedback.py.
"""

import re
import uuid
from typing import Any

import pytest
from langchain_core.runnables import RunnableLambda
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from app.agents.research import graph as research_graph
from app.agents.research.graph import build_graph, checkpoint_serde, gen_queries
from app.agents.research.nodes import feedback, plan, read, search, verify, write
from app.agents.research.nodes.feedback import FeedbackDecision
from app.agents.research.state import DraftSentence, Outline, OutlineSection
from app.config import Settings
from app.db.models import SectionStatus
from app.providers.embeddings import FakeEmbedder
from app.providers.fetch import FetchResult
from app.providers.search import FakeSearch, FallbackSearch, SearchHit
from scripts import export_graphs

PLANNED = ["Background", "Market size", "Policy", "Outlook"]


class Fakes:
    """Records what the fake LLM and search were asked, and what assemble received."""

    def __init__(self) -> None:
        self.queries: list[str] = []
        self.writes: list[str] = []  # section titles, in call order
        self.revisions: list[str] = []  # prompt text of every write, in call order
        self.assembled: list[dict] = []
        self.empty_sections: set[str] = set()  # titles whose search finds nothing
        self.decision: FeedbackDecision | None = None  # the fake classifier's answer
        self.classified: list[str] = []  # requests the classifier was asked about


class FakeFetcher:
    async def __aenter__(self) -> "FakeFetcher":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def fetch(self, url: str) -> FetchResult:
        text = f"Passage about {url}. It has enough words to be a useful passage of evidence."
        return FetchResult(url=url, ok=True, text=text, http_status=200)


class RecordingSearch(FakeSearch):
    def __init__(self, fakes: Fakes) -> None:
        self.fakes = fakes

    async def search(self, query: str, k: int):
        self.fakes.queries.append(query)
        if any(query.startswith(t) for t in self.fakes.empty_sections):
            return []
        # A host per result, so replacing sources (which excludes domains) has others to use.
        slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
        return [
            SearchHit(f"https://{slug}-{i}.example.test/page", f"{query} {i}", "", self.name)
            for i in range(1, k + 1)
        ]


def install_fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
    """Patch the LLM, search, fetch, embeddings and verify settings; returns the recorder."""
    f = Fakes()

    def plan_llm(tier: str, *, schema: type) -> Any:
        return RunnableLambda(
            lambda _: Outline(
                sections=[
                    OutlineSection(
                        title=t, subtopics=["one", "two"], queries=[f"{t} q1", f"{t} q2"]
                    )
                    for t in PLANNED
                ]
            )
        )

    def write_llm(tier: str, *, schema: type) -> Any:
        def answer(prompt: Any) -> Any:
            text = prompt.to_string()
            title = re.search(r"Title: (.+)", text).group(1).strip()
            f.writes.append(title)
            f.revisions.append(text)
            first = re.search(r'<evidence id="([^"]+)"', text).group(1)
            # A revision follows its instructions, as a real writer would; otherwise the
            # re-rendered section would equal the stored one and assemble would rightly skip it.
            # ([^<]* skips the system prompt's mention of the tag, which has no closing tag.)
            asked = re.search(r"<instructions>([^<]*)</instructions>", text)
            suffix = f" ({asked.group(1)})" if asked and asked.group(1).strip() else ""
            return schema(
                sentences=[
                    DraftSentence(text=f"{title} claim {i}{suffix}.", evidence_ids=[first])
                    for i in range(3)
                ]
            )

        return RunnableLambda(answer)

    async def assemble(state: dict) -> dict:
        f.assembled.append(state)
        return {}

    def classifier_llm(tier: str, *, schema: type) -> Any:
        def answer(prompt: Any) -> Any:
            f.classified.append(prompt.to_string())
            assert f.decision is not None, "the classifier wasn't expected to be called"
            return f.decision

        return RunnableLambda(answer)

    monkeypatch.setattr(plan, "get_llm", plan_llm)
    monkeypatch.setattr(write, "get_llm", write_llm)
    monkeypatch.setattr(feedback, "get_llm", classifier_llm)
    monkeypatch.setattr(
        verify, "get_settings", lambda: Settings(_env_file=None, pipeline_version="v1")
    )
    monkeypatch.setattr(
        search, "get_search_provider", lambda: FallbackSearch([RecordingSearch(f)], 5)
    )
    monkeypatch.setattr(read, "open_fetcher", FakeFetcher)
    monkeypatch.setattr(read, "get_embedder", FakeEmbedder)
    f.assemble = assemble
    return f


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
    return install_fakes(monkeypatch)


def saver() -> InMemorySaver:
    """An in-memory checkpointer with the production serializer, so every test here also
    proves each state type survives a checkpoint (a missing one would load as a dict)."""
    return InMemorySaver(serde=checkpoint_serde())


def new_run(fakes: Fakes, saver: InMemorySaver):
    app = build_graph(saver, assemble=fakes.assemble)
    config = {"configurable": {"thread_id": uuid.uuid4().hex}}
    start = {
        "user_id": str(uuid.uuid4()),
        "report_id": str(uuid.uuid4()),
        "topic": "Battery swapping",
    }
    return app, config, start


def interrupt_value(result: dict) -> dict:
    (pending,) = result["__interrupt__"]
    return pending.value


async def to_feedback(app, config, start) -> tuple[Outline, dict]:
    """Run to the outline pause, approve it unchanged, and run to the feedback pause."""
    outline = Outline.model_validate(interrupt_value(await app.ainvoke(start, config))["outline"])
    result = await app.ainvoke(Command(resume=outline.model_dump()), config)
    return outline, result


async def test_pauses_at_the_outline(fakes: Fakes) -> None:
    app, config, start = new_run(fakes, saver())
    result = await app.ainvoke(start, config)

    value = interrupt_value(result)
    assert value["type"] == "outline"
    assert [s["title"] for s in value["outline"]["sections"]] == PLANNED
    assert (await app.aget_state(config)).next == ("human_outline",)
    assert fakes.writes == []  # nothing researched before approval


async def test_edited_outline_drives_the_drafted_sections(fakes: Fakes) -> None:
    app, config, start = new_run(fakes, saver())
    planned = interrupt_value(await app.ainvoke(start, config))["outline"]["sections"]

    edited = [s for s in planned if s["title"] != "Policy"] + [
        {"title": "Charging networks", "subtopics": ["cost", "coverage"], "queries": []}
    ]
    result = await app.ainvoke(Command(resume={"sections": edited}), config)

    assert interrupt_value(result)["type"] == "feedback"
    state = (await app.aget_state(config)).values
    titles = [s.title for s in state["outline"].sections]
    assert titles == ["Background", "Market size", "Outlook", "Charging networks"]
    assert {d.title for d in state["sections"].values()} == set(titles)
    assert set(state["sections"]) == {s.id for s in state["outline"].sections}
    assert sorted(fakes.writes) == sorted(titles)
    # The added section had no queries: they were derived from its title and subtopics.
    assert "Charging networks" in fakes.queries
    assert "Charging networks cost" in fakes.queries
    # assemble ran once, on the edited sections only.
    (assembled,) = fakes.assembled
    assert set(assembled["sections"]) == set(state["sections"])


async def test_pauses_at_feedback_and_done_ends_the_run(fakes: Fakes) -> None:
    app, config, start = new_run(fakes, saver())
    _, result = await to_feedback(app, config, start)

    assert interrupt_value(result) == {
        "type": "feedback",
        "report_id": start["report_id"],
        "clarification": None,
    }
    assert (await app.aget_state(config)).next == ("human_feedback",)

    await app.ainvoke(Command(resume={"action": "done"}), config)
    snapshot = await app.aget_state(config)
    assert snapshot.next == ()
    assert snapshot.values["feedback"].action == "done"


async def test_explicit_section_edit_reruns_only_that_section(fakes: Fakes) -> None:
    app, config, start = new_run(fakes, saver())
    outline, _ = await to_feedback(app, config, start)
    before = (await app.aget_state(config)).values["sections"]
    target = outline.sections[1]
    fakes.writes.clear()
    fakes.revisions.clear()

    result = await app.ainvoke(
        Command(resume={"message": "More numbers", "section_id": target.id}), config
    )

    assert interrupt_value(result)["type"] == "feedback"  # back for more feedback
    assert fakes.writes == [target.title]
    (revision,) = fakes.revisions
    previous_text = before[target.id].sentences[0].text
    assert previous_text in revision and "<instructions>More numbers</instructions>" in revision
    after = (await app.aget_state(config)).values["sections"]
    assert after[target.id] != before[target.id]  # the edit changed the section...
    for section_id, draft in before.items():
        if section_id != target.id:
            assert after[section_id] == draft  # ...and nothing else
    assert len(fakes.assembled) == 2
    assert fakes.classified == []  # an explicit section skips the classifier


async def test_unclear_request_pauses_again_with_the_question(fakes: Fakes) -> None:
    app, config, start = new_run(fakes, saver())
    outline, _ = await to_feedback(app, config, start)
    fakes.writes.clear()
    fakes.decision = FeedbackDecision(
        action="needs_clarification", question="Which part should be shorter?"
    )

    result = await app.ainvoke(Command(resume={"message": "Make it shorter"}), config)

    assert interrupt_value(result)["clarification"] == "Which part should be shorter?"
    assert fakes.writes == [] and len(fakes.assembled) == 1
    # The answer, on one section, clears the question.
    result = await app.ainvoke(
        Command(resume={"message": "This one", "section_id": outline.sections[0].id}), config
    )
    assert interrupt_value(result)["clarification"] is None
    assert fakes.writes == [outline.sections[0].title]


async def test_add_section_researches_only_the_new_one_at_its_position(fakes: Fakes) -> None:
    app, config, start = new_run(fakes, saver())
    outline, _ = await to_feedback(app, config, start)
    fakes.writes.clear()
    fakes.decision = FeedbackDecision(
        action="add_section",
        new_section_title="Safety",
        insert_after=outline.sections[0].id,
        instructions="Add a section on battery safety",
    )

    await app.ainvoke(Command(resume={"message": "Add a section on safety"}), config)

    state = (await app.aget_state(config)).values
    titles = [s.title for s in state["outline"].sections]
    assert titles == ["Background", "Safety", "Market size", "Policy", "Outlook"]
    assert fakes.writes == ["Safety"]
    assert set(fakes.assembled[-1]["sections"]) == {s.id for s in state["outline"].sections}


async def test_remove_section_researches_nothing_and_reassembles(fakes: Fakes) -> None:
    app, config, start = new_run(fakes, saver())
    outline, _ = await to_feedback(app, config, start)
    fakes.writes.clear()
    removed = outline.sections[2]
    fakes.decision = FeedbackDecision(action="remove_section", section_ids=[removed.id])

    result = await app.ainvoke(Command(resume={"message": "Drop the policy part"}), config)

    assert interrupt_value(result)["type"] == "feedback"
    assert fakes.writes == []
    state = (await app.aget_state(config)).values
    assert removed.id not in state["sections"]
    assert [s.title for s in state["outline"].sections] == ["Background", "Market size", "Outlook"]
    assert len(fakes.assembled) == 2 and removed.id not in fakes.assembled[-1]["sections"]


async def test_other_sources_research_the_section_without_its_old_sources(fakes: Fakes) -> None:
    app, config, start = new_run(fakes, saver())
    outline, _ = await to_feedback(app, config, start)
    target = outline.sections[0]
    state = (await app.aget_state(config)).values
    old_keys = {e.source_key for e in state["sections"][target.id].evidence}
    old_domains = {state["sources"][k].domain for k in old_keys}

    await app.ainvoke(
        Command(resume={"message": "Use more reliable sources", "section_id": target.id}),
        config,
    )

    state = (await app.aget_state(config)).values
    new_keys = {e.source_key for e in state["sections"][target.id].evidence}
    assert new_keys and not new_keys & old_keys
    assert not {state["sources"][k].domain for k in new_keys} & old_domains
    assert fakes.classified == []


async def test_section_without_usable_sources_skips_the_writer(fakes: Fakes) -> None:
    fakes.empty_sections = {"Policy"}
    app, config, start = new_run(fakes, saver())
    await to_feedback(app, config, start)

    assert "Policy" not in fakes.writes
    sections = (await app.aget_state(config)).values["sections"]
    policy = next(d for d in sections.values() if d.title == "Policy")
    assert policy.status == SectionStatus.insufficient_sources and policy.note


async def test_a_new_graph_object_on_the_same_saver_resumes(fakes: Fakes) -> None:
    shared = saver()
    app, config, start = new_run(fakes, shared)
    outline = interrupt_value(await app.ainvoke(start, config))["outline"]

    restarted = build_graph(shared, assemble=fakes.assemble)  # e.g. the next worker job
    result = await restarted.ainvoke(Command(resume=outline), config)
    assert interrupt_value(result)["type"] == "feedback"


def test_gen_queries_keeps_planned_queries() -> None:
    section = OutlineSection(title="T", subtopics=["a"], queries=["planned"])
    assert gen_queries({"section": section}) == {}


def test_export_replaces_only_the_diagram_between_markers() -> None:
    doc = f"# Architecture\n\nIntro.\n\n{export_graphs.START}\nold\n{export_graphs.END}\n\nOutro.\n"
    text = export_graphs.updated(doc)
    assert "Intro." in text and "Outro." in text and "\nold\n" not in text
    assert "```mermaid" in text and "human_feedback" in text and "section_worker" in text
    assert text.count(export_graphs.START) == 1
    assert export_graphs.updated(text) == text  # rerunning changes nothing


def test_export_appends_the_diagram_when_markers_are_missing() -> None:
    text = export_graphs.updated("# Architecture\n\nIntro.\n")
    assert text.startswith("# Architecture\n\nIntro.\n\n" + export_graphs.START)
    assert text.endswith(export_graphs.END + "\n")


def test_committed_architecture_doc_is_up_to_date() -> None:
    doc = export_graphs.DEFAULT_OUTPUT.read_text(encoding="utf-8")
    assert export_graphs.updated(doc) == doc, "run: uv run python scripts/export_graphs.py"


def test_checkpointer_uses_a_plain_libpq_url() -> None:
    url = research_graph.checkpointer_conninfo("postgresql+psycopg://rp:pw@localhost:5432/rp")
    assert url == "postgresql://rp:pw@localhost:5432/rp"
