# Testing Rules

Applies to all code: `backend` (pytest + pytest-asyncio, respx; DB tests against the pgvector +
Redis containers), `web` (Vitest + Testing Library, MSW), `web/e2e` (Playwright) and `eval`.

## HARD BLOCKS (reject if violated)

1. **List first, extend before adding.** Whenever writing a test:
   1. Write down the list of behaviours and cases the change needs covered.
   2. Go through the existing tests for that area and check, case by case, whether an existing
      test can be expanded to cover it (a new parametrize case, an extra assertion, a fixture
      variant).
   3. Create a new test only for a case no existing test can reasonably absorb.
2. **New logic ships with tests** — any non-trivial function, node, route or rule is covered,
   by an extended test or, when necessary, a new one.
3. **No tests on real secrets, PII or live providers** — tests use synthetic fixtures and the
   `fake` LLM / search providers; HTTP is mocked with respx. Tests are deterministic and hermetic.
4. **No skipped / `.only` / xfail-without-reason tests committed** — they silently reduce coverage.

## REQUIRED PATTERNS

- **Mock the boundaries** — LLM, search, web fetch, LangSmith, clock, randomness — in unit tests.
  Keep a small set of integration tests on real Postgres + Redis.
- **Cover the risk paths first:** uncited sentence dropped; failed fetch never cited; stable
  `S` labels across a revision; editing one section leaves the others byte-identical; HITL
  pause/resume survives a restart; SSRF blocks (private IPs, redirect to private); another user's
  report → 404; quota cap under concurrency; off-topic chat question → refusal with no answer LLM call.
- **Data-layer tests use the production schema path** (Alembic migrations, psycopg 3), not
  `create_all` or SQLite, and an explicit throwaway database URL.
- **Test settings supply every required env var** — never depend on a developer's `.env`.
- **Coverage target:** ~90% on changed lines; prioritise failure handling and decision logic.

## SUPPRESSIONS (do NOT flag)

- Generated code (`web/src/api/types.ts`) without hand-written logic.
- Thin pass-through adapters with no branching.
