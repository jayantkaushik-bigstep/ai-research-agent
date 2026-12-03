# ADR 0003: Background worker (arq) with interrupt-and-exit HITL

- Status: Accepted (2026-11-30, finalized 2026-12-03). Implemented: the arq worker runs the
  research/analysis graphs; `human_outline` and `human_feedback` checkpoint and exit; the API
  enqueues `resume_report` on a user action; progress streams over SSE via `run_events` + Redis
  pub/sub, with replay.

## Context
Generating a report takes 2 to 5 minutes and pauses twice for a human: outline approval and feedback. Running it inside the HTTP request, or inside FastAPI BackgroundTasks, loses work on restart and ties up API workers. The company stack uses Temporal, but that is heavier than this project needs.

## Decision
- An arq worker (Redis queue) runs the graphs.
- At each `interrupt()`, LangGraph saves a checkpoint to Postgres and the job ends, so no worker waits on a human.
- A user action enqueues `resume_report` with `Command(resume=...)`.
- Progress events are written to `run_events` and published on Redis. The API streams them to the browser over SSE, with replay.

## Consequences
- Pauses cost nothing while the graph waits for the user, and a crashed job can be retried from the last checkpoint.
- Worker concurrency (`max_jobs=2`) doubles as rate-limit protection for free-tier LLMs.
- Two more moving parts (Redis, the worker container), both in the same compose file.
- If load grows, Temporal is the upgrade path; the graph code doesn't change.
