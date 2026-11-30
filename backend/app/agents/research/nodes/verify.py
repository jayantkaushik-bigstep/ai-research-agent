"""verify node (RP-13): judge each drafted sentence against the evidence it cites.

Contract: runs in the section worker after `write`. Input is the worker's state with the
section's draft under `section` (and `report_id` for logs); output is
`{"sections": {section_id: verified_draft}}` for the `merge_by_key` reducer.

- The strong LLM judges up to `BATCH_SIZE` claims per call: supported, partial or unsupported.
- Unsupported claims are removed. Partial ones get one rewrite that may use only their cited
  evidence, then a re-judge; there is no second rewrite.
- A judge call that fails or doesn't parse leaves its claims `unverified`, never supported
  (CLAUDE.md Contract 1). A failed rewrite keeps the original text with its `partial` verdict;
  a failed re-judge keeps the rewrite as `unverified`. A verdict always judges the exact text it
  sits next to.
- `verdicts` ends with one entry per surviving sentence, `index` pointing into the new
  `sentences` (removed sentences leave no entry).
- `source_support` gives each cited source the share of its judged claims that held up
  (supported 1, partial 0.5, unsupported 0; unverified claims don't count), from final verdicts.
- With `PIPELINE_VERSION=v1` or `VERIFY_ENABLED=false` no LLM is called: every sentence is kept
  and marked `unverified`.

Logs carry ids, counts and exception types only, never claim or evidence text.
"""

import html
import logging
from collections import defaultdict
from typing import Any, Literal, TypedDict

from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field

from app.agents.research.prompts import REWRITE_PROMPT, VERIFY_PROMPT
from app.agents.research.state import ClaimVerdict, DraftSentence, Evidence, SectionDraft
from app.config import get_settings
from app.db.models import ClaimVerdict as Verdict
from app.db.models import SectionStatus
from app.providers.llm import get_llm

logger = logging.getLogger(__name__)

BATCH_SIZE = 10
MIN_SENTENCES = 3  # same floor as the writer: fewer surviving sentences → `weak`
_HELD_UP = {Verdict.supported: 1.0, Verdict.partial: 0.5, Verdict.unsupported: 0.0}


class ClaimJudgement(BaseModel):
    claim: int = Field(description="The claim id")
    verdict: Literal["supported", "partial", "unsupported"]
    note: str | None = Field(default=None, description="What the evidence doesn't back")


class Judgements(BaseModel):
    judgements: list[ClaimJudgement]


class RewrittenClaim(BaseModel):
    claim: int = Field(description="The claim id")
    text: str


class Rewrites(BaseModel):
    rewrites: list[RewrittenClaim]


class VerifyInput(TypedDict, total=False):
    report_id: str
    section: SectionDraft


Judged = dict[int, tuple[Verdict, str | None]]


async def verify_section(state: VerifyInput) -> dict[str, dict[str, SectionDraft]]:
    draft = state["section"]
    log_ids = (state.get("report_id"), draft.section_id)
    settings = get_settings()
    if settings.pipeline_version == "v1" or not settings.verify_enabled:
        verdicts = [
            ClaimVerdict(index=i, verdict=Verdict.unverified, note="verification is off")
            for i in range(len(draft.sentences))
        ]
        return {"sections": {draft.section_id: draft.model_copy(update={"verdicts": verdicts})}}

    evidence = {e.id: e for e in draft.evidence}
    texts = {i: s.text for i, s in enumerate(draft.sentences)}
    cited = {
        i: [eid for eid in s.evidence_ids if eid in evidence] for i, s in enumerate(draft.sentences)
    }
    # The writer only keeps cited sentences; a sentence with no known evidence can't be judged.
    judged: Judged = {
        i: (Verdict.unsupported, "cites no known evidence") for i in texts if not cited[i]
    }
    judged |= await _judge({i: t for i, t in texts.items() if cited[i]}, cited, evidence, log_ids)

    partial = [i for i, (verdict, _) in judged.items() if verdict is Verdict.partial]
    rewrites = await _rewrite({i: texts[i] for i in partial}, cited, evidence, log_ids)
    texts |= rewrites
    judged |= await _judge(rewrites, cited, evidence, log_ids)

    kept = [i for i in sorted(texts) if judged[i][0] is not Verdict.unsupported]
    update: dict[str, object] = {
        "sentences": [DraftSentence(text=texts[i], evidence_ids=cited[i]) for i in kept],
        "verdicts": [
            ClaimVerdict(index=new, verdict=judged[i][0], note=judged[i][1])
            for new, i in enumerate(kept)
        ],
        "source_support": source_support(judged, cited, evidence),
    }
    if draft.status is SectionStatus.ready and len(kept) < MIN_SENTENCES:
        update |= {
            "status": SectionStatus.weak,
            "note": f"Only {len(kept)} sentences held up against their sources.",
        }
    logger.info(
        "verify report_id=%s section_id=%s claims=%d rewritten=%d kept=%d verdicts=%s",
        *log_ids,
        len(texts),
        len(rewrites),
        len(kept),
        {v.value: sum(1 for verdict, _ in judged.values() if verdict is v) for v in Verdict},
    )
    return {"sections": {draft.section_id: draft.model_copy(update=update)}}


