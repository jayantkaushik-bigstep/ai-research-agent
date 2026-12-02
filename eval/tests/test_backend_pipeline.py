"""The backend adapter's pure parts (T48): no backend install, database or graph needed.

Cases: the edit resume value follows RP-15's `FeedbackAction` or RP-16's `FeedbackRequest`; the
edit target is the first drafted section by position (none if nothing was drafted); the edit
check flags a changed other section, a removed section and a relabelled source; the HITL drive
approves the planned outline unchanged, edits one section, then finishes, and skips the edit
with a reason when nothing was drafted; an unexpected pause or a clarification question fails
the topic; the snapshot cites evidence by stored label, drops a sentence left uncited and leaves
uncited sources out; a chat turn maps to one citation per section with its labels in order, a
refused turn keeps its contexts (so retrieval is graded) with no citations, and a chunk without
a section title falls back to its section id.
"""

import asyncio
import copy
from typing import Any

import pytest

from backend_pipeline import (
    EDIT_INSTRUCTIONS,
    drive_report,
    edit_check,
    feedback_resume,
    pick_edit_target,
    snapshot_from_state,
    turn_snapshot,
)
from dataset_schema import load

TOPIC = load()[0].topics[0]


def section(sid: str, position: int, **kw: Any) -> dict[str, Any]:
    return {
        "id": sid,
        "position": position,
        "title": f"Title {sid}",
        "content": f"Content {sid} [1].",
        "version": 1,
        "status": "ready",
    } | kw


REPORT = {
    "sections": [section("b", 1), section("a", 0, status="insufficient_sources"), section("c", 2)],
    "sources": [
        {"url": "https://x.example/1", "domain": "x.example", "label": "S1", "fetched_ok": True},
        {"url": "https://y.example/2", "domain": "y.example", "label": "S2", "fetched_ok": True},
        {"url": "https://z.example/3", "domain": "z.example", "label": None, "fetched_ok": True},
    ],
    "labels": {"https://x.example/1": "S1", "https://y.example/2": "S2"},
}


@pytest.mark.parametrize(
    ("routed", "expected"),
    [
        (
            False,
            {"action": "edit_section", "section_ids": ["s1"], "instructions": "More detail."},
        ),
        (True, {"message": "More detail.", "section_id": "s1"}),
    ],
)
def test_feedback_resume_matches_the_backend_contract(routed: bool, expected: dict) -> None:
    assert feedback_resume("s1", "More detail.", routed=routed) == expected


def test_edit_target_is_the_first_drafted_section() -> None:
    assert pick_edit_target(REPORT["sections"]) == "b"  # "a" comes first but wasn't drafted
    assert pick_edit_target([section("a", 0, content=" "), section("b", 1, status="weak")]) == "b"
    assert pick_edit_target([section("a", 0, status="insufficient_sources")]) is None


def edited(report: dict, target: str = "b") -> dict:
    after = copy.deepcopy(report)
    for s in after["sections"]:
        if s["id"] == target:
            s.update(content="New content [1][2].", version=2)
    return after


def test_edit_check_flags_changes_outside_the_target() -> None:
    after = edited(REPORT)
    assert edit_check(REPORT, after, "b") == {
        "section_id": "b",
        "target_changed": True,
        "target_version": [1, 2],
        "others_unchanged": True,
        "labels_stable": True,
    }

    leaked = edited(after, target="c")
    assert edit_check(REPORT, leaked, "b")["others_unchanged"] is False

    removed = copy.deepcopy(after)
    removed["sections"] = [s for s in removed["sections"] if s["id"] != "c"]
    assert edit_check(REPORT, removed, "b")["others_unchanged"] is False

    relabelled = copy.deepcopy(after)
    relabelled["labels"]["https://x.example/1"] = "S3"
    assert edit_check(REPORT, relabelled, "b")["labels_stable"] is False

    assert edit_check(REPORT, copy.deepcopy(REPORT), "b")["target_changed"] is False


class Script:
    """A fake graph: records each resume value and answers with the next scripted pause."""

    def __init__(self, pauses: list[dict | None], reports: list[dict]) -> None:
        self.pauses = list(pauses)
        self.reports = list(reports)
        self.resumes: list[Any] = []

    async def advance(self, resume: Any) -> dict | None:
        self.resumes.append(resume)
        return self.pauses.pop(0)

    async def read(self) -> dict:
        return self.reports.pop(0)


OUTLINE = {"sections": [{"id": "b", "title": "B", "subtopics": [], "queries": []}]}
FEEDBACK = {"type": "feedback", "report_id": "r1"}


def drive(script: Script, routed: bool = False) -> dict:
    ticks = iter([10.0, 12.5])
    return asyncio.run(
        drive_report(script.advance, script.read, routed=routed, clock=lambda: next(ticks))
    )


