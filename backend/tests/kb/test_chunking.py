"""Section-aware chunking (RP-39). Pure functions, no database.

Behaviours covered: empty and short sections; chunks stay within the size, overlap their
neighbour and cover the whole text; a `[n]` marker is never split (prose and no-whitespace
fallback) and never cut off from its sentence; no chunk spans two sections; metadata
`source_labels` equal the markers in the chunk text, with `urls` in the same order; a bad overlap
is refused.
"""

import re
import uuid

import pytest

from app.kb.chunking import MARKER, chunk_section, chunk_text, source_labels

SIZE, OVERLAP = 200, 30


def prose(topic: str, sentences: int = 40) -> str:
    return " ".join(
        f"Sentence {k} on {topic} states a fact [{k % 7 + 1}]." for k in range(sentences)
    )


# No whitespace forces the fallback break, which often lands inside a marker. Unique tokens keep
# `str.index` from matching an earlier, identical stretch.
NO_WHITESPACE = "".join(f"tok{k:04d}[{k % 9 + 10}]" for k in range(120))


@pytest.mark.parametrize(
    ("text", "expected"), [("", []), ("   \n", []), (" Short [1]. ", ["Short [1]."])]
)
def test_empty_and_short_text(text: str, expected: list[str]) -> None:
    assert chunk_text(text, size=SIZE, overlap=OVERLAP) == expected


@pytest.mark.parametrize("text", [prose("batteries"), NO_WHITESPACE])
def test_chunks_are_bounded_overlapping_and_never_split_a_marker(text: str) -> None:
    chunks = chunk_text(text, size=SIZE, overlap=OVERLAP)
    assert len(chunks) > 3

    position = previous_end = 0
    for i, chunk in enumerate(chunks):
        assert 0 < len(chunk) <= SIZE
        # every bracket belongs to a whole marker: none is cut at either end
        assert not re.search(r"[\[\]]", MARKER.sub("", chunk)), chunk
        start = text.index(chunk, position)
        if i:
            shared = previous_end - start
            assert 0 < shared <= OVERLAP + len("[12]"), (i, shared)
        position, previous_end = start, start + len(chunk)
    assert previous_end == len(text)  # nothing at the end is dropped


def test_a_marker_stays_with_its_sentence() -> None:
    chunks = chunk_text(prose("charging"), size=SIZE, overlap=OVERLAP)
    assert not any(MARKER.match(chunk) for chunk in chunks)


def test_no_chunk_spans_two_sections_and_labels_equal_markers() -> None:
    urls = {f"S{n}": f"https://example.test/{n}" for n in range(1, 7)}  # S7 has no source
    sections = {uuid.uuid4(): prose("alpha"), uuid.uuid4(): prose("omega", sentences=3)}

    for section_id, content in sections.items():
        chunks = chunk_section(section_id, "Title", content, urls, size=SIZE, overlap=OVERLAP)
        assert chunks
        for chunk in chunks:
            assert chunk.section_id == section_id
            assert chunk.content in content  # wholly inside its own section
            markers = list(dict.fromkeys(f"S{n}" for n in MARKER.findall(chunk.content)))
            assert chunk.metadata == {
                "section_id": str(section_id),
                "section_title": "Title",
                "source_labels": markers,
                "urls": [urls[label] for label in markers if label in urls],
            }


def test_source_labels_are_ordered_and_deduplicated() -> None:
    assert source_labels("A [3]. B [1][3]. C [10]. Not a marker: [0], [x], [ 2].") == [
        "S3",
        "S1",
        "S10",
    ]


@pytest.mark.parametrize("overlap", [-1, SIZE // 2])
def test_bad_overlap_is_refused(overlap: int) -> None:
    with pytest.raises(ValueError, match="overlap"):
        chunk_text("text", size=SIZE, overlap=overlap)