def source_support(
    judged: Judged, cited: dict[int, list[str]], evidence: dict[str, Evidence]
) -> dict[str, float]:
    """source_key → mean held-up score of the judged claims citing it (each claim counts once)."""
    scores: dict[str, list[float]] = defaultdict(list)
    for i, (verdict, _) in judged.items():
        if verdict is Verdict.unverified:
            continue
        for source_key in {evidence[eid].source_key for eid in cited[i]}:
            scores[source_key].append(_HELD_UP[verdict])
    return {key: sum(values) / len(values) for key, values in scores.items()}


async def _judge(
    claims: dict[int, str],
    cited: dict[int, list[str]],
    evidence: dict[str, Evidence],
    log_ids: tuple[str | None, str],
) -> Judged:
    """A verdict for every claim; a failed batch or a missing answer leaves it `unverified`."""
    judged: Judged = {}
    for batch in _batches(claims):
        answers = await _call(VERIFY_PROMPT, Judgements, batch, claims, cited, evidence, log_ids)
        for answer in answers.judgements if isinstance(answers, Judgements) else []:
            if answer.claim in batch and answer.claim not in judged:
                judged[answer.claim] = (Verdict(answer.verdict), answer.note)
    unverified = (Verdict.unverified, "the verifier could not judge this claim")
    return {i: judged.get(i, unverified) for i in claims}


async def _rewrite(
    claims: dict[int, str],
    cited: dict[int, list[str]],
    evidence: dict[str, Evidence],
    log_ids: tuple[str | None, str],
) -> dict[int, str]:
    """One constrained rewrite per claim; a failed or blank rewrite is left out."""
    rewritten: dict[int, str] = {}
    for batch in _batches(claims):
        answers = await _call(REWRITE_PROMPT, Rewrites, batch, claims, cited, evidence, log_ids)
        for answer in answers.rewrites if isinstance(answers, Rewrites) else []:
            text = answer.text.strip()
            if answer.claim in batch and answer.claim not in rewritten and text:
                rewritten[answer.claim] = text
    return rewritten


async def _call(
    prompt: ChatPromptTemplate,
    schema: type[BaseModel],
    batch: list[int],
    claims: dict[int, str],
    cited: dict[int, list[str]],
    evidence: dict[str, Evidence],
    log_ids: tuple[str | None, str],
) -> Any:
    """One strong-LLM call for a batch; a provider error (after retries and fallback) or an
    answer that doesn't parse returns None."""
    used = list(dict.fromkeys(eid for i in batch for eid in cited[i]))
    # Escaped so a page (or a claim drawn from one) can't close its delimiter and pose as
    # instructions; same rule as the write node.
    variables = {
        "evidence": "\n".join(
            f'<evidence id="{_escape(eid)}" source="{_escape(evidence[eid].source_key)}">'
            f"{_escape(evidence[eid].text)}</evidence>"
            for eid in used
        ),
        "claims": "\n".join(
            f'<claim id="{i}" cites="{_escape(" ".join(cited[i]))}">{_escape(claims[i])}</claim>'
            for i in batch
        ),
    }
    try:
        answer = await (prompt | get_llm("strong", schema=schema)).ainvoke(variables)
        failure = None if answer is not None else "no structured output"
    except Exception as exc:  # any failure degrades to `unverified`, never to supported
        answer, failure = None, type(exc).__name__
    if failure is not None:
        logger.warning(
            "verify %s call failed (%s), report_id=%s section_id=%s claims=%d",
            schema.__name__,
            failure,
            *log_ids,
            len(batch),
        )
    return answer


def _escape(text: str) -> str:
    return html.escape(text, quote=True)


def _batches(claims: dict[int, str]) -> list[list[int]]:
    ids = sorted(claims)
    return [ids[start : start + BATCH_SIZE] for start in range(0, len(ids), BATCH_SIZE)]
