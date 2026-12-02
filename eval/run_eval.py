"""Headless evaluation runner (T48): generate, edit, ingest, chat and score every topic.

    uv run --project ../backend --env-file ../.env python run_eval.py --version v1
    uv run --project ../backend --env-file ../.env python run_eval.py --version v2 --limit 3

A real run uses the backend's environment (`--project ../backend`, its own lockfile): every
package eval needs is already a backend dependency, so eval's own project (and CI) never
installs the backend, and a backend dependency change never stales eval's lockfile.

`--version v1` runs the pipeline with the verify step off, `v2` with it on (PIPELINE_VERSION and
VERIFY_ENABLED are set for the backend; every graph run is tagged `pipeline:<version>`). The
backend is driven in-process by `backend_pipeline.py`; it needs what the worker needs (`make up`,
`make migrate`, `make embedding-model`, provider keys in .env). The judge comes from
`EVAL_JUDGE_*`; publishing needs the datasets uploaded (`python upload_datasets.py`).

Per topic, in order, sequentially (free-tier rate limits):
1. `report`: generate the report, auto-approve the outline, apply one scripted section edit,
   finish (see `backend_pipeline`), and keep its `ReportSnapshot` and the edit check.
2. `ingest`: put the report into its knowledge base.
3. `chat`: ask each of the topic's chat questions, each in a fresh conversation (empty history),
   keeping each `ChatTurnSnapshot` (`backend_pipeline` runs the chat graph, RP-66).
4. `scores`: run `report_evaluators` on the report and `chat_evaluators` on each turn, locally.
   A judge failure is stored as `score: None`, never as a pass.

Results and resume. Everything goes to `results/<version>.json` (gitignored), written after
every step (atomically). A rerun skips topics marked `done` and resumes a partial topic at its
first missing step: an interrupted `report` step is redone from scratch (a new report: the
half-run one is abandoned), `ingest` is redone (it replaces the report's chunks), chat resumes
at the first unasked question, and scoring is redone. A step that fails records its error on
the topic and the run moves to the next topic, so a rerun retries it. A results file from a
different dataset version is refused (scores wouldn't be comparable). `--rescore` also re-runs
scoring (only) for done topics with a failed judge call, e.g. after a judge's daily quota reset,
without regenerating anything.

When LangSmith tracing is configured and every selected topic is done, the stored outputs and
scores are published as one LangSmith experiment per dataset (`researchpilot-topics-v<N>`,
`researchpilot-chat-questions-v<N>`, uploaded first with upload_datasets.py), replaying the
stored scores (no second judge call), and the system metrics (T47) for this run's tag are
collected. Without tracing both are noted as not available. Rerunning a finished version only
retries publishing (if it failed) and refreshes the system metrics.
"""

import argparse
import asyncio
import inspect
import json
import os
import sys
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from dataset_schema import ChatQuestion, ChatQuestionSet, Topic, TopicSet, load
from evaluators.chat import chat_evaluators
from evaluators.judge import Judge, judge_from_env
from evaluators.report import report_evaluators
from upload_datasets import NAME_PREFIX

RESULTS_DIR = Path(__file__).parent / "results"
VERSIONS = ("v1", "v2")


class Pipeline(Protocol):
    """What the runner needs from the app; `backend_pipeline.BackendPipeline` in a real run."""

    tracing: bool
    langsmith_project: str
    chat: Callable[..., Any] | None  # (report_id, question, history) -> ChatTurnSnapshot
    chat_skip_reason: str

    async def generate(self, topic: Topic, run_tag: str) -> dict[str, Any]: ...
    async def ingest(self, report_id: str) -> int: ...


# ---------------------------------------------------------------- results file


