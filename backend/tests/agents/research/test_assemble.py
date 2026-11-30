"""assemble node (RP-14): labels, rendering, references and change detection. No database here;
persistence and the one-transaction guarantee are in tests/db/test_assemble.py.

Cases: labels stay stable across a revision (stored labels kept, new URLs get the next number,
gaps never reused); the same URL across sections gets one label; an uncited source is left out
of the references; a citation of an unknown source is dropped, and a sentence left with none is
dropped; brackets in sentence text can't pose as citations; an insufficient-sources section shows
its note; missing verdicts count as unverified; an untouched section is not re-versioned, a moved
one only changes position, a missing one is removed.
"""

import uuid

from app.agents.research.nodes.assemble import (
    assign_labels,
    build_assembly,
    changes,
    references,
    render_references,
)
from app.agents.research.state import (
    ClaimVerdict,
    DraftSentence,
    Evidence,
    Outline,
    OutlineSection,
    SectionDraft,
    SourceRecord,
)
from app.db.models import ClaimVerdict as Verdict
from app.db.models import SectionStatus
from app.db.repositories.reports import CurrentSection

A, B, C = (uuid.uuid4().hex for _ in range(3))


def source(key: str, title: str | None = None) -> SourceRecord:
    return SourceRecord(
        source_key=key,
        url=f"https://{key}.example.test/page",
        domain=f"{key}.example.test",
        title=title or f"Title {key}",
    )


def url(key: str) -> str:
    return f"https://{key}.example.test/page"


def draft(section_id: str, *sentences: tuple[str, list[str]], **extra) -> SectionDraft:
    """Sentences as (text, [source keys]); each source key gets its own evidence passage."""
    keys = {k for _, ks in sentences for k in ks}
    return SectionDraft(
        section_id=section_id,
        title=f"Section {section_id[:4]}",
        sentences=[
            DraftSentence(text=t, evidence_ids=[f"e-{k}" for k in ks]) for t, ks in sentences
        ],
        evidence=[Evidence(id=f"e-{k}", source_key=k, text=f"passage from {k}") for k in keys],
        status=SectionStatus.ready,
        **extra,
    )


def state(*drafts: SectionDraft, sources: list[SourceRecord], order: list[str] | None = None):
    ids = order or [d.section_id for d in drafts]
    return {
        "user_id": str(uuid.uuid4()),
        "report_id": str(uuid.uuid4()),
        "outline": Outline(
            sections=[
                OutlineSection(
                    id=i, title=f"Section {i[:4]}", subtopics=["a", "b"], queries=["q", "r"]
                )
                for i in ids
            ]
        ),
        "sections": {d.section_id: d for d in drafts},
        "sources": {s.source_key: s for s in sources},
    }


# ---------------------------------------------------------------- labels


def test_new_urls_get_the_next_numbers_in_citation_order_and_stored_labels_stay() -> None:
    existing = {"u1": "S1", "u3": "S3", "never-cited": None}
    labels = assign_labels(existing, ["u9", "u1", "u8", "u9"])
    assert labels == {"u1": "S1", "u3": "S3", "u9": "S4", "u8": "S5"}


def test_same_url_across_sections_gets_one_label() -> None:
    s = state(
        draft(A, ("Alpha claim.", ["x"])),
        draft(B, ("Beta claim.", ["y", "x"])),
        sources=[source("x"), source("y")],
    )
    assembly = build_assembly(s, {})
    assert assembly.labels == {url("x"): "S1", url("y"): "S2"}
    first, second = assembly.sections
    assert first.content == "Alpha claim. [1]"
    assert second.content == "Beta claim. [1][2]"  # markers sorted by label number


def test_labels_stay_stable_across_a_revision() -> None:
    sources = [source("x"), source("y"), source("z")]
    v1 = build_assembly(
        state(draft(A, ("Alpha.", ["x"])), draft(B, ("Beta.", ["y"])), sources=sources), {}
    )
    stored = {u: lbl for u, lbl in v1.labels.items()}

    # Section A is rewritten to cite a new source first; B is untouched.
    v2 = build_assembly(
        state(
            draft(A, ("Alpha, revised.", ["z", "x"])), draft(B, ("Beta.", ["y"])), sources=sources
        ),
        stored,
    )
    assert v2.labels == {url("x"): "S1", url("y"): "S2", url("z"): "S3"}
    assert v2.sections[0].content == "Alpha, revised. [1][3]"
    assert v2.sections[1].content == v1.sections[1].content  # byte-identical
    # Only the newly labelled source is written; stored ones are left alone.
    assert [(r.url, r.label) for r in v2.sources] == [(url("z"), "S3")]


