# ResearchPilot

A multi-agent research platform. You give it a topic, and it plans an outline, searches the web, reads sources and writes a report in which every claim is cited. You approve the outline, request edits to single sections, run sentiment analysis and recommendations on the finished report, and chat with the report through a RAG chatbot that answers only from the report's content.

> **Status:** all four modules below are implemented and run locally. The app runs as **one built-in local user** — no login, no accounts, no session cookie (RP-17/RP-24 were descoped) — with quotas and background jobs still scoped by `user_id`, so accounts can be reintroduced later without re-auditing data access. Server deployment (a public VM behind Caddy) was also descoped early ([ADR 0004](docs/adr/0004-single-vm-docker-compose.md)): this is a local-only app, listening on `127.0.0.1`.

## Modules

| # | Module | What it does |
|---|---|---|
| 1 | **Research agent** | Plan → search → read → write → verify → assemble. Pauses for outline approval and for feedback, and re-runs only the sections you ask to change. Every sentence must cite a fetched source ("no citation, no claim"). |
| 2 | **Analysis agent** | Sentiment per report, section and source, plus recommendations (takeaways, opportunities, risks, next steps) that link back to sections and sources. Runs as its own graph, on demand, after a report is written. |
| 3 | **Knowledge base + chatbot** | Ingests a report into pgvector. Answers questions with citations, remembers follow-ups, and replies "This isn't covered in the report" instead of guessing. |
| 4 | **Evaluation** | Test topics across report, chatbot and system metrics; a v1 vs v2 comparison (verify step off vs on); LangSmith traces. See `eval/` and [docs/eval_report.md](docs/eval_report.md). |

See [docs/architecture.md](docs/architecture.md) for the exported LangGraph diagrams, state design and the reasoning behind each design choice.

## Architecture

```
Browser (React SPA) ── no login (one built-in local user)
Vite dev server ── proxies /api/* to the API (SSE-friendly); no Caddy, no TLS (deploy descoped)
FastAPI "api" ── Postgres + pgvector · enqueues jobs on Redis · SSE progress (replay + live)
              └─ chat graph runs inline, streams tokens
arq "worker" ── research / analysis graphs, ingest
              ├─ LLM, search, safe fetch, embeddings — all behind app/providers/
              └─ progress → run_events + Redis pub/sub
```

At each human-in-the-loop pause, LangGraph saves a checkpoint to Postgres and the job ends, so no worker waits on a user ([ADR 0003](docs/adr/0003-arq-worker-interrupt-and-exit-hitl.md)). The user's next action enqueues a resume job.

## Tech stack

| Area | Choice |
|---|---|
| Backend | Python 3.12, uv, FastAPI, LangGraph, SQLAlchemy 2 (async, psycopg 3), Alembic |
| Jobs | arq on Redis 7 |
| Data | Postgres 16 + pgvector (one datastore for app data, checkpoints and vectors — [ADR 0001](docs/adr/0001-postgres-pgvector-single-datastore.md)) |
| Frontend | React 19, TypeScript, Vite, MUI v5, Redux Toolkit + RTK Query |
| Providers | Groq → Gemini (LLM), ddgs → Tavily → Wikipedia (search), trafilatura (extraction), fastembed bge-small 384-d (embeddings) |
| Observability | LangSmith, JSON logs (ids only — no PII, Contract 6) |
| Deploy | **Descoped.** Local only: Docker Compose for Postgres + Redis (and optionally the API/worker/web), no VM, no TLS, no public URL — [ADR 0004](docs/adr/0004-single-vm-docker-compose.md). |

Vendor SDKs are imported only from `backend/app/providers/`, so LLM and search providers can be swapped through config.

## Repository layout

```
backend/    FastAPI app, agents (research, analysis, chat), kb, worker, migrations, tests
web/        React SPA
eval/       datasets, evaluators, run_eval.py, compare.py
deploy/     docker-compose.yml for local Postgres + Redis (and the containerized dev stack)
docs/       plans/, adr/, architecture.md, eval_report.md, screenshots/
```

## Getting started

