"""The research graph's checkpoint serializer (`checkpoint_serde`).

Cases: a state holding every state type round-trips through a checkpoint unchanged (each value
comes back as its own type, not a dict); a type that isn't listed is not imported back; every
pydantic model and enum that state.py defines or uses is listed, so a new one can't be
forgotten. The graph tests in test_graph.py run on this serializer too.
"""

import enum
import inspect

from pydantic import BaseModel

from app.agents.research import state as state_module
from app.agents.research.graph import checkpoint_serde
from app.agents.research.state import (
    CHECKPOINT_TYPES,
    Candidate,
    ClaimVerdict,
    DraftSentence,
    Evidence,
    FeedbackAction,
    FeedbackRequest,
    Outline,
    OutlineSection,
    SectionDraft,
    SourceRecord,
)
from app.db.models import ClaimVerdict as Verdict
from app.db.models import SectionStatus


def roundtrip(value: object) -> object:
    serde = checkpoint_serde()
    return serde.loads_typed(serde.dumps_typed(value))


def full_state() -> dict:
    section = OutlineSection(title="Background", subtopics=["a", "b"], queries=["q"])
    draft = SectionDraft(
        section_id=section.id,
        title="Background",
        sentences=[DraftSentence(text="A claim.", evidence_ids=["e1"])],
        evidence=[Evidence(id="e1", source_key="k1", text="passage")],
        verdicts=[ClaimVerdict(index=0, verdict=Verdict.partial, note="half")],
        source_support={"k1": 0.5},
        status=SectionStatus.weak,
        note="thin",
    )
    return {
        "user_id": "u",
        "report_id": "r",
        "topic": "Battery swapping",
        "outline": Outline(sections=[section]),
        "sections": {section.id: draft},
        "sources": {"k1": SourceRecord(source_key="k1", url="https://a.test/", domain="a.test")},
        "feedback_request": FeedbackRequest(message="Shorter", section_id=section.id),
        "feedback": FeedbackAction(action="add_section", title="New", position=1),
        "clarification": None,
        # section-worker state
        "candidates": [Candidate(url="https://a.test/", domain="a.test", title="A")],
    }


def test_every_state_type_survives_a_checkpoint() -> None:
    state = full_state()
    restored = roundtrip(state)
    assert restored == state
    draft = next(iter(restored["sections"].values()))
    assert isinstance(restored["outline"], Outline)
    assert isinstance(draft, SectionDraft) and isinstance(draft.verdicts[0], ClaimVerdict)
    assert draft.status is SectionStatus.weak and draft.verdicts[0].verdict is Verdict.partial
    assert isinstance(restored["candidates"][0], Candidate)


class NotInState(BaseModel):
    secret: str


def test_unlisted_types_are_not_imported_back() -> None:
    restored = roundtrip({"x": NotInState(secret="s")})
    assert not isinstance(restored["x"], NotInState)


def test_every_model_and_enum_in_state_py_is_listed() -> None:
    used = {
        obj
        for _, obj in inspect.getmembers(state_module, inspect.isclass)
        if (issubclass(obj, BaseModel) and obj is not BaseModel)
        or (issubclass(obj, enum.Enum) and obj.__module__ != "enum")
    }
    assert used <= set(CHECKPOINT_TYPES), f"add to CHECKPOINT_TYPES: {used - set(CHECKPOINT_TYPES)}"
