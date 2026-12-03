# ADR 0002: Analysis agent is a separate LangGraph graph

- Status: Accepted (2026-11-30, finalized 2026-12-03). Implemented as `app/agents/analysis/graph.py`,
  run by its own `run_analysis` job (RP-36/RP-37).

## Context
The brief asks us to justify whether sentiment analysis and recommendations live inside the research graph or in their own graph.

## Decision
Build a separate graph (`app/agents/analysis`), run as its own worker job.

## Reasons
- **Different input:** it works on a finished report, not on topic research.
- **Different timing:** the user runs it on demand and may re-run it after section edits. Results are tied to a `report_hash`, so the UI can mark them as stale.
- **Independent evaluation and tracing:** its LangSmith runs and metrics don't mix with report generation.
- **Failure isolation:** a sentiment failure never blocks or corrupts the report.

## Consequences
- The report must be loaded from the database again, which is a small cost.
- One more job type and endpoint pair to maintain.
