"""Ingest a report into its knowledge base (RP-39): chunk, embed, replace `kb_chunks` rows.

`ingest_report` is called by the RP-20 `ingest_report` worker job (enqueued by the RP-21
`POST /api/reports/{id}/kb` endpoint) and, after a section edit, by RP-14's assemble node with
just the changed section ids. It runs inside the caller's transaction and does not commit, so
the caller can make the chunk swap atomic with its own writes.

Contract 3: the caller has already ownership-checked `report_id`. Every query here is scoped to
that report, so a section id from another report is ignored, never read or deleted.
"""

import logging
import uuid
from collections.abc import Collection

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import KbChunk, Report, Section, Source
from app.kb.chunking import Chunk, chunk_section
from app.providers.embeddings import Embedder, get_embedder

logger = logging.getLogger(__name__)


async def ingest_report(
    session: AsyncSession,
    report_id: uuid.UUID,
    section_ids: Collection[uuid.UUID] | None = None,
    *,
    embedder: Embedder | None = None,
) -> int:
    """(Re-)ingest a report's sections and return the number of chunks written.

    - `section_ids=None`: the whole report. All its chunks are replaced and `kb_ingested` is set.
    - `section_ids` given: only those sections' chunks are replaced; every other chunk row is
      left untouched.
    """
    sections_query = select(Section.id, Section.title, Section.content).where(
        Section.report_id == report_id
    )
    stale = delete(KbChunk).where(KbChunk.report_id == report_id)
    if section_ids is not None:
        sections_query = sections_query.where(Section.id.in_(section_ids))
        stale = stale.where(KbChunk.section_id.in_(section_ids))
    sections = (await session.execute(sections_query.order_by(Section.position))).all()

    labelled = await session.execute(
        select(Source.label, Source.url).where(
            Source.report_id == report_id, Source.label.is_not(None)
        )
    )
    urls_by_label: dict[str, str] = {label: url for label, url in labelled}

    chunks: list[Chunk] = []
    for section_id, title, content in sections:
        chunks += chunk_section(section_id, title, content, urls_by_label)
    unknown = {label for c in chunks for label in c.metadata["source_labels"]} - set(urls_by_label)
    if unknown:  # should not happen: assemble only renders markers for labelled sources
        logger.warning(
            "kb ingest: report %s cites labels with no source: %s", report_id, sorted(unknown)
        )

    vectors = await (embedder or get_embedder()).aembed_documents([c.content for c in chunks])

    await session.execute(stale)
    if chunks:
        await session.execute(
            insert(KbChunk),
            [
                {
                    "report_id": report_id,
                    "section_id": c.section_id,
                    "content": c.content,
                    "embedding": vector,
                    "meta": c.metadata,
                }
                for c, vector in zip(chunks, vectors, strict=True)
            ],
        )
    if section_ids is None:
        await session.execute(update(Report).where(Report.id == report_id).values(kb_ingested=True))
    return len(chunks)
