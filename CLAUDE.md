# CLAUDE.md

Guidance for Claude Code working in this repository. **This file says WHY. Rules say WHAT.
Guides say HOW.** They never swap roles.

## Project

| Property | Value |
| --- | --- |
| Project | **ResearchPilot** — a deployable multi-agent research platform. A user enters a topic; a LangGraph research agent plans an outline, searches, reads, writes and verifies a report in which every sentence cites a fetched source, pausing for outline approval and section-level feedback. Separate graphs run sentiment analysis + recommendations and a RAG chatbot that answers only from the report. Runs locally as one built-in user, with quotas and background jobs; accounts/login and server deployment are descoped. |
| Stage | **Greenfield.** Plan and ADRs written; Phase 0 (T1–T8) is next. Milestones: M1 cited report on a public URL · M2 all four modules live · M3 evaluation, docs, demo-ready. |
| Stack | **Backend:** Python 3.12 · uv · FastAPI · LangGraph · SQLAlchemy 2 async (psycopg 3) · Alembic · arq on Redis 7 · **Data:** Postgres 16 + pgvector (app data, LangGraph checkpoints, embeddings) · **Providers:** Groq → Gemini (LLM), ddgs → Tavily → Wikipedia (search), trafilatura, fastembed bge-small (384-d) · LangSmith · **Web:** React 19 · TS · Vite · MUI v5 · RTK Query · **Deploy:** one VM, Docker Compose, Caddy, GHCR, GitHub Actions. |
| Source of truth | `docs/plans/2026-11-30-researchpilot-plan.md` (scope, tasks T1–T52, data model, test plan) and `docs/adr/`. Tickets: Vector team `RP`, project ResearchPilot; `RP-n` = plan task `Tn`. |

## Governing plan

The plan is the canonical design. A scope or architecture change edits the plan (and an ADR when a
decision changes) first, with the user's approval. Treat a conflict between code and the plan as a
bug in one of them — raise it rather than silently picking one.

## Architecture

```
Browser (React SPA) ── no login (one built-in local user)
Caddy ── serves the web build, proxies /api/* (SSE-friendly)
FastAPI "api" ── Postgres + pgvector · enqueues jobs on Redis · SSE progress (replay + live)
              └─ chat graph runs inline, streams tokens
arq "worker" ── research / analysis graphs, ingest
              ├─ LLM, search, safe fetch, embeddings — all behind app/providers/
              └─ progress → run_events + Redis pub/sub
```

**The decision that anchors everything:** human-in-the-loop pauses use LangGraph `interrupt()` with
a Postgres checkpointer, and the job **exits** at each pause. No worker waits on a human; a user
action enqueues a resume; a failed run retries from its last checkpoint (ADR 0003).

## System Contracts

### Contract 1: No citation, no claim
**WHY:** Trustworthy citations are the product. Citations attach at read time (`source_key` on
every passage); only `fetched_ok` sources can get a label; the writer may cite only validated
evidence ids and uncited sentences are dropped; the verify node removes unsupported claims; a
failed judge leaves claims `unverified`, never silently supported.

### Contract 2: Edits are section-scoped and labels are stable
**WHY:** Users refine reports section by section. Feedback re-runs only the target sections;
`S1..Sn` are never renumbered; every other section stays byte-identical, with history in
`section_versions`.

### Contract 3: Data stays scoped to its owner
**WHY:** Accounts are descoped for now (RP-17/RP-24 canceled) and the app runs as one built-in
local user, but every query on user data still filters by `user_id`, retrieval filters by an
ownership-checked `report_id`, and an unknown or foreign resource is a 404. That keeps accounts
addable later without re-auditing data access. With no login, the app must only listen on
localhost.

### Contract 4: Web content is untrusted
**WHY:** The server fetches URLs chosen by search results and feeds them to an LLM. Fetches go
through the SSRF-safe `providers/fetch.py`; fetched text is delimited evidence, never instructions;
output renders without raw HTML.

### Contract 5: Providers are swappable and failures degrade
**WHY:** Free tiers rate-limit and fail. Vendor SDKs live only in `app/providers/`, with retries,
fallbacks and rate limits there; model names live in `.env`; a failing source is skipped, never
cited; a failing run ends `failed` with Retry.

### Contract 6: No secrets or PII leave the approved boundary
**WHY:** Keys live in env only; logs and LangSmith carry ids, never emails or tokens.

## Enforcement Rules

Full enforcement lives in `.claude/rules/`:

| Rule file | Applies when you touch |
| --- | --- |
| `.claude/rules/security.md` | fetch, prompts, data access, secrets (always for this repo) |
| `.claude/rules/code-review-checklist.md` | any review |
| `.claude/rules/testing.md` | test files / new logic |
| `.claude/rules/citations.md` | any new idea/fix/suggestion (always) |
| `.claude/rules/critical-patterns.md` | always (past incidents + watch-list) |

## Important Instruction Reminders

- **Work always starts from a Vector ticket** (team `RP`). Before touching any code, assign the
  ticket to yourself (the current user) so no one else picks up the same work, then start. If the
  ticket is already assigned to someone else, stop and ask.
- Do what was asked; nothing more, nothing less (YAGNI). Use LangGraph, pgvector and the provider
  SDKs as designed — don't build orchestration, vector search or retries from scratch.
- Prefer editing existing files to creating new ones.
- Never commit, push, or open a PR until the user explicitly approves (a plain push only, per
  approval). Never force-push; after a rebase, hand the user the exact command to run.
- **Always start work on a fresh branch off `origin/main`**: run `git fetch origin`, then
  `git switch -c <branch> --no-track origin/main`, and only then start working. Never work on, or
  push to, `main` directly; every change reaches `main` through a PR.
- Name the branch `<type>/<short-description>` (kebab-case) by what the change is: `feat/`,
  `bugfix/`, `hotfix/`, `docs/`, `refactor/`. PRs target `main`; the PR title ends with the ticket
  id (`RP-n`).
- Verify LangGraph `interrupt` / `Command` / `Send` / `AsyncPostgresSaver` APIs against current docs
  before coding against them.
- Model names, quotas and feature switches (`PIPELINE_VERSION`, `VERIFY_ENABLED`) live in `.env`,
  never in code.
- Record a new incident or near-miss in `.claude/rules/critical-patterns.md` in the same change.
