"""route_feedback node (RP-16): turning feedback into an action. Graph-level behaviour is in
test_graph.py; the database guarantees (byte-identical sections, stable labels) are in
tests/db/test_feedback_graph.py.

Cases: `done` finalizes without the LLM; an explicit section is an edit (or a source
replacement when it asks for other sources) without the LLM, and an unknown one asks which
section; an empty request asks a question; the classifier's ambiguous answer becomes a
`needs_clarification` payload with its question (or a generic one); unknown ids are dropped and
an action left with no target asks again; an answer that doesn't parse twice asks again; add
inserts after the chosen section or at the end; remove drops the sections and their drafts but
never every section; weak sources are those whose claims held up less than half, or every cited
source when none is weak; "more detail" raises the passage cap; replacing sources passes the
exclusions to search.
"""

import uuid
from typing import Any

import pytest
from langchain_core.runnables import RunnableLambda

from app.agents.research.graph import after_feedback
from app.agents.research.nodes import feedback
from app.agents.research.nodes.feedback import (
    DETAIL_MAX_PASSAGES,
    EMPTY_OUTLINE_QUESTION,
    GENERIC_QUESTION,
    UNKNOWN_SECTION_QUESTION,
    FeedbackDecision,
    route_feedback,
    wants_more_detail,
    wants_other_sources,
    weak_sources,
)
from app.agents.research.state import (
    DraftSentence,
    Evidence,
    FeedbackAction,
    FeedbackRequest,
    Outline,
    OutlineSection,
    SectionDraft,
    SourceRecord,
)

TITLES = ["Background", "Market size", "Policy", "Outlook"]


@pytest.fixture
def outline() -> Outline:
    return Outline(
        sections=[OutlineSection(title=t, subtopics=["a", "b"], queries=["q", "r"]) for t in TITLES]
    )


@pytest.fixture
def classifier(monkeypatch: pytest.MonkeyPatch):
    """Install a fake classifier answering with the given values in turn (an exception value
    is raised). Returns the list of prompts it saw."""
    prompts: list[str] = []

    def install(*answers: Any) -> list[str]:
        queue = list(answers)

        def answer(prompt: Any) -> Any:
            prompts.append(prompt.to_string())
            value = queue.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        monkeypatch.setattr(feedback, "get_llm", lambda tier, *, schema: RunnableLambda(answer))
        return prompts

    return install


def state(outline: Outline, request: dict, **extra: Any) -> dict:
    return {
        "report_id": str(uuid.uuid4()),
        "outline": outline,
        "feedback_request": FeedbackRequest.model_validate(request),
        **extra,
    }


# ---------------------------------------------------------------- no classifier


async def test_done_finalizes_without_the_llm(outline: Outline, classifier) -> None:
    prompts = classifier()
    result = await route_feedback(state(outline, {"action": "done"}))
    assert result == {"feedback": FeedbackAction(action="done"), "clarification": None}
    assert prompts == []


@pytest.mark.parametrize(
    ("message", "action"),
    [
        ("Make it shorter", "edit_section"),
        ("Add more detail on costs", "edit_section"),
        ("Please use different sources here", "replace_sources"),
        ("Replace the sources with more reliable ones", "replace_sources"),
    ],
)
async def test_explicit_section_overrides_the_classifier(
    outline: Outline, classifier, message: str, action: str
) -> None:
    prompts = classifier()
    target = outline.sections[2].id
    result = await route_feedback(
        state(outline, {"message": f"  {message} ", "section_id": target})
    )
    assert result["feedback"] == FeedbackAction(
        action=action, section_ids=[target], instructions=message
    )
    assert result["clarification"] is None
    assert prompts == []


async def test_unknown_explicit_section_asks_which(outline: Outline, classifier) -> None:
    classifier()
    result = await route_feedback(state(outline, {"message": "Shorter", "section_id": "gone"}))
    assert result["feedback"].action == "needs_clarification"
    assert result["clarification"] == UNKNOWN_SECTION_QUESTION


