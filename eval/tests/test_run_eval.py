"""Eval runner (T48) with a fake pipeline and a failing judge: no backend, network or keys.

Cases: a fresh run takes every topic through report, ingest, chat and scores in topic order and
writes the results file; a rerun skips topics already done (the ticket's test); a failed step
is recorded on its topic, the next topics still run, and the rerun resumes at that step; with
`rescore`, only done topics with a failed judge call are scored again, with no pipeline call; chat
turns are asked with an empty history, scored, and resume at the first unasked question; a
missing chat graph is recorded as skipped; a judge failure is stored as `score: None`, never a
pass; a results file for another dataset version is refused; experiments and system metrics are
noted as skipped without tracing or with topics left, published once with tracing, and retried
after an error; publishing replays the stored outputs and scores.
"""

import asyncio
import copy
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import langsmith
import pytest

from dataset_schema import load
from evaluators.chat import ChatTurnSnapshot
from run_eval import Results, finalize, publish_experiments, run_topics

TOPICS, QUESTIONS = load()


def snapshot(topic) -> dict[str, Any]:
    return {
        "topic_id": topic.id,
        "topic": topic.topic,
        "sections": [
            {
                "title": "Background",
                "text": "A fact [1].",
                "claims": [
                    {
                        "sentence": "A fact.",
                        "citations": [{"source_label": "S1", "evidence": "a fact"}],
                    }
                ],
            }
        ],
        "sources": [
            {"label": "S1", "url": "https://a.example/1", "domain": "a.example", "fetched_ok": True}
        ],
    }


class FakePipeline:
    tracing = False
    langsmith_project = "eval-test"
    chat_skip_reason = "chat graph not available (test)"

    def __init__(self, *, chat: bool = False, fail: dict[str, int] | None = None) -> None:
        self.calls: list[tuple] = []
        self.log: list[str] = []  # the runner's progress lines
        self.fail = dict(fail or {})  # "ingest:<topic>" / "chat:<question>" -> failures left
        self.chat = self._chat if chat else None
        self.reports: dict[str, str] = {}

    def _maybe_fail(self, key: str) -> None:
        if self.fail.get(key, 0) > 0:
            self.fail[key] -= 1
            raise RuntimeError(f"429 rate limited ({key})")

    async def generate(self, topic, run_tag: str) -> dict[str, Any]:
        self.calls.append(("generate", topic.id, run_tag))
        report_id = f"report-{topic.id}"
        self.reports[report_id] = topic.id
        edit = {"section_id": "s1", "target_changed": True, "others_unchanged": True}
        return {"report_id": report_id, "report": snapshot(topic), "edit": edit}

    async def ingest(self, report_id: str) -> int:
        self.calls.append(("ingest", report_id))
        self._maybe_fail(f"ingest:{self.reports.get(report_id, report_id.removeprefix('report-'))}")
        return 3

    async def _chat(self, report_id: str, question: str, history: list) -> ChatTurnSnapshot:
        q = next(q for q in QUESTIONS.questions if q.question == question)
        self.calls.append(("chat", report_id, q.id, list(history)))
        self._maybe_fail(f"chat:{q.id}")
        if not q.answerable:
            return ChatTurnSnapshot(question=question, answer="Not in the report.", refused=True)
        context = {
            "text": "a fact",
            "section_id": "s1",
            "section_title": "Background",
            "score": 0.9,
        }
        return ChatTurnSnapshot(
            question=question,
            answer="A fact [S1].",
            refused=False,
            contexts=[context],
            citations=[
                {"section_id": "s1", "section_title": "Background", "source_labels": ["S1"]}
            ],
        )


def failing_judge(system: str, user: str, schema: type) -> Any:
    raise TimeoutError("judge unavailable")


def run(
    pipeline: FakePipeline, path: Path, n: int, *, judge: Any = failing_judge, rescore=False
) -> Results:
    results = Results.open(path, "v1", TOPICS.version)
    topics = TOPICS.topics[:n]
    asyncio.run(
        run_topics(
            pipeline,
            results,
            topics,
            QUESTIONS,
            TOPICS,
            judge,
            rescore=rescore,
            log=pipeline.log.append,
        )
    )
    return results


