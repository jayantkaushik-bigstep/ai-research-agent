# ResearchPilot

A multi-agent research platform. You give it a topic, and it plans an outline, searches the web, reads sources and writes a report in which every claim is cited. You approve the outline, request edits to single sections, run sentiment analysis and recommendations on the finished report, and chat with the report through a RAG chatbot that answers only from the report's content.

The app is built to be **deployed and used by real users**, not only demoed locally: it has accounts, per-user quotas, background jobs, backups, CI/CD and rollback.

> **Status:** planning. The build plan and architecture decisions are written up. No application code exists yet; Phase 0 (foundation) is next.

## Modules

| # | Module | What it does |
|---|---|---|
| 1 | **Research agent** | Plan → search → read → write → verify → assemble. Pauses for outline approval and for feedback, and re-runs only the sections you ask to change. Every sentence must cite a fetched source ("no citation, no claim"). |
| 2 | **Analysis agent** | Sentiment per report, section and source, plus recommendations (takeaways, opportunities, risks, next steps) that link back to sections and sources. |
| 3 | **Knowledge base + chatbot** | Ingests a report into pgvector. Answers questions with citations, remembers follow-ups, and replies "This isn't covered in the report" instead of guessing. |
| 4 | **Evaluation** | 15 test topics; report, chatbot and system metrics; a v1 vs v2 comparison (verify step off vs on); LangSmith traces. |

## Architecture

```
Browser (React SPA)
   │  HTTPS, cookie auth
   ▼
Caddy ── serves the web build, proxies /api/* (SSE-friendly)
   ▼
FastAPI "api" ──► Postgres 16 + pgvector  (app data, LangGraph checkpoints, embeddings)
   │  ├── enqueues jobs ──► Redis (arq queue)
   │  ├── SSE progress: replays run_events, then live Redis pub/sub
   │  └── chat graph runs inline, streams tokens
   ▼
arq "worker" ── research / analysis graphs, ingest
   ├── LLM: Groq, falling back to Gemini
   ├── Search: ddgs → Tavily → Wikipedia
   ├── Safe web fetch (SSRF guard, timeouts, size cap, cache)
   ├── Embeddings: fastembed bge-small (384-d, CPU)
   └── Tracing: LangSmith
```

At each human-in-the-loop pause, LangGraph saves a checkpoint to Postgres and the job ends, so no worker waits on a user. The user's next action enqueues a resume job.

## Tech stack

| Area | Choice |
|---|---|
| Backend | Python 3.12, uv, FastAPI, LangGraph, SQLAlchemy 2 (async, psycopg 3), Alembic |
| Jobs | arq on Redis 7 |
| Data | Postgres 16 + pgvector (one datastore for app data, checkpoints and vectors) |
| Frontend | React 19, TypeScript, Vite, MUI v5, Redux Toolkit + RTK Query |
| Providers | Groq / Gemini (LLM), ddgs / Tavily / Wikipedia (search), trafilatura (extraction), fastembed (embeddings) |
| Observability | LangSmith, JSON logs |
| Deploy | One Ubuntu VM, Docker Compose, Caddy (automatic HTTPS), GHCR images, GitHub Actions |

## Planned repository layout

```
backend/    FastAPI app, agents (research, analysis, chat), kb, worker, migrations, tests
web/        React SPA
eval/       datasets, evaluators, run_eval.py, compare.py
deploy/     docker-compose files, Caddyfile, backup / restore / rollback scripts
docs/       plans/, adr/, architecture.md, deploy.md, eval_report.md
```

Vendor SDKs are imported only from `backend/app/providers/`, so LLM and search providers can be swapped through config.

## Getting started

For local development only. The app is still being built (the worker arrives with RP-20).

**Everything in Docker (one command).** Needs only Docker with Compose v2:

```bash
cp .env.example .env      # fill in provider keys, or keep the fake providers
make stack                # Postgres, Redis, API (runs migrations) and web; waits until healthy
```

The web app is on http://localhost:5173 and proxies `/api` to the API on http://localhost:8000. Both reload when you edit `backend/` or `web/`. `make logs` follows the logs (`make logs SERVICE=api` for one service) and `make stack-down` stops everything; data volumes are kept. App settings come from `.env`; only `DATABASE_URL` and `REDIS_URL` are overridden so the containers reach Postgres and Redis by service name. After changing backend dependencies, run `make stack` again to rebuild the image.

**API and web on the host.** Needs Python 3.12 + uv and Node 24 as well:

```bash
cp .env.example .env
make up                   # only Postgres + Redis in Docker
make install              # backend (uv) + web (npm ci) deps, pre-commit hooks
make migrate
make dev-api              # in one terminal
make dev-worker           # in another
make dev-web              # in a third: http://localhost:5173
```

Set `LLM_PROVIDER=fake` and `SEARCH_PROVIDER=fake` to run without API keys.

## Roadmap

| Milestone | Done when |
|---|---|
| **M1** | A public HTTPS URL where a logged-in user generates a cited report, approves the outline and edits one section |
| **M2** | All four user-facing modules live on the deployed URL |
| **M3** | Evaluation report with the v1 vs v2 comparison, docs, and a demo-ready deployment |

The work is broken into tasks T1 to T52 across nine phases, which split into four parallel lanes after Phase 0 (research agent, platform API, web, infra + eval).

## Documentation

- [Build plan](docs/plans/2026-11-30-researchpilot-plan.md): scope, tasks, data model, test plan, security and risks
- Architecture decision records:
  - [0001: Postgres + pgvector as the single datastore](docs/adr/0001-postgres-pgvector-single-datastore.md)
  - [0002: Analysis agent is a separate graph](docs/adr/0002-separate-analysis-graph.md)
  - [0003: arq worker with interrupt-and-exit HITL](docs/adr/0003-arq-worker-interrupt-and-exit-hitl.md)
  - [0004: One VM with Docker Compose and Caddy](docs/adr/0004-single-vm-docker-compose.md)
