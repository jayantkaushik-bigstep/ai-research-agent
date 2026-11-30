"""Section-aware chunking for the report knowledge base (RP-39).

Each section is chunked on its own, so a chunk never spans two sections. Chunks are about
`CHUNK_SIZE` characters with `CHUNK_OVERLAP` characters shared between neighbours, and break at
whitespace where possible. A break never falls inside an inline citation marker such as `[12]`,
and never just before one, so a marker stays with the sentence it cites.

Assumption about how RP-14 (assemble) stores a report, adjust `MARKER` / `label_for` if it
changes: `sections.content` is the section's rendered markdown with inline `[n]` markers, and
marker `[n]` cites the report's source labelled `Sn` (`sources.label`, stable per report). The
chunk metadata is derived from the markers actually present in each chunk's text.
"""

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

CHUNK_SIZE = 1000
CHUNK_OVERLAP = 150

MARKER = re.compile(r"\[([1-9][0-9]*)\]")


def label_for(number: str) -> str:
    """Marker `[n]` → source label `Sn`."""
    return f"S{number}"


def source_labels(text: str) -> list[str]:
    """The labels cited by the markers in `text`, in order of first appearance, no duplicates."""
    return list(dict.fromkeys(label_for(m.group(1)) for m in MARKER.finditer(text)))


@dataclass(frozen=True)
class Chunk:
    section_id: uuid.UUID
    content: str
    metadata: dict[str, Any] = field(default_factory=dict)


def chunk_section(
    section_id: uuid.UUID,
    section_title: str,
    content: str,
    urls_by_label: dict[str, str],
    *,
    size: int = CHUNK_SIZE,
    overlap: int = CHUNK_OVERLAP,
) -> list[Chunk]:
    """Chunk one section. Metadata `source_labels` are exactly the markers in that chunk's text;
    `urls` are those labels' URLs, in the same order (a label with no known URL is skipped)."""
    chunks = []
    for text in chunk_text(content, size=size, overlap=overlap):
        labels = source_labels(text)
        metadata = {
            "section_id": str(section_id),
            "section_title": section_title,
            "source_labels": labels,
            "urls": [urls_by_label[label] for label in labels if label in urls_by_label],
        }
        chunks.append(Chunk(section_id=section_id, content=text, metadata=metadata))
    return chunks


def chunk_text(text: str, *, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split `text` into chunks of at most `size` characters, neighbours sharing about `overlap`
    characters, without splitting a `[n]` marker."""
    if not 0 <= overlap < size // 2:
        raise ValueError("overlap must be non-negative and less than half the chunk size")
    text = text.strip()
    if not text:
        return []
    markers = [m.span() for m in MARKER.finditer(text)]
    chunks = []
    start = 0
    while len(text) - start > size:
        end = _break_before(text, markers, start + size, lowest=start + size // 2)
        chunks.append(text[start:end].strip())
        next_start = _break_after(text, markers, end - overlap, highest=end)
        start = next_start if next_start > start else end  # always make progress
    chunks.append(text[start:].strip())
    return chunks


def _splits_marker(markers: list[tuple[int, int]], i: int) -> bool:
    return any(s < i < e for s, e in markers)


def _good_break(text: str, i: int) -> bool:
    """After whitespace and not right before a marker (whitespace never occurs inside one)."""
    return text[i - 1].isspace() and not MARKER.match(text, i)


def _break_before(text: str, markers: list[tuple[int, int]], limit: int, *, lowest: int) -> int:
    """The last good break in (lowest, limit]; else `limit` moved back out of any marker."""
    for i in range(limit, lowest, -1):
        if _good_break(text, i):
            return i
    while _splits_marker(markers, limit):
        limit -= 1
    return limit


def _break_after(text: str, markers: list[tuple[int, int]], target: int, *, highest: int) -> int:
    """The first good break in [target, highest); else `target` moved back out of any marker."""
    for i in range(target, highest):
        if _good_break(text, i):
            return i
    while _splits_marker(markers, target):
        target -= 1
    return target