Local development and use only — there is no hosted deployment.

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
make install               # backend (uv) + web (npm ci) deps, pre-commit hooks
make embedding-model      # one-time download of the fastembed bge-small model (~67 MB)
make migrate
make dev-api              # in one terminal
make dev-worker           # in another
make dev-web              # in a third: http://localhost:5173
```

Set `LLM_PROVIDER=fake` and `SEARCH_PROVIDER=fake` to run without any provider API keys.

> **Native Windows:** `make dev-api` / `make dev-worker` / `make migrate` need `DATABASE_URL` to use `127.0.0.1`, not `localhost` (already the default in `.env.example` — see the comment there and `.claude/rules/critical-patterns.md`). `make stack` runs the API and worker inside Linux containers either way.

**Running the checks:**

```bash
make check                # backend: ruff lint + format check, import boundaries, pytest
                           # (needs `make test-deps` first to start throwaway test Postgres + Redis)
```

See `make help` for the full target list.

## Environment variables

Copy `.env.example` to `.env` and fill it in; with `LLM_PROVIDER=fake` and `SEARCH_PROVIDER=fake` nothing else is required. Never commit `.env` (it's gitignored, and gitleaks blocks secrets in commits).

### Core

| Variable | Default | Purpose |
|---|---|---|
| `ENV` | `dev` | `dev`, `test` or `prod`. `prod` requires every secret below to be set to a real value. |
| `DATABASE_URL` | `postgresql+psycopg://researchpilot:researchpilot@127.0.0.1:5432/researchpilot` | Postgres connection (psycopg 3, async). `make stack` overrides this to reach the `postgres` service by name. |
| `REDIS_URL` | `redis://127.0.0.1:6379/0` | arq job queue and progress pub/sub. `make stack` overrides this to reach the `redis` service by name. |
| `JWT_SECRET` | random per process in dev/test | Not used for auth (there's no login) — it's the HMAC key that pseudonymizes user ids before they reach LangSmith traces (Contract 6). Required in `ENV=prod`. |

### LLM (`groq` \| `gemini` \| `ollama` \| `fake`)

| Variable | Default | Purpose |
|---|---|---|
| `LLM_PROVIDER` | `fake` | Primary LLM provider. `fake` needs no key and runs deterministically. |
| `LLM_FALLBACK_PROVIDER` | empty | Used when the primary provider's calls keep failing. |
| `MODEL_FAST` / `MODEL_STRONG` | empty | Model names for the primary provider — fast for cheap steps, strong for writing/verifying/recommendations. |
| `FALLBACK_MODEL_FAST` / `FALLBACK_MODEL_STRONG` | empty | Model names for `LLM_FALLBACK_PROVIDER` (names differ per provider). |
| `GROQ_API_KEY` / `GOOGLE_API_KEY` | empty | Provider API keys. |
| `OLLAMA_BASE_URL` | empty (client default) | Only read when `LLM_PROVIDER=ollama`. |
| `LLM_TIMEOUT_S` | `60` | Per-call timeout. |
| `GROQ_RPM` / `GROQ_TPM` / `GEMINI_RPM` / `GEMINI_TPM` | empty (no limit) | Shared rate limits (requests/tokens per minute), enforced with a Redis token bucket. Copy current numbers from each provider's limits page. |
| `LLM_TOKEN_RESERVE` | `1000` | Tokens a call reserves up front when a TPM limit is set, settled against real usage afterwards. |

### Search (`ddgs` \| `tavily` \| `wikipedia` \| `fake`)

| Variable | Default | Purpose |
|---|---|---|
| `SEARCH_PROVIDER` | `fake` | Primary search provider (falls back ddgs → Tavily → Wikipedia at the provider layer). |
| `TAVILY_API_KEY` | empty | Needed only if Tavily is reachable in the fallback chain. |
| `SEARCH_TIMEOUT_S` | `15` | Per-search timeout. |
| `WIKIPEDIA_USER_AGENT` | `research-agent/0.1 (python-httpx)` | Sent to Wikipedia's API. Use a team address or project URL if you add contact details — never a personal email (Contract 6). |

### Embeddings (`fastembed` \| `fake`)

| Variable | Default | Purpose |
|---|---|---|
| `EMBEDDING_PROVIDER` | `fastembed` | The model itself (bge-small, 384-d) is fixed in code, since it sets the `vector(384)` column. |
| `EMBEDDING_CACHE_DIR` | empty (`data/fastembed/` in the repo) | Where the downloaded model is cached. |

### LangSmith

| Variable | Default | Purpose |
|---|---|---|
| `LANGSMITH_API_KEY` | empty | Tracing is off entirely when this is empty. |
| `LANGSMITH_PROJECT` | `researchpilot-dev` | LangSmith project name. |

### Pipeline switches

| Variable | Default | Purpose |
|---|---|---|
| `PIPELINE_VERSION` | `v2` | `v1` = no verify step, `v2` = verify step on — used for the evaluation comparison. |
| `VERIFY_ENABLED` | `true` | Toggles the verify node independent of `PIPELINE_VERSION`. |

### Quotas and chat

| Variable | Default | Purpose |
|---|---|---|
| `REPORTS_PER_DAY` | `3` | Per-user daily cap on new reports. |
| `CHAT_MSGS_PER_DAY` | `50` | Per-user daily cap on chat messages. |
| `ANALYSES_PER_DAY` | `10` | Per-user daily cap on analysis runs. |
| `FEEDBACK_PER_REPORT` | `10` | Cap on feedback rounds per report. |
| `LLM_CALLS_PER_DAY` | empty (no limit) | Global daily LLM-call budget across all users; new jobs are refused once it's spent. |
| `CHAT_MIN_SCORE` | empty | Minimum retrieval score before the chatbot answers instead of refusing; tuned on the eval set. |

### Evaluation (read only by `eval/`, never by the app)

| Variable | Default | Purpose |
|---|---|---|
| `EVAL_JUDGE_PROVIDER` / `EVAL_JUDGE_MODEL` / `EVAL_JUDGE_API_KEY` | empty | The eval judge. Its model must differ from `MODEL_STRONG` / `FALLBACK_MODEL_STRONG` so the judge never grades its own work. |

### Web dev server (read by `web/vite.config.ts` from the shell, not from `.env`)

| Variable | Default | Purpose |
|---|---|---|
| `API_PROXY_TARGET` | `http://localhost:8000` | Where Vite proxies `/api`. `make stack` sets `http://api:8000`. |
| `WATCH_POLLING` | unset | Set to `true` so file-watching works across every bind mount (compose sets it). |

## Deploy

Server deployment (one VM, Docker Compose, Caddy, GHCR, GitHub Actions) was in scope at first and then explicitly descoped — see [ADR 0004](docs/adr/0004-single-vm-docker-compose.md) and `.claude/rules/security.md`. There is no production build, no TLS, and the app only ever listens on `127.0.0.1`. The closest equivalent to "deploying" today is running the full containerized stack locally with `make stack` (see Getting started above). If deployment is reopened, ADR 0004 documents the design that was withdrawn, and the canceled tasks are T30/T31/T33/T34/T35 (tracker RP-30/31/33/34/35).

## Documentation

- [Build plan](docs/plans/2026-11-30-researchpilot-plan.md): scope, tasks, data model, test plan, security and risks
- [Architecture](docs/architecture.md): exported graph diagrams, state design, design reasoning
- [Evaluation report](docs/eval_report.md)
- Architecture decision records:
  - [0001: Postgres + pgvector as the single datastore](docs/adr/0001-postgres-pgvector-single-datastore.md) — Accepted
  - [0002: Analysis agent is a separate graph](docs/adr/0002-separate-analysis-graph.md) — Accepted
  - [0003: arq worker with interrupt-and-exit HITL](docs/adr/0003-arq-worker-interrupt-and-exit-hitl.md) — Accepted
  - [0004: One VM with Docker Compose and Caddy](docs/adr/0004-single-vm-docker-compose.md) — Withdrawn (deployment descoped)
- [LangSmith trace screenshots](docs/screenshots/)