def on_disk(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def by_key(scores: list[dict]) -> dict[str, dict]:
    return {s["key"]: s for s in scores}


def test_fresh_run_takes_every_topic_through_every_step(tmp_path: Path) -> None:
    path = tmp_path / "v1.json"
    pipeline = FakePipeline()
    run(pipeline, path, 2)

    first, second = (t.id for t in TOPICS.topics[:2])
    data = on_disk(path)
    tag = data["run_tag"]
    assert tag.startswith("eval:v1-") and data["verify_enabled"] is False
    assert pipeline.calls == [
        ("generate", first, tag),
        ("ingest", f"report-{first}"),
        ("generate", second, tag),
        ("ingest", f"report-{second}"),
    ]
    entry = data["topics"][first]
    assert entry["done"] is True and "error" not in entry
    assert entry["report"]["report"] == snapshot(TOPICS.topics[0])
    assert entry["report"]["edit"]["others_unchanged"] is True
    assert entry["ingest"]["chunks"] == 3
    assert entry["chat"] == {"skipped": "chat graph not available (test)"}
    assert entry["scores"]["chat"] == {}

    scores = by_key(entry["scores"]["report"])
    # Judge-free metric scored; every judged metric failed to None with the reason, not a pass.
    assert scores["source_diversity_unique_domains"]["score"] == 1
    for key in ("citation_validity", "groundedness", "coverage", "readability"):
        assert scores[key]["score"] is None
        assert "judge failed" in scores[key]["comment"]


def test_resume_skips_topics_already_done(tmp_path: Path) -> None:
    path = tmp_path / "v1.json"
    run(FakePipeline(), path, 1)
    before = on_disk(path)

    pipeline = FakePipeline()
    run(pipeline, path, 2)

    first, second = (t.id for t in TOPICS.topics[:2])
    assert [c[:2] for c in pipeline.calls] == [
        ("generate", second),
        ("ingest", f"report-{second}"),
    ]
    # Not regenerated, re-ingested or even re-scored.
    assert [line for line in pipeline.log if line.startswith(f"{first}:")] == [
        f"{first}: done, skipped"
    ]
    after = on_disk(path)
    assert after["topics"][first] == before["topics"][first]
    assert after["run_tag"] == before["run_tag"]  # the resumed run keeps its tag
    assert after["topics"][second]["done"] is True


def test_rescore_scores_again_only_topics_with_a_failed_judge_call(tmp_path: Path) -> None:
    path = tmp_path / "v1.json"
    run(FakePipeline(), path, 2)
    first, second = (t.id for t in TOPICS.topics[:2])
    data = on_disk(path)
    for r in data["topics"][second]["scores"]["report"]:  # as if its judge calls had passed
        r["score"], r["comment"] = r["score"] if r["score"] is not None else 1.0, "ok"
    path.write_text(json.dumps(data), encoding="utf-8")

    judged: list[str] = []

    def counting_judge(system: str, user: str, schema: type) -> Any:
        judged.append(schema.__name__)
        raise TimeoutError("judge unavailable")

    pipeline = FakePipeline()
    run(pipeline, path, 2, judge=counting_judge, rescore=True)

    assert pipeline.calls == []  # nothing regenerated, re-ingested or re-asked
    assert pipeline.log == [f"{first}: rescoring", f"{first}: done", f"{second}: done, skipped"]
    assert judged  # the first topic's judged metrics were asked again
    after = on_disk(path)
    assert after["topics"][second] == data["topics"][second]
    assert after["topics"][first]["report"] == data["topics"][first]["report"]


def test_failed_step_is_recorded_and_resumed_at_that_step(tmp_path: Path) -> None:
    path = tmp_path / "v1.json"
    first, second = (t.id for t in TOPICS.topics[:2])
    run(FakePipeline(fail={f"ingest:{first}": 1}), path, 2)

    data = on_disk(path)
    assert "429 rate limited" in data["topics"][first]["error"]
    assert "done" not in data["topics"][first] and "ingest" not in data["topics"][first]
    assert data["topics"][second]["done"] is True  # the run moved on

    pipeline = FakePipeline()
    run(pipeline, path, 2)
    # The report was kept: only the failed step and the ones after it ran.
    assert pipeline.calls == [("ingest", f"report-{first}")]
    entry = on_disk(path)["topics"][first]
    assert entry["done"] is True and "error" not in entry
    assert entry["report"] == data["topics"][first]["report"]


def test_chat_turns_are_scored_and_resume_at_the_first_unasked_question(tmp_path: Path) -> None:
    path = tmp_path / "v1.json"
    topic = TOPICS.topics[0]
    asked = [q for q in QUESTIONS.questions if q.topic_id == topic.id]
    run(FakePipeline(chat=True, fail={f"chat:{asked[2].id}": 1}), path, 1)

    entry = on_disk(path)["topics"][topic.id]
    assert list(entry["chat"]["turns"]) == [q.id for q in asked[:2]]
    assert "error" in entry

    pipeline = FakePipeline(chat=True)
    run(pipeline, path, 1)
    chat_calls = [c for c in pipeline.calls if c[0] == "chat"]
    assert chat_calls == [("chat", f"report-{topic.id}", q.id, []) for q in asked[2:]]

    entry = on_disk(path)["topics"][topic.id]
    assert entry["done"] is True
    assert list(entry["scores"]["chat"]) == [q.id for q in asked]
    for q in asked:
        scores = by_key(entry["scores"]["chat"][q.id])
        assert scores["refusal_accuracy"]["score"] == 1.0
        assert entry["chat"]["turns"][q.id]["turn"]["refused"] is (not q.answerable)
        if q.answerable:
            assert scores["faithfulness"]["score"] is None  # judge failed: not a pass


def test_results_for_another_dataset_version_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "v1.json"
    run(FakePipeline(), path, 1)
    with pytest.raises(SystemExit, match="move it away"):
        Results.open(path, "v1", TOPICS.version + 1)
    with pytest.raises(SystemExit, match="move it away"):
        Results.open(path, "v2", TOPICS.version)


class Metrics:
    def __init__(self, runs: int) -> None:
        self.runs = runs

    def to_dict(self) -> dict:
        return {"runs": self.runs}


def test_finalize_publishes_once_with_tracing_and_notes_why_not_otherwise(
    tmp_path: Path,
) -> None:
    path = tmp_path / "v1.json"
    pipeline = FakePipeline()
    results = run(pipeline, path, 2)
    topics = TOPICS.topics[:2]
    published: list[int] = []
    collected: list[dict] = []

    def publish(results, topics, questions):
        published.append(len(topics))
        if len(published) == 1:
            raise ConnectionError("LangSmith down")
        return {"report": {"name": "exp-1", "url": "https://smith.example/exp-1"}}

    def collect(**kwargs):
        collected.append(kwargs)
        return Metrics(len(collected))

    def fin(topics=topics) -> dict:
        finalize(results, pipeline, topics, QUESTIONS, publish=publish, collect_metrics=collect)
        return on_disk(path)

    data = fin()
    assert data["experiments"]["skipped"].startswith("LangSmith tracing not configured")
    assert data["system_metrics"] == data["experiments"]

    pipeline.tracing = True
    data = fin(TOPICS.topics[:3])
    assert data["experiments"]["skipped"] == f"1 topic(s) not done: {TOPICS.topics[2].id}"
    assert published == []

    data = fin()
    assert data["experiments"] == {"error": "ConnectionError: LangSmith down"}
    assert data["system_metrics"] == {"runs": 1}
    assert collected[0] == {
        "project_name": "eval-test",
        "pipeline_version": "v1",
        "extra_tags": [data["run_tag"]],
        "since": datetime.fromisoformat(data["started_at"]),
    }

    data = fin()  # retried after the error
    assert data["experiments"]["report"]["url"] == "https://smith.example/exp-1"
    data = fin()  # published once; metrics refreshed
    assert published == [2, 2]
    assert data["system_metrics"] == {"runs": 3}


def test_publish_replays_stored_outputs_and_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "v1.json"
    topics = TOPICS.topics[:2]
    run(FakePipeline(chat=True), path, 1)
    results = run(FakePipeline(), path, 2)  # second topic without chat
    stored = copy.deepcopy(results.data)

    topic_ids = {t.id for t in topics}
    examples = {
        "researchpilot-topics-v1": [
            SimpleNamespace(inputs={"topic_id": t.id, "topic": t.topic}) for t in TOPICS.topics
        ],
        "researchpilot-chat-questions-v1": [
            SimpleNamespace(inputs={"topic_id": q.topic_id, "question": q.question})
            for q in QUESTIONS.questions
        ],
    }
    client = SimpleNamespace(list_examples=lambda dataset_name: examples[dataset_name])
    replayed: dict[str, list] = {}

    def fake_evaluate(target, *, data, evaluators, experiment_prefix, metadata, client):
        (evaluator,) = evaluators
        replayed[experiment_prefix] = [(target(e.inputs), evaluator(e.inputs)) for e in data]
        assert metadata["pipeline_version"] == "v1" and metadata["verify_enabled"] is False
        name = f"{experiment_prefix}-x"
        return SimpleNamespace(experiment_name=name, url=f"https://smith.example/{name}")

    monkeypatch.setattr(langsmith, "evaluate", fake_evaluate)
    out = publish_experiments(results, topics, QUESTIONS, client=client)

    assert out["report"] == {
        "name": "researchpilot-v1-report-x",
        "url": "https://smith.example/researchpilot-v1-report-x",
    }
    reports = replayed["researchpilot-v1-report"]
    assert len(reports) == len(topic_ids)  # only the run's topics
    for (outputs, scores), t in zip(reports, topics, strict=True):
        entry = stored["topics"][t.id]
        assert outputs == {"report": entry["report"]["report"]}
        assert scores == {"results": entry["scores"]["report"]}

    turns = replayed["researchpilot-v1-chat"]
    first = stored["topics"][topics[0].id]
    assert len(turns) == len(first["chat"]["turns"]) == 5  # the topic without chat is left out
    for (outputs, scores), qid in zip(turns, first["chat"]["turns"], strict=True):
        assert outputs == {"turn": first["chat"]["turns"][qid]["turn"]}
        assert scores == {"results": first["scores"]["chat"][qid]}
