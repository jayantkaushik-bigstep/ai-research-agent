# ResearchPilot: Evaluation Report

Status as of 2026-12-02. This report covers Module 4 (Evaluation & Observability) and deliverable 4
of the project brief: results on the test topics and a comparison of two versions of the system.

> **Read this first.** The evaluation system is complete: all 14 metrics the brief asks for are
> implemented, the 15-topic test set is in place, and both versions have been run on the same
> topic. **The run covers 1 of the 15 topics per version**, because free-tier rate limits (§7)
> allowed no more on the day. Every number below comes from a real run. Nothing is
> extrapolated. With one topic per version, the scores show that the system works end to end and
> give a first v1 vs v2 data point. They are not a statistically meaningful average.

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

Everything after the report (ingest, chat, scoring) is identical in both versions. Differences
in chat scores therefore come from the report the chatbot was given, not from verify itself.

---

## 4. Results: topic "Solid-state batteries for electric vehicles"

Sources: `eval/results/v1.json` and `v2.json`, summarized in `docs/eval_report.md` (generated by
`eval/compare.py`).

### 4.1 The two reports

| | v1 (verify off) | v2 (verify on) |
| --- | --- | --- |
| Sections | 7 | 5 |
| Claims (cited sentences) | 91 | 58 |
| Sources fetched / cited | 28 / 25 | 17 / 16 |
| App's own claim verdicts | 99 `unverified` (verify off) | 67 supported, 1 partial |

The two runs planned different outlines, so they are different reports, not the same report
with and without a filter. The v1 outline added "Integration into Electric Vehicles" and a
conclusion, and its market section covered companies and timelines.

### 4.2 Report quality

| Metric | v1 | v2 | Δ (v2 − v1) | Detail |
| --- | --- | --- | --- | --- |
| Citation validity | **0.68** | **0.59** | −0.09 | v1: 72/106 pairs fully supported, 31 partial, 3 unsupported. v2: 48/81, 30 partial, 3 unsupported. Neither cites an unfetched source |
| Groundedness | **0.80** | **0.81** | +0.01 | v1: 73/91 claims supported, 17 partial, **1 unsupported**. v2: 47/58, 11 partial, **0 unsupported** |
| Hallucination rate (unsupported claims) | **1.1%** | **0%** | −1.1 pts | The only direction consistent with verify removing unsupported claims |
| Coverage | **1.00** | **0.80** | −0.20 | v2 missed *key players* |
| Source diversity: domains | 18 | 16 | −2 | |
| Source diversity: max domain share | 0.18 | 0.06 | −0.12 | v2 spread more evenly |
| Source diversity: evenness | 0.96 | 1.00 | +0.04 | |
| Readability | **4 / 5** | **4 / 5** | 0 | Both: "well-organized … precise language", with minor repetition |

### 4.3 Section editing (HITL)

| Check | v1 | v2 |
| --- | --- | --- |
| Target section changed (version 1 → 2) | yes | yes |
| Every other section byte-identical | yes | yes |
| Every source label unchanged | yes | yes |
| Edit time | 33 s | 108 s |

Section-scoped editing (Contract 2) holds in both versions. The v2 edit takes longer because the
rewritten section is verified again.

### 4.4 Chatbot quality

Mean over the 3 answerable questions; refusal accuracy is over all 5.

| Metric | v1 | v2 | Δ |
| --- | --- | --- | --- |
| Refusal accuracy ("I don't know") | **1.00** (5/5) | **1.00** (5/5) | 0 |
| Faithfulness | **0.75** | **0.75** | 0 |
| Answer relevancy (1–5) | **5.0** | **3.0** | −2.0 |
| Context precision | **0.67** | **0.47** | −0.20 |
| Context recall | **1.00** | **1.00** | 0 |

Per question:

| Question | v1 relevancy / faithfulness | v2 relevancy / faithfulness | Why they differ |
| --- | --- | --- | --- |
| How does a solid-state battery differ from lithium-ion? | 5 / 0.80 | 5 / 0.75 | — |
| Why is scaling manufacturing hard? | 5 / 0.71 | 3 / 0.50 | v2 answer stayed general ("low yields, high cost") |
| When will they appear in production cars? | 5 / 0.75 | 1 / 1.00 | The v2 report has no timeline, so the bot gave none. The v1 report did ("mid-2020s", Toyota) |
| Sourdough recipe (off-topic) | refused | refused | — |
| Name of the lab technician (too specific) | refused | refused | — |

