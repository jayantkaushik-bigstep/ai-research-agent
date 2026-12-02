# Critical Patterns

Patterns that have caused (or nearly caused) an incident in this project. Grows over time.
Add an entry when: a real incident's root cause is a code/process pattern, a near-miss is caught
in review, a debug session runs longer than ~2 hours, or the same mistake is made by 2+ people.

**Format:** Name — the failure mode — the specific prevention.

## Patterns

- **Vendor code assumes Unix signals unconditionally** (near-miss, RP-57) — arq's own
  `Worker.close()` always reads `signal.SIGUSR1` when a test passes `handle_signals=False`, and
  Windows's `signal` module has no `SIGUSR1` (upstream unfixed as of arq 0.26.3/main, no
  platform guard in its source) → the test that needs `handle_signals=False` monkeypatches
  `signal.SIGUSR1` to an existing `Signals` member (e.g. `signal.SIGTERM`) for the duration of
  the test on `win32`; arq only uses the value to name its shutdown log line, so any real signal
  works. Same family as RP-55's native-Windows dev gaps: check a vendor library's source for a
  platform guard before assuming "Windows isn't supported" means "it crashes everywhere else
  too."
- **Text-matched citation markers** (near-miss, RP-28 review) — the report view turned every
  literal `[n]` into a clickable citation to `Sn`, so a footnote copied from a web page, an
  escaped `\[n\]`, or a markdown reference definition (`[1]: https://…`) could link a sentence to a
  source it never cited, or to an unfetched URL → a marker links only to a label in the section's
  `source_labels`; reference definitions are dropped before rendering; content renders no links or
  images; tests cover a gap in labels, a report source the section doesn't cite, and a definition.
- **Eval metrics that silently cover the wrong runs** (near-miss, RP-47 review) — LangSmith's
  `runs.query_v2` looks back only one day unless `min_start_time` is set, and the research,
  analysis and chat graphs share one `report_id`, so a "per report" latency/token number can
  quietly drop older runs or mix in chat turns → always pass an explicit start time, state
  which root graphs are measured in the output, and report failed or usage-less LLM calls as
  their own counts instead of folding them into totals.
- **UI unlocked between "accepted" and "picked up"** (near-miss, RP-29 review) — a HITL endpoint
  only enqueues a resume and the worker changes the report status later, so the refetch after a
  2xx still showed `awaiting_feedback`: the page didn't lock or poll, and a user could send a
  second request, answer a clarification twice, or finalize mid-revision → after an accepted
  request the client locks and polls until `updated_at` or the status moves; preferably the API
  sets the busy status in the same transaction as its state guard, before enqueueing. Recurred
  in RP-62: Retry leaves the report `failed` until the worker resumes, so the report page cached
  `failed`, stopped refreshing, and only the live progress showed "Report ready" → while the
  event stream reports a status the page's copy doesn't have, the page keeps refreshing.
  And when the API sets the busy status itself, the worker must still publish it (RP-63): it
  skipped the event because the status already matched, so progress kept saying "Outline
  ready" through the whole research run.

- **Idempotency test that a state guard already passes** (near-miss, RP-20) — the "duplicate
  resume is ignored" test repeated an outline answer after the run had moved on to feedback, so
  the wrong-state check ignored it and the test stayed green with the idempotency-key check
  removed → test a duplicate in a state where the guard alone would accept it (a second feedback
  answer while the report is paused at feedback again), and check that the test fails with the
  key check disabled.
- **Replayed stream event taken as a new job's outcome** (near-miss, RP-38 review) — the report
  event stream replays its whole history, and the analysis API keeps no "running" state, so an old
  `analysis` event (a past failure, or the analysis already shown) could end the wait for a run
  just started → a client waiting on a job records the last event id at the click and accepts
  only newer events, ignores a `done` for the result already shown, and enables the action only
  once the stream has replayed; tests replay each kind of old event after the click and fail when
  a guard is removed.

- **Client-chosen ids reaching row ids** (near-miss, RP-21 review) — the outline approval kept
  any UUID the client sent as a section id, and assemble uses those ids as `sections.id`, so an id
  naming another report's section could break that report's assembly for good or write to the
  other report's links and claims → the API keeps only ids of the planned outline (from the
  checkpoint) and mints the rest; tests send another report's section id.