def test_drive_approves_the_outline_edits_one_section_and_finishes() -> None:
    script = Script(
        [{"type": "outline", "outline": OUTLINE}, FEEDBACK, FEEDBACK, None],
        [REPORT, edited(REPORT)],
    )
    edit = drive(script)

    assert script.resumes == [
        None,
        OUTLINE,  # approved exactly as planned
        feedback_resume("b", EDIT_INSTRUCTIONS, routed=False),
        {"action": "done"},
    ]
    assert edit["section_id"] == "b" and edit["seconds"] == 2.5
    assert edit["others_unchanged"] and edit["labels_stable"] and edit["target_changed"]


def test_drive_skips_the_edit_when_nothing_was_drafted() -> None:
    empty = {"sections": [section("a", 0, status="insufficient_sources")], "labels": {}}
    script = Script([{"type": "outline", "outline": OUTLINE}, FEEDBACK, None], [empty])
    assert drive(script) == {"skipped": "no drafted section to edit"}
    assert script.resumes[-1] == {"action": "done"}


@pytest.mark.parametrize(
    ("pauses", "message"),
    [
        ([FEEDBACK], "expected the outline pause, got 'feedback'"),
        ([{"type": "outline", "outline": OUTLINE}, None], "feedback pause, got the end"),
        (
            [{"type": "outline", "outline": OUTLINE}, FEEDBACK, FEEDBACK | {"clarification": "?"}],
            "clarification question",
        ),
        (
            [{"type": "outline", "outline": OUTLINE}, FEEDBACK, FEEDBACK, FEEDBACK],
            "expected the run to end after done",
        ),
    ],
)
def test_drive_fails_on_an_unexpected_pause(pauses: list, message: str) -> None:
    with pytest.raises(RuntimeError, match=message):
        drive(Script(pauses, [REPORT, edited(REPORT)]))


def test_snapshot_cites_evidence_by_stored_label() -> None:
    sources = {
        "k1": {"source_key": "k1", "url": "https://x.example/1", "domain": "x.example"},
        "k2": {"source_key": "k2", "url": "https://y.example/2", "domain": "y.example"},
        "k3": {"source_key": "k3", "url": "https://z.example/3", "domain": "z.example"},
    }
    drafts = {
        "b": {
            "evidence": [
                {"id": "e1", "source_key": "k1", "text": "passage one"},
                {"id": "e2", "source_key": "k2", "text": "passage two"},
                {"id": "e3", "source_key": "k3", "text": "unlabelled passage"},
            ],
            "sentences": [
                {"text": "Both say so.", "evidence_ids": ["e1", "e2", "missing"]},
                {"text": "Only an unlabelled source.", "evidence_ids": ["e3"]},
            ],
        }
    }
    snap = snapshot_from_state(TOPIC, REPORT, drafts, sources)

    assert snap.topic_id == TOPIC.id
    assert [s.title for s in snap.sections] == ["Title a", "Title b", "Title c"]  # by position
    assert snap.sections[1].text == "Content b [1]."
    (claim,) = snap.sections[1].claims  # the uncited sentence is dropped
    assert claim.sentence == "Both say so."
    assert [(c.source_label, c.evidence) for c in claim.citations] == [
        ("S1", "passage one"),
        ("S2", "passage two"),
    ]
    assert snap.sections[0].claims == [] and snap.sections[2].claims == []  # no draft state
    assert [s.label for s in snap.sources] == ["S1", "S2"]  # the uncited source is left out


def chunk(section_id: str, score: float, title: str | None = None) -> dict[str, Any]:
    return {
        "content": f"Passage from {section_id}.",
        "section_id": section_id,
        "section_title": f"Section {section_id}" if title is None else title,
        "score": score,
    }


def citation(section_id: str, label: str) -> dict[str, Any]:
    return {
        "section_id": section_id,
        "section_title": f"Section {section_id}",
        "source_label": label,
        "source_url": f"https://example.test/{label}",
    }


def test_turn_snapshot_groups_citations_by_section() -> None:
    answer = {
        "content": "Cells use a solid electrolyte [S2][S1]. They charge faster [S2].",
        "not_found": False,
        "citations": [citation("a", "S2"), citation("b", "S3"), citation("a", "S1")],
    }
    turn = turn_snapshot("Q?", answer, [chunk("a", 0.8), chunk("b", 0.7), chunk("c", 0.6)])

    assert turn.refused is False
    assert turn.answer == answer["content"]
    assert [(c.section_id, c.source_labels) for c in turn.citations] == [
        ("a", ["S2", "S1"]),
        ("b", ["S3"]),
    ]
    assert [(c.section_id, c.score) for c in turn.contexts] == [("a", 0.8), ("b", 0.7), ("c", 0.6)]
    assert turn.contexts[0].text == "Passage from a."


def test_refused_turn_keeps_contexts_and_titles_fall_back_to_the_section_id() -> None:
    answer = {"content": "This isn't covered in the report.", "not_found": True, "citations": []}
    turn = turn_snapshot("Q?", answer, [chunk("a", 0.4, title="")])

    assert turn.refused is True
    assert turn.citations == []
    assert [(c.section_id, c.section_title) for c in turn.contexts] == [("a", "a")]