- **"I don't know" handling is perfect in both.** Both refusals in each version came from the
  answer model replying `NOT_IN_REPORT`, not from a retrieval score threshold (`CHAT_MIN_SCORE`
  is unset).
- **Retrieval always finds the right section** (recall 1.0 in both), with noise: a third to half
  of the top-5 chunks are irrelevant.

### 4.5 System metrics (LangSmith, per report)

| Metric | v1 | v2 | v2 / v1 |
| --- | --- | --- | --- |
| Latency (compute, excluding human pauses) | **245 s** | **508 s** | 2.1× |
| Tokens | **36,029** (18,371 prompt + 17,658 completion) | **69,963** (40,631 + 29,332) | 1.9× |
| Estimated cost (Groq on-demand prices) | **$0.019** | **$0.034** | 1.8× |
| LLM calls | 10 | 28 | 2.8× |
| Search calls | 8 | 6 | |
| Fetch calls | 64 | 0 *(not traced yet, see note)* | |
| Failed LLM calls | 1 | 0 | |

*Notes:*
- The v2 report ran before fetch tracing was added (RP-67, merged 2026-12-02), so its fetches
  weren't counted. The v1 report ran after.
- `docs/eval_report.md` shows v1 as "2 reports measured". The results file kept the run tag of
  an earlier v1 attempt that failed partway (§7), so that partial run is included there. The
  table above uses the completed report only.

### 4.6 LangSmith

