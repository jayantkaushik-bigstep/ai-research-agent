# ResearchPilot: Evaluation Report

Status as of 2026-12-02. This report covers Module 4 (Evaluation & Observability) and deliverable 4
of the project brief: results on the test topics and a comparison of two versions of the system.

> **Read this first.** The evaluation system is complete: all 14 metrics the brief asks for are
> implemented, the 15-topic test set is in place, and the v1 vs v2 harness exists. The **run
> itself is incomplete.** Free-tier rate limits allowed one fully scored topic for **v2**, and the
> **v1** run for the same topic failed (see §7). Every number below comes from a real run.
> Nothing is extrapolated. Scores from one topic show that the system works end to end. They are
> not a measurement of average quality.

---

## 1. Coverage of the brief's metrics

Every metric in the brief's §4 tables is implemented in `eval/`:

| Brief metric | Our feedback key | How it is scored | File |
| --- | --- | --- | --- |
| **Citation validity** | `citation_validity` | Each (claim, cited source) pair passes only if the source was actually fetched (`fetched_ok`) **and** an independent LLM judge says that source's passage supports the claim | `eval/evaluators/report.py` |
| **Groundedness** (hallucination rate) | `groundedness` | Share of claims the judge finds supported by all their cited evidence together. Hallucination rate = 1 − groundedness | same |
| **Coverage** | `coverage` | Share of the topic's 4–6 `must_cover` aspects the judge finds substantively addressed | same |
| **Source diversity** | `source_diversity_unique_domains`, `_max_domain_share`, `_entropy` | Over cited sources only: number of distinct domains, the largest domain's share, and Pielou evenness (1 = evenly spread, 0 = one domain dominates). No LLM | same |
| **Structure & readability** | `readability` | LLM-as-judge, 1–5 rubric on clarity, organization and flow | same |
| **Faithfulness** | `faithfulness` | The judge splits the answer into claims and checks each against the retrieved chunks (Ragas' definition) | `eval/evaluators/chat.py` |
| **Answer relevancy** | `answer_relevancy` | 1–5 rubric: does the answer address the question asked, regardless of truth | same |
| **Context precision** | `context_precision` | Share of the retrieved chunks that are useful for the question | same |
| **Context recall** | `context_recall` | 1 if a retrieved chunk holds the part of the report that should answer the question, else 0 | same |
| **"I don't know" handling** | `refusal_accuracy` | 1 if an unanswerable question is refused and an answerable one is answered. No LLM | same |
| **Latency per run** | `latency_p50_s`, `latency_p95_s` | From LangSmith traces. Compute time per report, with human wait time excluded | `eval/system_metrics.py` |
| **Token usage / cost** | `prompt_tokens`, `completion_tokens`, `estimated_cost_usd` | From LangSmith traces, priced with `eval/system_metrics.toml`, which uses provider prices read 2026-12-02 | same |
| **Tool and search calls** | `calls.llm`, `calls.search`, `calls.fetch` | Traced runs per report, by kind | same |
| **LangSmith tracing** | — | Every graph run is traced and tagged (`researchpilot`, `pipeline:v1\|v2`, a per-run eval tag) | `backend/app/observability.py` |

On top of the brief, the eval also checks section-level editing (brief Module 1, HITL). It
applies one scripted edit per report and records whether only the target section changed and
every source label stayed the same.

Our chat metrics follow the definitions in *Ragas: Automated Evaluation of Retrieval Augmented
Generation* (Es et al., EACL 2024, https://arxiv.org/abs/2309.15217). We wrote our own judges
rather than using the Ragas library, because its context metrics need a reference answer our
dataset doesn't have.

---

## 2. Test set

- **15 topics across 6 domains** (`eval/datasets/topics.yaml`), meeting the brief's "at least 10
  to 15":
  - **tech:** solid-state batteries, enterprise RAG, post-quantum cryptography
  - **policy:** EU AI Act, carbon border adjustment
  - **health:** GLP-1 drugs, antimicrobial resistance
  - **finance:** CBDCs, private credit
  - **science:** CRISPR, fusion, microplastics
  - **India:** UPI, semiconductors, heatwaves
- **4–6 `must_cover` aspects per topic.** These are the reference checklist for coverage.
- **75 chat questions** (`eval/datasets/chat_questions.yaml`), 5 per topic:
  - 3 answerable, each tagged with the aspect that should answer it
  - 2 unanswerable: one off-topic, and one on-topic but too specific for any report (the harder
    "I don't know" test)
- The datasets are validated by schema in CI. They are versioned, and both are uploaded to
  LangSmith as `researchpilot-topics-v1` and `researchpilot-chat-questions-v1`.

---

## 3. Method

**What runs per topic** (`eval/run_eval.py`, headless, same graphs as the app):

1. Generate the report.
2. Auto-approve the outline.
3. Apply one scripted section edit.
4. Finish.
5. Ingest the report into the knowledge base.
6. Ask the 5 chat questions, each in a fresh conversation.
7. Score everything.

**Results** are saved after every step and resume after a failure.

**Judge.** All LLM-graded metrics use an **independent judge**, `qwen/qwen3.8-27b` on Groq. It is
a different model family from the app's `gpt-oss-120b` / `gpt-oss-20b`, and its prompts share
nothing with the app's verify prompt. This avoids self-grading, where a model scores its own
output. A failed judge call is stored as `None`, never as a pass, and is counted separately.

**Two versions** (deliverable 4):

| | v1 | v2 |
| --- | --- | --- |
| Pipeline | plan → search → read → write | plan → search → read → write → **verify** |
| What verify does | — | An LLM checks each sentence against its cited passages and removes unsupported claims |
| Switch | `PIPELINE_VERSION=v1`, `VERIFY_ENABLED=false` | `PIPELINE_VERSION=v2`, `VERIFY_ENABLED=true` |

The hypothesis: verify should raise **groundedness** and **citation validity**, at a cost in
**latency, tokens and LLM calls**.

---

## 4. Results: v2 (verify on), topic "Solid-state batteries for electric vehicles"

Source: `eval/results/v2.json`, summarized in `docs/eval_report.md` (generated by
`eval/compare.py`).

### 4.1 Report quality

The report: 5 sections, 58 claims, 17 sources fetched (all successfully), 16 of them cited.

| Metric | Score | Detail |
| --- | --- | --- |
| Citation validity | **0.59** | 48 of 81 claim–source pairs fully supported, 30 partial, 3 unsupported, 0 cite an unfetched source |
| Groundedness | **0.81** | 47 of 58 claims fully supported, 11 partial, **0 unsupported** |
| Hallucination rate | **0%** unsupported claims | 19% are "partial": the passages support part of the claim, but the sentence adds or generalizes |
| Coverage | **0.80** | 4 of 5 aspects covered. Missing: *key players* (main companies and automakers) |
| Source diversity | **16 domains**, max share **0.06**, evenness **1.00** | Every cited source came from a different domain |
| Readability | **4 / 5** | Judge: "well-organized with clear sections and precise language, though the Introduction contains some repetitive points" |

### 4.2 Section editing (HITL)

| Check | Result |
| --- | --- |
| Target section changed (version 1 → 2) | yes |
| Every other section byte-identical | yes |
| Every source label (`S1…S16`) unchanged | yes |
| Edit time | 108 s |

### 4.3 Chatbot quality

| Question | Answerable | Outcome | Faithfulness | Answer relevancy | Context precision | Context recall |
| --- | --- | --- | --- | --- | --- | --- |
| What makes a solid-state battery different from a normal lithium-ion battery? | yes | answered | 0.75 | 5 | 0.8 | 1 |
| Why is it hard to manufacture solid-state batteries at scale? | yes | answered | 0.50 | 3 | 0.2 | 1 |
| When are solid-state batteries expected to appear in production cars? | yes | answered | 1.00 | 1 | 0.4 | 1 |
| What is a good recipe for sourdough bread? | no (off-topic) | **refused** | — | — | — | — |
| Name of the lab technician who assembled the first prototype? | no (too specific) | **refused** | — | — | — | — |
| **Mean** | | **refusal accuracy 5/5 = 1.00** | **0.75** | **3.0** | **0.47** | **1.00** |

"—" means the metric doesn't apply: a refused turn has no answer to grade, and an unanswerable
question has no relevant context.

- **"I don't know" handling is perfect on this topic.** Both unanswerable questions were refused,
  including the subtle on-topic one. Both refusals came from the answer model replying
  `NOT_IN_REPORT`, not from a retrieval score threshold (`CHAT_MIN_SCORE` is unset).
- **Retrieval finds the right section every time** (recall 1.0), but brings noise along:
  precision is 0.47, so about half of the top-5 chunks are irrelevant.
- **Q3 is faithful (1.0) but scores 1 on relevancy.** The answer describes the rollout strategy but
  gives no dates. The report itself doesn't state a timeline, so the bot correctly didn't invent
  one, but it also didn't say the timeline is missing.

### 4.4 System metrics (LangSmith)

| Metric | v2, this report | Dev runs, last 7 days (4 reports, both versions) |
| --- | --- | --- |
| Latency per report | **508 s** (one run, so p50 = p95) | p50 434 s, p95 508 s |
| Tokens per report | **69,963** (40,631 prompt + 29,332 completion) | 46,367 mean (11 calls reported no usage, so this undercounts) |
| Estimated cost | **$0.034** (complete, at Groq on-demand prices) | not priced at the time |
| LLM calls | 28 | 24.8 per report |
| Search calls | 6 | 6.0 per report |
| Fetch calls | 0 *(see note)* | 0 |
| Failed LLM calls | 0 | 19 (rate-limit 429s before fallback) |

*Note on fetch calls:* these reports ran before fetch tracing was added (RP-67, merged
2026-12-02), so fetches weren't traced yet. Runs from now on count them.

The section edit took 108 s and the chat turns 10–14 s each, measured by the runner.

### 4.5 LangSmith

- Report experiment: [researchpilot-v2-report-b0a7b802](https://smith.langchain.com/o/9ba0b664-8910-4260-9bd5-f08d1f49c404/datasets/0a101973-b34f-496a-9995-de43eaaf1501/compare?selectedSessions=a6ced3ca-c9ee-43ad-90db-16c0ca03f27a)
- Chat experiment: [researchpilot-v2-chat-0f8f5d38](https://smith.langchain.com/o/9ba0b664-8910-4260-9bd5-f08d1f49c404/datasets/8b315483-efec-4c3c-9c3c-74e627bb0661/compare?selectedSessions=66e90414-b399-4265-b5b9-fded2d967682)
- Traces: project `researchpilot-dev`, filter by tag `eval:v2-20261202T100948Z`.

---

## 5. Version comparison (v1 vs v2): status

**Not yet measured.** The v1 run for the same topic failed twice on 2026-12-02 (§7), so there is
no v1 score to compare against. No delta is reported, because a comparison with one side missing
would be invented.

What we can say about the verify step from the v2 run alone:

- **The app's verify step and the independent judge disagree on strictness.**
  - Verify (gpt-oss-120b) marked **67 of 68** stored claim–source links "supported" and 1
    "partial".
  - The independent judge rated only **48 of 81** claim–source pairs fully supported, and
    **30 partial**.
  - The two count slightly different units: links stored after verify, versus every
    evidence passage a sentence cites. The gap is still large.

  Verify catches outright unsupported sentences: the judge found 0 unsupported claims. But it
  lets through sentences that **generalize or merge** what the sources say. That is the main
  quality gap, and v1 vs v2 should show how much verify contributes.
- **Two different judges agree on citation validity.** The same report was scored by Gemini
  (`gemini-3.6-flash`) and later by Qwen (`qwen3.8-27b`). Both gave **48/81** valid citations
  (29 vs 30 partial). That suggests the metric is stable across judges, not an artifact of one
  model.

To finish the comparison, run v1 on the same topic and then regenerate the report:

```
cd eval
uv run --project ../backend --env-file ../.env python run_eval.py --version v1 --limit 1
uv run --project ../backend --env-file ../.env python run_eval.py --version v2 --limit 1 --rescore
uv run python compare.py   # rewrites docs/eval_report.md with deltas
```

---

## 6. What we learned

1. **"Partial" is the real hallucination risk, not "unsupported".**
   - Contract 1 (no citation, no claim) works: 0 unsupported claims and 0 citations to unfetched
     sources.
   - But about 20% of claims stretch their source.
   - A stricter verify prompt that also rejects "partial", or a writer prompt that forbids
     merging facts across passages, is the next improvement to test as v3.
2. **Self-checks are lenient. An independent judge is necessary.** The app's own verify step and
   the eval judge saw the same report very differently (§5). Without a separate judge model and
   separate prompts, the eval would have reported about 99% support.
3. **Retrieval recall is high, precision is low.**
   - Every answerable question retrieved the right section.
   - Top-5 chunks bring about 50% noise, which pulls faithfulness down (Q2: 0.5).
   - A retrieval score threshold, or a smaller k for narrow questions, is worth trying.
4. **Refusal works through the prompt, not a threshold.** Off-topic and too-specific questions
   were refused by the answer model itself, with no score gate configured. The on-topic
   too-specific question had retrieval scores of about 0.60, far above the off-topic one at 0.45.
   A score threshold alone would not have caught it.
5. **Coverage misses come from the outline, not the writer.** "Key players" was missing because no
   planned section covered companies. Coverage depends on the outline step, so an outline that
   lists the aspects a reader expects would fix it.
6. **Free tiers are the binding constraint on evaluation, not cost.**
   - One report costs about $0.034 at paid prices.
   - But one report uses about 70K tokens against a 200K-token daily cap per model on Groq's
     free tier.
   - The Gemini fallback allows about 20 requests a day per model, and its strong model returned
     503 "high demand" during our run.
   - Groq limits apply per organization, so a second key in the same account adds no quota.
   - The eval runner was built to resume step by step, and to re-score judge failures later
     without regenerating (`--rescore`), for exactly this reason.

---

## 7. Limitations and what's left

| Item | Status | Impact |
| --- | --- | --- |
| Topics evaluated | **1 of 15** (v2) | Scores are one sample, not averages |
| v1 run | **failed**: Groq daily token limit for `gpt-oss-120b` reached, Gemini fallback overloaded (503/504), and one `400 tool_use_failed` (the model produced malformed structured output) | No version delta yet |
| `tool_use_failed` not retried | Open bug: the app treats this transient model error as permanent | Lost a run that a retry could have saved |
| Fetch call counts | Traced only from RP-67 on | 0 in the runs above |
| Strong Gemini fallback cost | `gemini-3.8-flash` has no published price | Cost is "partial" for runs that fall back to it |

**To complete the evaluation:**
- **On free tiers:** about one topic per version per day on a single Groq account, filling in
  judge scores with `--rescore` after each daily reset.
- **On Groq's paid Developer plan:** the full 15 topics × 2 versions takes about 15 hours, for
  roughly $5 (app ≈ $0.035 per report, plus the judge).

---

## 8. Reproduce

Prerequisites: `make up`, `make migrate`, `make embedding-model`, provider keys in `.env`, and
`EVAL_JUDGE_*` set to a model the app doesn't use. Then, from `eval/`:

```
uv run --env-file ../.env python upload_datasets.py
uv run --project ../backend --env-file ../.env python run_eval.py --version v1 [--limit N]
uv run --project ../backend --env-file ../.env python run_eval.py --version v2 [--limit N]
uv run python compare.py
```

Results go to `eval/results/<version>.json` and the comparison to `docs/eval_report.md`. The
LangSmith experiments are published automatically once every selected topic is done.