class Results:
    """The results file of one version. `save()` after every change."""

    def __init__(self, path: Path, data: dict[str, Any]) -> None:
        self.path = path
        self.data = data

    @classmethod
    def open(cls, path: Path, version: str, dataset_version: int) -> "Results":
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if data["version"] != version or data["dataset_version"] != dataset_version:
                raise SystemExit(
                    f"{path} holds {data['version']} results for dataset "
                    f"v{data['dataset_version']}, not {version} for v{dataset_version}: "
                    "move it away to start over"
                )
            return cls(path, data)
        started = datetime.now(UTC)
        return cls(
            path,
            {
                "version": version,
                "verify_enabled": version == "v2",
                "dataset_version": dataset_version,
                # Extra tag on every graph run, so system metrics select exactly this run.
                "run_tag": f"eval:{version}-{started.strftime('%Y%m%dT%H%M%SZ')}",
                "started_at": started.isoformat(),
                "topics": {},
                "experiments": {},
                "system_metrics": None,
            },
        )

    def topic(self, topic_id: str) -> dict[str, Any]:
        return self.data["topics"].setdefault(topic_id, {})

    def save(self) -> None:
        self.data["updated_at"] = datetime.now(UTC).isoformat()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)  # a crash mid-write never leaves a truncated file


# ---------------------------------------------------------------- scoring


def score(evaluators: Iterable[Callable[..., Any]], **args: Any) -> list[dict[str, Any]]:
    """Run evaluators the way LangSmith calls them: each gets only the arguments it names
    (`inputs`, `outputs`, `reference_outputs`). List results are flattened."""
    results: list[dict[str, Any]] = []
    for evaluator in evaluators:
        params = inspect.signature(evaluator).parameters
        out = evaluator(**{k: v for k, v in args.items() if k in params})
        results.extend(out if isinstance(out, list) else [out])
    return results


def chat_reference(q: ChatQuestion) -> dict[str, Any]:
    return {"answerable": q.answerable, "expected_aspect": q.expected_aspect}


# ---------------------------------------------------------------- runner


