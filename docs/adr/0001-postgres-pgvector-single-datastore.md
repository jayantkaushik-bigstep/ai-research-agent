# ADR 0001: Postgres + pgvector as the single datastore

- Status: Accepted (2026-11-30, finalized 2026-12-03). Implemented: `vector`/`citext` extensions
  created by the first Alembic migration, `AsyncPostgresSaver` for checkpoints, `kb_chunks` with
  an HNSW index for embeddings.
- Supersedes: the earlier suggestion of SQLite (app data + checkpoints) and Chroma (vectors) for a local build

## Context
ResearchPilot will be deployed for real users. It needs app data (reports, sections, sources, claims), LangGraph checkpoints for HITL pause/resume, and a vector store for the RAG chatbot. SQLite handles one writer at a time, and Chroma would add a second stateful service to back up and secure.

## Decision
Use Postgres 16 with the pgvector extension for all three:
- **App tables:** SQLAlchemy 2 + Alembic.
- **Checkpoints:** `langgraph-checkpoint-postgres` (`AsyncPostgresSaver`).
- **Embeddings:** the `kb_chunks` table with an HNSW index.

Use the psycopg 3 driver everywhere.

## Consequences
- One volume to back up, one restore drill, transactional writes across report data and chunks.
- Retrieval stays isolated per user, because vector queries join or filter on `report_id`, which is ownership-checked.
- The vector dimension (384, bge-small) is fixed in the schema. Changing the embedding model is a one-way change that needs a re-embed job.
- Developers need Docker locally, because SQLite is no longer an option.