| | v1 | v2 |
| --- | --- | --- |
| Report experiment | [researchpilot-v1-report-ee77e01c](https://smith.langchain.com/o/9ba0b664-8910-4260-9bd5-f08d1f49c404/datasets/0a101973-b34f-496a-9995-de43eaaf1501/compare?selectedSessions=40fe82f4-b49f-4c7c-a803-dcfe5e54a0bb) | [researchpilot-v2-report-b0a7b802](https://smith.langchain.com/o/9ba0b664-8910-4260-9bd5-f08d1f49c404/datasets/0a101973-b34f-496a-9995-de43eaaf1501/compare?selectedSessions=a6ced3ca-c9ee-43ad-90db-16c0ca03f27a) |
| Chat experiment | [researchpilot-v1-chat-ec4ec9e4](https://smith.langchain.com/o/9ba0b664-8910-4260-9bd5-f08d1f49c404/datasets/8b315483-efec-4c3c-9c3c-74e627bb0661/compare?selectedSessions=e32c1e87-9118-42cb-84be-0296dc5a1519) | [researchpilot-v2-chat-0f8f5d38](https://smith.langchain.com/o/9ba0b664-8910-4260-9bd5-f08d1f49c404/datasets/8b315483-efec-4c3c-9c3c-74e627bb0661/compare?selectedSessions=66e90414-b399-4265-b5b9-fded2d967682) |
| Traces | project `researchpilot-dev`, tag `eval:v1-20261202T114202Z` | tag `eval:v2-20261202T100948Z` |

---

## 5. Version comparison: what verify bought

| | Effect of verify (v2 vs v1), one topic |
| --- | --- |
| Hallucinated (unsupported) claims | 1 → **0** |
| Groundedness | 0.80 → 0.81, **no meaningful change** |
| Citation validity | 0.68 → 0.59, lower, but within what different reports produce |
| Cost | **about 2×** latency and tokens, **2.8×** LLM calls |

**Conclusion on this topic: verify removed the one unsupported claim, but did not raise overall
groundedness, at roughly double the cost.** The reason is visible in the verdicts:

- **Verify grades leniently.** In v2, verify marked 67 of 68 claim–source links "supported". The
  independent judge rated only 48 of 81 claim–source pairs fully supported, and 30 "partial".
  The two count slightly different units: links stored after verify, versus every evidence
  passage a sentence cites. The gap is still large.
- **Verify catches outright fabrication, not overreach.** Fully unsupported claims are rare even
  without it (1 of 91 in v1). The common failure is **partial support**: about 19% of claims in
  both versions generalize, merge or stretch their source. Verify accepts these as supported.

**Caveat:** with one topic per version, and different outlines and sources in each run,
run-to-run variation is as large as the effect being measured. Coverage (1.0 vs 0.8) and chat
relevancy (5.0 vs 3.0) differ because v2's outline happened to leave out companies and
timelines, not because of verify. Whether verify also removed timeline sentences from v2 was not
checked. A trustworthy verdict needs the full 15 topics.

**Judge stability check:** the v2 report was scored by two different judges, Gemini
(`gemini-3.6-flash`) and Qwen (`qwen3.8-27b`). Both gave **48/81** valid citations (29 vs 30
partial). This suggests the metric reflects the report, not the judge.

---

## 6. What we learned

1. **"Partial" is the real hallucination risk, not "unsupported".**
   - Contract 1 (no citation, no claim) works: no citation points to an unfetched source, and
     unsupported claims are about 1% or less.
   - But about 1 in 5 claims stretches its source in both versions.
   - The next version to test (v3) is a verify prompt that also rejects "partial", or a writer
     prompt that forbids merging facts across passages.
2. **Self-checks are lenient. An independent judge is necessary.** The app's verify step approved
   about 99% of links in a report the independent judge rated 59% fully valid. Without a separate
   judge model and separate prompts, the eval would have reported near-perfect support.
3. **Verify, as built, doesn't pay for itself yet.** It doubles latency and tokens for a 1-claim
   improvement on this topic. Either make it stricter (point 1) or run it only on sections with
   weak evidence.
4. **Coverage depends on the outline, not the writer.** The v1 outline included integration,
   companies and timelines, and scored 1.0 on coverage. The v2 outline didn't, scored 0.8, and its
   chatbot couldn't answer the timeline question. Seeding the outline with the aspects a reader
   expects would make reports more consistent.
5. **Retrieval recall is high, precision is low.**
   - Every answerable question retrieved the right section.
   - A third to half of the top-5 chunks are noise, which pulls faithfulness down.
   - A score threshold or a smaller k is worth testing.
6. **Refusal works through the prompt, not a threshold.** The too-specific question had retrieval
   scores of about 0.6, close to real answers (about 0.8) and far above off-topic (about 0.4). A
   score threshold alone would not have caught it; the answer model's `NOT_IN_REPORT` did.
7. **Free tiers are the binding constraint on evaluation, not cost.**
   - A report costs $0.02–0.03 at paid prices.
   - But it uses 36–70K tokens against a 200K-token daily cap per model and an 8K tokens-per-minute
     cap on Groq's free tier.
   - The Gemini fallback allows about 20 requests a day per model, and its strong model returned
     503 "high demand" during our runs.
   - The eval runner resumes step by step, and re-scores judge failures later without
     regenerating (`--rescore`), for exactly this reason.
8. **A fallback only helps if transient errors reach it in a working state.** One v1 attempt died
   because the writer model once returned malformed structured output (`400 tool_use_failed`),
   which the app treats as permanent, while the fallback model happened to be overloaded.
   Retrying that error on the primary model would likely have saved the run.

---

## 7. Limitations and what's left

| Item | Status | Impact |
| --- | --- | --- |
| Topics evaluated | **1 of 15** per version | One sample each; differences between versions are within run-to-run variation |
| v1 attempts | Two attempts failed before the successful run. First: the Groq account's daily token limit was used up. Second: `400 tool_use_failed` from the writer, not retried, while the Gemini fallback was overloaded (503) | Delayed the comparison; the third attempt completed |
| `tool_use_failed` not retried | Open bug in the app's retry rule | Runs can fail on a transient model error |
| Fetch call counts | Traced only from RP-67 on | 0 for the v2 report |
| Strong Gemini fallback cost | `gemini-3.8-flash` has no published price | Cost is "partial" for runs that fall back to it |

**To complete the evaluation:**
- **On free tiers:** about one topic per version per day on a single Groq account, filling in
  judge scores with `--rescore` after each daily reset.
- **On Groq's paid Developer plan:** the full 15 topics × 2 versions takes about 15 hours, for
  roughly $5.

---

## 8. Reproduce

Prerequisites: `make up`, `make migrate`, `make embedding-model`, provider keys in `.env`, and
`EVAL_JUDGE_*` set to a model the app doesn't use. Then, from `eval/`:

```
uv run --env-file ../.env python upload_datasets.py
uv run --project ../backend --env-file ../.env python run_eval.py --version v1 [--limit N]
uv run --project ../backend --env-file ../.env python run_eval.py --version v2 [--limit N]
uv run --project ../backend --env-file ../.env python run_eval.py --version v2 --rescore   # after judge failures
uv run python compare.py
```

Results go to `eval/results/<version>.json` and the comparison to `docs/eval_report.md`. The
LangSmith experiments are published automatically once every selected topic is done.