- **Concurrency tests whose requests never overlap** (near-miss, RP-21 review) — `asyncio.gather`
  of in-process requests ran one after another, so the "two approvals, one job" test stayed green
  with the row lock (`FOR UPDATE`) removed → start the second request from inside the first's
  open transaction (e.g. its enqueue hook), assert it waits, and check the test fails with the
  lock removed.
- **Tests that bet on which parallel branch finishes first** (incident, CI on PR #41) — the
  worker test cut a run while section B waited at its gate and assumed section A, running in
  parallel via `Send`, had already finished and been checkpointed; on the slower CI runner it
  hadn't, A was rewritten and CI went red while every local run passed → wait for the condition
  itself (e.g. A's result in the checkpoint's `pending_writes`) instead of an unrelated event, and
  prove the fix by slowing the other branch (a short sleep) to reproduce the CI failure.

- **A job with no status of its own, guarded only by the client** (near-miss, RP-37 review) — the
  analysis job doesn't change `reports.status`, so the first design accepted every `POST` and
  had the UI lock until the `analysis` SSE event; but the stream replays old events (an old
  `done` unlocked the button at once) and a reload or second tab knew nothing, so each click
  cost a quota unit and a full LLM run → enqueue such a job under a fixed per-resource arq job id
  with `keep_result=0` and turn arq's refusal into a 409 (quota rolled back); a client waiting on
  a replayed stream only takes events newer than the last id it saw before its request.
- **Stacked PR merged into an already-merged base** (incident, PRs #41/#42) — RP-37's PR #42
  targeted `feat/reports-api` (PR #41); #41 merged into `main` first, then #42 merged into the old
  branch, so RP-37's code never reached `main` while its UI (#43) did → don't leave PRs stacked:
  once the base PR merges, retarget the stacked PR to `main` before merging it (or base it on
  `main` from the start), and after any merge check `git merge-base --is-ancestor <head> origin/main`.

- **Frontend claims a backend check that was never built** (near-miss, RP-49 review) —
  `web/src/api/baseApi.ts` sends `X-CSRF: 1` with a comment that "the backend refuses mutations
  without it (CSRF defence alongside the origin check)", and `web/vite.config.ts` claims "the
  Origin header is passed through unchanged for the backend's origin check"; the backend has no
  CSRF or Origin check anywhere, and `config.py`'s `allowed_origin` field is declared but never
  read → a comment describing a security control is not evidence the control exists; grep the
  backend for the claimed check before trusting a frontend comment about it. Tracked as a new
  ticket to either implement the check or remove the stale code and comments; not fixed here
  (CSRF/Origin implementation was out of RP-49's scope). Resolved in RP-54: removed the `X-CSRF`
  header send and the false CSRF/Origin/session-cookie comments in `baseApi.ts`, `chat.ts` and
  `vite.config.ts`, and the unused `allowed_origin` field in `config.py` — there is no
  session-cookie auth to protect, so no backend check was built instead.

- **Components built but never mounted** (near-miss, RP-59) — the outline editor (T27) and
  progress timeline (T26) were built and unit-tested on their own, but no task wired them into
  the report page and the client had no approve-outline call, so every report stopped at
  "Outline ready" with no way forward and no visible progress, while all tests passed. Then
  the report page itself turned out unreachable (RP-61): the route existed, but nothing linked
  to it → a component task names the page that renders it (or the task that will), every
  route has a way in from the UI, and a page test drives the user flow through each status the
  page can be in.

- **A framework's own loop_factory silently outranks the global asyncio policy** (near-miss,
  RP-55 review) — `asyncio.set_event_loop_policy()` only changes what `new_event_loop()` builds
  by default; uvicorn 0.36+ instead passes an explicit `loop_factory` to `asyncio.run` and picks
  `ProactorEventLoop` outright on `win32`, so setting the policy in `app/config.py` fixed arq,
  alembic and the test suite but left `uvicorn app.main:app` raising the exact same
  `psycopg.InterfaceError` it was meant to fix — the policy was already moot by the time the app
  module (and its import-time fix) was even imported, because uvicorn builds the loop before
  loading the app → don't trust a process-wide asyncio fix without launching the real entrypoint
  command and hitting an endpoint that touches the thing being fixed (here, `GET /api/ready`);
  where a library takes an explicit loop/factory argument, a global policy change can't reach it,
  and the fix has to go through that argument instead (`app/winloop.py`, wired via
  `--loop app.winloop:loop_factory`).
- **A masked problem resurfaces once a deeper layer is fixed** (near-miss, RP-55 review) — with
  `ProactorEventLoop` rejected outright, nothing ever got far enough to notice that `localhost`
  resolves slowly (IPv6-then-IPv4 fallback against Docker Desktop's IPv4-only port proxy) on this
  native Windows machine; fixing the event loop uncovered a second failure one layer down
  (`psycopg_pool.PoolTimeout` after 30s against the exact same `.env.example` defaults that had
  looked fine) → after fixing a hard failure, re-run the original repro end-to-end rather than
  stopping at "the first error is gone"; a slow dependency a prior bug was hiding can look like a
  clean fix until something downstream times out.
- **LLM-output parser tested only against fakes in its own format** (bug, chat citations) — the
  chat graph's `map_citations` matched only ASCII `[C1]`, and every test's fake answer was written
  as `[C1]`, so the suite stayed green while the real answer model (gpt-oss on Groq) wrote
  `【C1】`, `[ C2 ][ C3 ]` and `[C1, C2]`; nothing matched, no citation survived, and Contract 1
  turned every real answer into "This isn't covered in the report." → a parser of model output
  accepts the variants real models produce (fullwidth brackets, inner spaces, comma lists), and
  its test fixtures include strings copied from real model runs, not only the format the prompt
  asks for; when a model-facing feature "never finds anything", log or capture one raw model
  output (locally, never in shared logs) before blaming retrieval.

- **A retry loop routed on state an earlier attempt left behind** (near-miss, section source
  retry) — the section worker's new retry (read finds nothing → broaden → search → read) would
  naturally route on the section's draft status, but the failed first read writes an
  `insufficient_sources` draft into the merge-by-key `sections`, and a successful second read
  returns no `sections` key, so the stale status survives and a status check ends the section
  unwritten even though the retry found evidence → route a loop on the current attempt's own
  output (here `evidence`, which read returns on every attempt, `[]` when empty), never on a
  reducer-merged key an earlier attempt may have set; test the "first attempt fails, retry
  succeeds" case and check it fails when routing on the stale status.

## Watch-list

Risks for this project that haven't bitten yet:

- **LLM-invented citation** — the writer emits a URL or source label that was never fetched →
  citations attach at read time (`source_key` on every passage); the writer may cite only evidence
  ids; only `fetched_ok` sources get an `S` label; the validator drops anything else.
- **Self-grading evaluation** — the eval judge reuses the verify node's prompt or model and scores
  its own work → evaluators use a different judge prompt and model.
- **Edit leaks into other sections** — a section edit re-runs or renumbers untouched sections →
  dispatch only target sections; labels are never renumbered; test that other sections stay
  byte-identical.
- **Parallel `Send` branches overwrite state** — two section workers write the same state key →
  merge reducers on `sections` and `sources`.
- **Check-then-connect SSRF** — the guard and the HTTP client resolve DNS separately, so a rebinding
  host reaches an internal address → connect to the exact address that was vetted; re-check on
  every redirect.
- **Prompt injection from a fetched page** — page text tells the model to ignore instructions or
  cite something else → evidence delimiters, no tools for the writer, output validated against
  evidence ids.
- **Cross-user retrieval** — a vector query without the `report_id` filter returns another user's
  chunks → retriever requires an ownership-checked `report_id`; isolation test with two users.
- **Free-tier rate limits mid-run** — 429s fail reports once several users are active → fast/strong
  tiers, Groq → Gemini fallback, Redis token bucket, `max_jobs=2`, checkpoint resume on Retry.
- **Unverified shown as supported** — the judge call fails and claims pass as verified → keep them
  as `unverified` and mark them in the UI.
- **Tests reading a developer's `.env`** — the suite passes locally and fails on a clean checkout →
  test settings supply every required value explicitly; trust only a clean-clone CI run.
- **Green PRs that break together** — two PRs pass CI separately and break `dev` when merged →
  update from latest `dev` and re-run CI before merging when the same files changed.