def test_a_stored_uncited_source_gets_a_label_once_cited() -> None:
    s = state(draft(A, ("Alpha.", ["x"])), sources=[source("x")])
    assembly = build_assembly(s, {url("x"): None})
    assert [(r.url, r.label) for r in assembly.sources] == [(url("x"), "S1")]


# ---------------------------------------------------------------- citations and rendering


def test_unknown_source_citations_are_dropped_and_uncited_sentences_removed() -> None:
    d = draft(A, ("Kept.", ["x", "ghost"]), ("Dropped, cites nothing known.", ["ghost"]))
    assembly = build_assembly(state(d, sources=[source("x")]), {})
    (section,) = assembly.sections
    assert section.content == "Kept. [1]"
    assert [c.sentence for c in section.claims] == ["Kept."]
    assert "ghost" not in str(assembly.labels)


def test_brackets_in_text_cannot_pose_as_citations() -> None:
    d = draft(A, ("See [2] and [link](javascript:x).", ["x"]))
    (section,) = build_assembly(state(d, sources=[source("x")]), {}).sections
    assert section.content == r"See \[2\] and \[link\](javascript:x). [1]"


def test_insufficient_sources_section_shows_its_note() -> None:
    d = SectionDraft(
        section_id=A,
        title="Empty",
        status=SectionStatus.insufficient_sources,
        note="Not enough usable sources were found for this section.",
    )
    (section,) = build_assembly(state(d, sources=[]), {}).sections
    assert section.content == "_Not enough usable sources were found for this section._"
    assert section.status == SectionStatus.insufficient_sources


def test_claims_carry_verdicts_one_row_per_cited_source() -> None:
    d = draft(
        A,
        ("Judged.", ["x", "y"]),
        ("Never judged.", ["x"]),
        verdicts=[ClaimVerdict(index=0, verdict=Verdict.partial, note="only half")],
    )
    (section,) = build_assembly(state(d, sources=[source("x"), source("y")]), {}).sections
    assert [(c.sentence, c.source_url, c.verdict, c.note) for c in section.claims] == [
        ("Judged.", url("x"), Verdict.partial, "only half"),
        ("Judged.", url("y"), Verdict.partial, "only half"),
        ("Never judged.", url("x"), Verdict.unverified, None),
    ]
    assert section.source_urls == [url("x"), url("y")]


def test_sections_follow_outline_order() -> None:
    s = state(draft(A, ("A.", ["x"])), draft(B, ("B.", ["x"])), sources=[source("x")], order=[B, A])
    assembly = build_assembly(s, {})
    assert [(sec.id.hex, sec.position) for sec in assembly.sections] == [(B, 0), (A, 1)]


# ---------------------------------------------------------------- references


def test_references_list_only_cited_sources_by_label() -> None:
    sources = [source("x", "X page"), source("y"), source("unused")]
    s = state(draft(A, ("A.", ["y"])), draft(B, ("B.", ["x"])), sources=sources)
    assembly = build_assembly(s, {})
    refs = references(assembly.sections, assembly.labels, sources)
    assert [(r.label, r.url) for r in refs] == [("S1", url("y")), ("S2", url("x"))]
    assert render_references(refs) == (
        f"[1] Title y. y.example.test. <{url('y')}>\n\n[2] X page. x.example.test. <{url('x')}>"
    )
    # The uncited source is still stored, just without a label.
    assert (url("unused"), None) in [(r.url, r.label) for r in assembly.sources]


# ---------------------------------------------------------------- change detection


def test_only_changed_sections_get_new_versions() -> None:
    s = state(
        draft(A, ("Same.", ["x"])),
        draft(B, ("Edited.", ["x"])),
        draft(C, ("Moved.", ["x"])),
        sources=[source("x")],
        order=[A, C, B],
    )
    rendered = build_assembly(s, {url("x"): "S1"}).sections
    removed_id = uuid.uuid4()
    current = {
        uuid.UUID(hex=A): CurrentSection(uuid.UUID(hex=A), 0, f"Section {A[:4]}", "Same. [1]", 1),
        uuid.UUID(hex=B): CurrentSection(uuid.UUID(hex=B), 1, f"Section {B[:4]}", "Old. [1]", 2),
        uuid.UUID(hex=C): CurrentSection(uuid.UUID(hex=C), 2, f"Section {C[:4]}", "Moved. [1]", 1),
        removed_id: CurrentSection(removed_id, 3, "Gone", "Gone. [1]", 1),
    }
    changed, positions, removed = changes(rendered, current)
    assert [c.id for c in changed] == [uuid.UUID(hex=B)]
    # Unchanged sections only move; a changed one gets its position with its new version.
    assert positions == {uuid.UUID(hex=C): 1}
    assert changed[0].position == 2
    assert removed == [removed_id]
