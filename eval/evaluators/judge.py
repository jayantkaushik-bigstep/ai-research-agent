"""The independent LLM judge shared by the report (T45) and chat (T46) evaluators.

No self-grading (critical-patterns.md): the evaluators' prompts are written for evaluation and
share nothing with the app's prompts, and the model comes from eval-only settings:
- `EVAL_JUDGE_PROVIDER`: `groq` or `gemini`.
- `EVAL_JUDGE_MODEL`: the model name; refused if it equals the app's `MODEL_STRONG` or
  `FALLBACK_MODEL_STRONG`, the models that write and verify reports and answer chat questions.
- `EVAL_JUDGE_API_KEY`: the key for that provider (its own quota, apart from the app's).
`judge_from_env()` reads these from the process environment (they sit under "Evaluation" in the
root .env.example) and raises `JudgeConfigError` when they are missing. A Groq judge answers in
JSON mode with the answer's JSON Schema in the system prompt (`with_json_schema`): tool calling
broke on Groq's non-OpenAI models, which call the answer tool by a made-up name, and their
`json_schema` mode isn't strict. Both providers retry rate limits and 5xx (`max_retries`). A judge is any callable
`(system, user, schema) -> schema instance`, so tests inject a fake.

Graded text is untrusted (written from web pages): callers put it into prompts with `escape()`
inside delimiter tags. A failed or malformed judge answer raises `JudgeError`, which evaluators
turn into `failed()`: `score: None` with the error in the comment, never a pass.

Results use LangSmith's evaluator format, `{"key", "score", "comment"}` dicts, per
https://docs.langchain.com/langsmith/code-evaluator-sdk.
"""

import html
import json
import os
from collections.abc import Mapping
from typing import Protocol

from pydantic import BaseModel


class Judge(Protocol):
    def __call__[T: BaseModel](self, system: str, user: str, schema: type[T]) -> T: ...


class JudgeConfigError(Exception):
    """The eval judge is not configured, or is configured to grade its own work."""


class JudgeError(Exception):
    """The judge's answer is missing or doesn't match the question."""


_PROVIDERS = ("groq", "gemini")
_MAX_RETRIES = 6  # free tiers rate-limit per minute; the SDKs back off between attempts
# Groq refuses a request whose output allowance exceeds the model's output tokens per minute
# (1K on the free tier for some models), and reserves a large default when none is given.
_GROQ_MAX_TOKENS = 800


def judge_from_env(env: Mapping[str, str] = os.environ) -> Judge:
    """The LLM judge configured by the EVAL_JUDGE_* variables (see the module docstring)."""
    provider = env.get("EVAL_JUDGE_PROVIDER", "").strip()
    model = env.get("EVAL_JUDGE_MODEL", "").strip()
    api_key = env.get("EVAL_JUDGE_API_KEY", "").strip()
    if provider not in _PROVIDERS:
        raise JudgeConfigError(f"set EVAL_JUDGE_PROVIDER to one of {_PROVIDERS}")
    if not (model and api_key):
        raise JudgeConfigError("set EVAL_JUDGE_MODEL and EVAL_JUDGE_API_KEY")
    app_models = {env.get(k, "").strip() for k in ("MODEL_STRONG", "FALLBACK_MODEL_STRONG")}
    if model in app_models:
        raise JudgeConfigError(
            f"EVAL_JUDGE_MODEL={model} is the app's strong model: the judge would grade its own work"
        )

    if provider == "groq":
        from langchain_groq import ChatGroq

        groq = ChatGroq(
            model=model,
            api_key=api_key,
            temperature=0,
            max_retries=_MAX_RETRIES,
            max_tokens=_GROQ_MAX_TOKENS,
        )

        def groq_judge[T: BaseModel](system: str, user: str, schema: type[T]) -> T:
            structured = groq.with_structured_output(schema, method="json_mode")
            return structured.invoke(
                [("system", with_json_schema(system, schema)), ("human", user)]
            )

        return groq_judge

    from langchain_google_genai import ChatGoogleGenerativeAI

    gemini = ChatGoogleGenerativeAI(
        model=model, api_key=api_key, temperature=0, max_retries=_MAX_RETRIES
    )

    def gemini_judge[T: BaseModel](system: str, user: str, schema: type[T]) -> T:
        return gemini.with_structured_output(schema).invoke([("system", system), ("human", user)])

    return gemini_judge


def with_json_schema(system: str, schema: type[BaseModel]) -> str:
    """The system prompt for JSON mode: the answer's shape has to be spelled out."""
    shape = json.dumps(schema.model_json_schema())
    return f"{system}\n\nReply with only a JSON object that matches this JSON Schema:\n{shape}"


def ask[T: BaseModel](judge: Judge, system: str, user: str, schema: type[T]) -> T:
    try:
        answer = judge(system, user, schema)
    except Exception as exc:  # any judge failure scores None, never a pass
        raise JudgeError(f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(answer, schema):
        raise JudgeError("no structured output")
    return answer


def by_id[V](ids: list[str], answers: list[tuple[str, V]]) -> list[V]:
    """The answers in `ids` order; exactly one answer per id, or JudgeError."""
    got = dict(answers)
    if len(answers) != len(ids) or set(got) != set(ids):
        raise JudgeError(f"judge answered {len(answers)} ids, expected {len(ids)}")
    return [got[i] for i in ids]


def result(key: str, score: float | None, comment: str | None) -> dict:
    return {"key": key, "score": score, "comment": comment}


def failed(key: str, exc: JudgeError) -> dict:
    return result(key, None, f"judge failed: {exc}"[:300])


def escape(text: str) -> str:
    # Same as the app's writer: a passage can't close its own tag and pose as instructions.
    return html.escape(text, quote=True)