async def run_topics(
    pipeline: Pipeline,
    results: Results,
    topics: list[Topic],
    questions: ChatQuestionSet,
    topic_set: TopicSet,
    judge: Judge,
    *,
    rescore: bool = False,
    log: Callable[[str], None] = print,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Run every topic not yet done, step by step, saving after each step. With `rescore`, a
    done topic with a failed judge call is scored again (nothing else is re-run)."""
    report_evals = report_evaluators(judge)
    chat_evals = chat_evaluators(judge, topic_set)
    for topic in topics:
        entry = results.topic(topic.id)
        if entry.get("done"):
            if rescore and judge_failed(entry["scores"]):
                log(f"{topic.id}: rescoring")
                _score_topic(results, entry, topic, questions, report_evals, chat_evals)
                log(f"{topic.id}: done")
            else:
                log(f"{topic.id}: done, skipped")
            continue
        try:
            await _run_topic(
                pipeline, results, entry, topic, questions, report_evals, chat_evals, clock, log
            )
        except Exception as exc:  # noqa: BLE001 - recorded on the topic, retried next run
            entry["error"] = f"{type(exc).__name__}: {exc}"[:500]
            results.save()
            log(f"{topic.id}: failed ({entry['error']})")


async def _run_topic(
    pipeline: Pipeline,
    results: Results,
    entry: dict[str, Any],
    topic: Topic,
    questions: ChatQuestionSet,
    report_evals: list[Callable[..., Any]],
    chat_evals: list[Callable[..., Any]],
    clock: Callable[[], float],
    log: Callable[[str], None],
) -> None:
    if "report" not in entry:
        log(f"{topic.id}: generating")
        start = clock()
        generated = await pipeline.generate(topic, results.data["run_tag"])
        entry["report"] = generated | {"seconds": clock() - start}
        results.save()
    report_id = entry["report"]["report_id"]

    if "ingest" not in entry:
        log(f"{topic.id}: ingesting")
        start = clock()
        entry["ingest"] = {"chunks": await pipeline.ingest(report_id), "seconds": clock() - start}
        results.save()

    topic_questions = [q for q in questions.questions if q.topic_id == topic.id]
    if pipeline.chat is None:
        entry["chat"] = {"skipped": pipeline.chat_skip_reason}
    else:
        if "turns" not in entry.get("chat", {}):  # first ask, or skipped by an earlier run
            entry["chat"] = {"turns": {}}
        turns = entry["chat"]["turns"]
        for q in topic_questions:
            if q.id in turns:
                continue
            log(f"{topic.id}: asking {q.id}")
            start = clock()
            turn = await pipeline.chat(report_id, q.question, [])
            turns[q.id] = {"turn": turn.model_dump(), "seconds": clock() - start}
            results.save()

    log(f"{topic.id}: scoring")
    _score_topic(results, entry, topic, questions, report_evals, chat_evals)
    log(f"{topic.id}: done")


def judge_failed(scores: dict[str, Any]) -> bool:
    """Whether any stored score is a failed judge call (`None` with "judge failed")."""
    results = [*scores["report"], *(r for turn in scores["chat"].values() for r in turn)]
    return any(r["score"] is None and "judge failed" in (r["comment"] or "") for r in results)


def _score_topic(
    results: Results,
    entry: dict[str, Any],
    topic: Topic,
    questions: ChatQuestionSet,
    report_evals: list[Callable[..., Any]],
    chat_evals: list[Callable[..., Any]],
) -> None:
    topic_questions = [q for q in questions.questions if q.topic_id == topic.id]
    scores: dict[str, Any] = {
        "report": score(
            report_evals,
            inputs={"topic_id": topic.id, "topic": topic.topic},
            outputs={"report": entry["report"]["report"]},
            reference_outputs={"must_cover": [a.model_dump() for a in topic.must_cover]},
        ),
        "chat": {},
    }
    for q in topic_questions:
        turn = entry["chat"].get("turns", {}).get(q.id)
        if turn is not None:
            scores["chat"][q.id] = score(
                chat_evals,
                inputs={"topic_id": topic.id, "topic": topic.topic, "question": q.question},
                outputs={"turn": turn["turn"]},
                reference_outputs=chat_reference(q),
            )
    entry["scores"] = scores
    entry["done"] = True
    entry.pop("error", None)
    results.save()


# ---------------------------------------------------------------- LangSmith


def publish_experiments(
    results: Results, topics: list[Topic], questions: ChatQuestionSet, client: Any = None
) -> dict[str, Any]:
    """One LangSmith experiment per dataset from the stored outputs and scores.

    The target looks the stored output up by example, and one replay evaluator returns the
    stored scores, so publishing makes no pipeline or judge call.
    """
    from langsmith import Client, evaluate

    client = client or Client()
    data = results.data
    entries = {t.id: data["topics"][t.id] for t in topics}
    metadata = {
        "pipeline_version": data["version"],
        "verify_enabled": data["verify_enabled"],
        "run_tag": data["run_tag"],
        "topics": len(topics),
    }
    prefix = f"{NAME_PREFIX}-{data['version']}"
    question_ids = {(q.topic_id, q.question): q.id for q in questions.questions}

    def report_of(inputs: dict) -> dict:
        return {"report": entries[inputs["topic_id"]]["report"]["report"]}

    def report_scores(inputs: dict) -> dict:
        return {"results": entries[inputs["topic_id"]]["scores"]["report"]}

    def turn_of(inputs: dict) -> dict:
        qid = question_ids[(inputs["topic_id"], inputs["question"])]
        return {"turn": entries[inputs["topic_id"]]["chat"]["turns"][qid]["turn"]}

    def turn_scores(inputs: dict) -> dict:
        qid = question_ids[(inputs["topic_id"], inputs["question"])]
        return {"results": entries[inputs["topic_id"]]["scores"]["chat"][qid]}

    def examples(dataset: str, keep: Callable[[dict], bool]) -> list[Any]:
        return [e for e in client.list_examples(dataset_name=dataset) if keep(e.inputs)]

    out: dict[str, Any] = {}
    dataset = f"{NAME_PREFIX}-topics-v{data['dataset_version']}"
    run = evaluate(
        report_of,
        data=examples(dataset, lambda i: i["topic_id"] in entries),
        evaluators=[report_scores],
        experiment_prefix=f"{prefix}-report",
        metadata=metadata,
        client=client,
    )
    out["report"] = {"name": run.experiment_name, "url": run.url}

    asked = {
        (q.topic_id, q.question)
        for q in questions.questions
        if q.id in entries.get(q.topic_id, {}).get("chat", {}).get("turns", {})
    }
    if asked:
        dataset = f"{NAME_PREFIX}-chat-questions-v{data['dataset_version']}"
        run = evaluate(
            turn_of,
            data=examples(dataset, lambda i: (i["topic_id"], i["question"]) in asked),
            evaluators=[turn_scores],
            experiment_prefix=f"{prefix}-chat",
            metadata=metadata,
            client=client,
        )
        out["chat"] = {"name": run.experiment_name, "url": run.url}
    else:
        out["chat"] = {"skipped": "no chat turns"}
    return out


def finalize(
    results: Results,
    pipeline: Pipeline,
    topics: list[Topic],
    questions: ChatQuestionSet,
    *,
    publish: Callable[..., dict[str, Any]] = publish_experiments,
    collect_metrics: Callable[..., Any] | None = None,
    log: Callable[[str], None] = print,
) -> None:
    """Publish the experiments (once) and collect system metrics, when tracing allows."""
    data = results.data
    pending = [t.id for t in topics if not data["topics"].get(t.id, {}).get("done")]
    if pending:
        note = f"{len(pending)} topic(s) not done: {', '.join(pending)}"
    elif not pipeline.tracing:
        note = "LangSmith tracing not configured (LANGSMITH_API_KEY unset)"
    else:
        note = None
    if note is not None:
        if not data["experiments"].get("report", {}).get("url"):  # keep a published link
            data["experiments"] = {"skipped": note}
            data["system_metrics"] = {"skipped": note}
            results.save()
        log(f"experiments and system metrics: {note}")
        return

    if not data["experiments"].get("report", {}).get("url"):
        try:
            data["experiments"] = publish(results, topics, questions)
        except Exception as exc:  # noqa: BLE001 - recorded, retried on the next run
            data["experiments"] = {"error": f"{type(exc).__name__}: {exc}"[:500]}
        results.save()

    if collect_metrics is None:
        from backend_pipeline import RUN_NAME
        from system_metrics import collect

        def collect_metrics(**kwargs: Any) -> Any:
            return collect(root_names=[RUN_NAME], **kwargs)

    try:
        metrics = collect_metrics(
            project_name=pipeline.langsmith_project,
            pipeline_version=data["version"],
            extra_tags=[data["run_tag"]],
            since=datetime.fromisoformat(data["started_at"]),
        )
        data["system_metrics"] = metrics.to_dict()
    except Exception as exc:  # noqa: BLE001 - recorded, retried on the next run
        data["system_metrics"] = {"error": f"{type(exc).__name__}: {exc}"[:500]}
    results.save()


# ---------------------------------------------------------------- CLI


def select_topics(topic_set: TopicSet, limit: int | None) -> list[Topic]:
    return topic_set.topics[:limit] if limit else list(topic_set.topics)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--version", required=True, choices=VERSIONS, help="v1: verify off")
    parser.add_argument("--limit", type=int, help="only the first N topics")
    parser.add_argument("--results", type=Path, help="results file (default results/<v>.json)")
    parser.add_argument(
        "--rescore", action="store_true", help="rescore done topics with a failed judge call"
    )
    args = parser.parse_args(argv)

    topic_set, questions = load()
    topics = select_topics(topic_set, args.limit)
    results = Results.open(
        args.results or RESULTS_DIR / f"{args.version}.json", args.version, topic_set.version
    )

    from backend_pipeline import BackendPipeline, app_model_env, configure_backend

    settings = configure_backend(args.version)
    judge = judge_from_env({**os.environ, **app_model_env(settings)})

    async def run() -> Pipeline:
        async with BackendPipeline.open(settings) as pipeline:
            await run_topics(
                pipeline, results, topics, questions, topic_set, judge, rescore=args.rescore
            )
            return pipeline

    pipeline = asyncio.run(run())
    if pipeline.tracing:
        from langchain_core.tracers.langchain import wait_for_all_tracers

        wait_for_all_tracers()  # every trace is sent before metrics are queried
    finalize(results, pipeline, topics, questions)
    done = sum(bool(results.data["topics"].get(t.id, {}).get("done")) for t in topics)
    print(f"{done}/{len(topics)} topics done; results in {results.path}")
    return 0 if done == len(topics) else 1


if __name__ == "__main__":
    sys.exit(main())