async def test_empty_request_asks_a_question(outline: Outline, classifier) -> None:
    prompts = classifier()
    result = await route_feedback(state(outline, {"message": "   "}))
    assert result["clarification"] == GENERIC_QUESTION
    assert prompts == []


# ---------------------------------------------------------------- classifier


async def test_ambiguous_request_gives_a_needs_clarification_payload(
    outline: Outline, classifier
) -> None:
    prompts = classifier(
        FeedbackDecision(action="needs_clarification", question="Which section is too long?")
    )
    result = await route_feedback(state(outline, {"message": "It's too long"}))

    assert result == {
        "feedback": FeedbackAction(
            action="needs_clarification", instructions="Which section is too long?"
        ),
        "clarification": "Which section is too long?",
    }
    # The request and the section list are delimited data in the prompt.
    (prompt,) = prompts
    assert "<request>It's too long</request>" in prompt
    assert f"id={outline.sections[0].id} title=Background" in prompt


async def test_clarification_without_a_question_uses_the_generic_one(
    outline: Outline, classifier
) -> None:
    classifier(FeedbackDecision(action="needs_clarification"))
    result = await route_feedback(state(outline, {"message": "Hmm"}))
    assert result["clarification"] == GENERIC_QUESTION


async def test_unknown_ids_are_dropped_and_no_target_asks_again(
    outline: Outline, classifier
) -> None:
    known = outline.sections[1].id
    classifier(
        FeedbackDecision(action="edit_section", section_ids=["made-up", known], instructions="x"),
        FeedbackDecision(action="edit_section", section_ids=["made-up"], instructions="x"),
    )
    first = await route_feedback(state(outline, {"message": "Fix market size"}))
    assert first["feedback"].section_ids == [known]

    second = await route_feedback(state(outline, {"message": "Fix the other bit"}))
    assert second["feedback"].action == "needs_clarification"
    assert second["clarification"] == GENERIC_QUESTION


async def test_answer_that_never_parses_asks_again(outline: Outline, classifier) -> None:
    prompts = classifier(ValueError("bad json"), None)
    result = await route_feedback(state(outline, {"message": "Change it"}))
    assert result["clarification"] == GENERIC_QUESTION
    assert len(prompts) == 2  # one retry


async def test_provider_errors_propagate(outline: Outline, classifier) -> None:
    classifier(TimeoutError("provider down"))
    with pytest.raises(TimeoutError):
        await route_feedback(state(outline, {"message": "Change it"}))


@pytest.mark.parametrize(
    ("after", "position", "expected"),
    [
        (0, 1, ["Background", "Safety", "Market size", "Policy", "Outlook"]),
        (3, 4, ["Background", "Market size", "Policy", "Outlook", "Safety"]),
        (None, 4, ["Background", "Market size", "Policy", "Outlook", "Safety"]),
    ],
)
async def test_add_inserts_at_the_chosen_position(
    outline: Outline, classifier, after: int | None, position: int, expected: list[str]
) -> None:
    insert_after = None if after is None else outline.sections[after].id
    classifier(
        FeedbackDecision(
            action="add_section", new_section_title=" Safety ", insert_after=insert_after
        )
    )
    result = await route_feedback(state(outline, {"message": "Add a safety section"}))

    titles = [s.title for s in result["outline"].sections]
    assert titles == expected
    new = result["outline"].sections[position]
    assert result["feedback"].section_ids == [new.id] and result["feedback"].position == position
    assert new.queries == [] and new.subtopics == []  # gen_queries derives them


async def test_add_without_a_title_asks_again(outline: Outline, classifier) -> None:
    classifier(FeedbackDecision(action="add_section", question="What should it cover?"))
    result = await route_feedback(state(outline, {"message": "Add a section"}))
    assert result["clarification"] == "What should it cover?"
    assert "outline" not in result


