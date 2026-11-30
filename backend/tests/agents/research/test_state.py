"""ResearchState reducers (RP-9).

Cases: two parallel `Send` section workers both land (sections and sources); a re-run section
replaces only its own key and leaves the others byte-identical; a `None` update removes a section.
"""

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from app.agents.research.state import (
    DraftSentence,
    Evidence,
    ResearchState,
    SectionDraft,
    SourceRecord,
    merge_by_key,
)
from app.db.models import SectionStatus


def _draft(section_id: str, text: str) -> SectionDraft:
    return SectionDraft(
        section_id=section_id,
        title=f"Title {section_id}",
        sentences=[DraftSentence(text=text, evidence_ids=["e1"])],
        evidence=[Evidence(id="e1", source_key=f"sk_{section_id}", text="passage")],
        status=SectionStatus.ready,
    )


def _source(key: str) -> SourceRecord:
    return SourceRecord(source_key=key, url=f"https://example.com/{key}", domain="example.com")


def _worker(payload: dict) -> dict:
    sid = payload["section_id"]
    return {"sections": {sid: _draft(sid, "drafted")}, "sources": {f"sk_{sid}": _source(sid)}}


def _graph():
    builder = StateGraph(ResearchState)
    builder.add_node("section_worker", _worker)
    builder.add_conditional_edges(
        START,
        lambda state: [Send("section_worker", {"section_id": s}) for s in state["sections"]],
    )
    builder.add_edge("section_worker", END)
    return builder.compile()


def test_parallel_send_branches_merge_without_loss() -> None:
    existing = {"a": _draft("a", "old"), "b": _draft("b", "old")}

    result = _graph().invoke({"topic": "t", "sections": existing, "sources": {}})

    assert set(result["sections"]) == {"a", "b"}
    assert all(d.sentences[0].text == "drafted" for d in result["sections"].values())
    assert set(result["sources"]) == {"sk_a", "sk_b"}


def test_rerun_section_replaces_only_its_own_key() -> None:
    before = {sid: _draft(sid, "v1") for sid in ("a", "b", "c")}

    after = merge_by_key(before, {"b": _draft("b", "v2")})

    assert after["b"].sentences[0].text == "v2"
    for sid in ("a", "c"):
        assert after[sid].model_dump_json() == before[sid].model_dump_json()
    assert before["b"].sentences[0].text == "v1"  # input not mutated


def test_none_update_removes_only_that_section() -> None:
    before = {sid: _draft(sid, "v1") for sid in ("a", "b")}

    assert merge_by_key(before, {"a": None}) == {"b": before["b"]}