async def test_remove_drops_sections_and_their_drafts(outline: Outline, classifier) -> None:
    removed = outline.sections[2].id
    classifier(FeedbackDecision(action="remove_section", section_ids=[removed]))
    result = await route_feedback(state(outline, {"message": "Drop policy"}))
    assert [s.title for s in result["outline"].sections] == ["Background", "Market size", "Outlook"]
    assert result["sections"] == {removed: None}


async def test_removing_every_section_asks_again(outline: Outline, classifier) -> None:
    classifier(
        FeedbackDecision(action="remove_section", section_ids=[s.id for s in outline.sections])
    )
    result = await route_feedback(state(outline, {"message": "Delete everything"}))
    assert result["clarification"] == EMPTY_OUTLINE_QUESTION
    assert "outline" not in result


# ---------------------------------------------------------------- helpers and dispatch


def _record(key: str) -> SourceRecord:
    return SourceRecord(source_key=key, url=f"https://{key}.test/p", domain=f"{key}.test")


def _draft(section_id: str, support: dict[str, float]) -> SectionDraft:
    keys = ["a", "b", "c"]
    return SectionDraft(
        section_id=section_id,
        title="t",
        sentences=[DraftSentence(text="s.", evidence_ids=[f"e{k}" for k in keys])],
        evidence=[Evidence(id=f"e{k}", source_key=k, text="p") for k in keys],
        source_support=support,
    )


def test_weak_sources_are_those_below_half() -> None:
    sources = {k: _record(k) for k in "abc"}
    urls, domains = weak_sources(_draft("s", {"a": 1.0, "b": 0.25, "c": 0.5}), sources)
    assert urls == ["https://b.test/p"] and domains == ["b.test"]


def test_without_weak_sources_every_cited_source_is_replaced() -> None:
    sources = {k: _record(k) for k in "abc"}
    urls, _ = weak_sources(_draft("s", {}), sources)
    assert urls == ["https://a.test/p", "https://b.test/p", "https://c.test/p"]


@pytest.mark.parametrize(
    ("text", "detail", "other_sources"),
    [
        ("Add more detail please", True, False),
        ("Go in-depth on costs", True, False),
        ("Make it shorter", False, False),
        ("Use other sources", False, True),
        ("I don't trust these sources, find better sources", False, True),
    ],
)
def test_request_wording(text: str, detail: bool, other_sources: bool) -> None:
    assert wants_more_detail(text) is detail
    assert wants_other_sources(text) is other_sources


def _dispatch_state(outline: Outline, action: FeedbackAction) -> dict:
    target = outline.sections[0].id
    return {
        "report_id": "r",
        "outline": outline,
        "feedback": action,
        "sections": {target: _draft(target, {"a": 0.0, "b": 1.0})},
        "sources": {k: _record(k) for k in "abc"},
    }


def test_more_detail_edit_raises_the_passage_cap(outline: Outline) -> None:
    target = outline.sections[0].id
    action = FeedbackAction(action="edit_section", section_ids=[target], instructions="More detail")
    (send,) = after_feedback(_dispatch_state(outline, action))
    assert send.arg["max_passages"] == DETAIL_MAX_PASSAGES
    assert send.arg["previous"].section_id == target


def test_plain_edit_keeps_the_default_cap(outline: Outline) -> None:
    target = outline.sections[0].id
    action = FeedbackAction(action="edit_section", section_ids=[target], instructions="Shorter")
    (send,) = after_feedback(_dispatch_state(outline, action))
    assert "max_passages" not in send.arg


def test_replace_sources_passes_exclusions_and_no_previous_draft(outline: Outline) -> None:
    target = outline.sections[0].id
    action = FeedbackAction(action="replace_sources", section_ids=[target], instructions="x")
    (send,) = after_feedback(_dispatch_state(outline, action))
    assert send.arg["exclude_urls"] == ["https://a.test/p"]
    assert send.arg["exclude_domains"] == ["a.test"]
    assert "previous" not in send.arg  # its citations point at sources being replaced
