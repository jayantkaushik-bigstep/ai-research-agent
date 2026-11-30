import copy
import re
from types import SimpleNamespace

import pytest
import yaml
from pydantic import ValidationError

import dataset_schema
from dataset_schema import (
    ANSWERABLE_PER_TOPIC,
    QUESTIONS_PER_TOPIC,
    TOPIC_COUNT,
    Domain,
    load,
    parse,
)
from upload_datasets import build_payloads, upload


@pytest.fixture(scope="module")
def raw() -> tuple[dict, dict]:
    return (
        yaml.safe_load(dataset_schema.TOPICS_FILE.read_text(encoding="utf-8")),
        yaml.safe_load(dataset_schema.CHAT_QUESTIONS_FILE.read_text(encoding="utf-8")),
    )


def test_shipped_datasets_are_valid():
    topics, questions = load()

    assert len(topics.topics) == TOPIC_COUNT
    assert {t.domain for t in topics.topics} == set(Domain)
    assert all(4 <= len(t.must_cover) <= 6 for t in topics.topics)
    assert len(questions.questions) == TOPIC_COUNT * QUESTIONS_PER_TOPIC
    assert sum(q.answerable for q in questions.questions) == TOPIC_COUNT * ANSWERABLE_PER_TOPIC


def _set(path, value):
    def mutate(topics, questions):
        target = {"t": topics, "q": questions}[path[0]]
        for key in path[1:-1]:
            target = target[key]
        target[path[-1]] = value

    return mutate


def _first_answerable(questions):
    return next(q for q in questions["questions"] if q["answerable"])


def _first_unanswerable(questions):
    return next(q for q in questions["questions"] if not q["answerable"])


def _drop_aspect(topics, questions):
    del topics["topics"][0]["must_cover"][4:]
    del topics["topics"][0]["must_cover"][3]


def _seventh_aspect(topics, questions):
    aspects = topics["topics"][0]["must_cover"]
    aspects.extend({"id": f"extra-{i}", "description": "x"} for i in range(7 - len(aspects)))


def _duplicate_topic_id(topics, questions):
    topics["topics"][1]["id"] = topics["topics"][0]["id"]


def _duplicate_aspect_id(topics, questions):
    aspects = topics["topics"][0]["must_cover"]
    aspects[1]["id"] = aspects[0]["id"]


def _missing_domain(topics, questions):
    for t in topics["topics"]:
        if t["domain"] == "india":
            t["domain"] = "tech"


def _duplicate_question_id(topics, questions):
    questions["questions"][1]["id"] = questions["questions"][0]["id"]


def _answerable_without_aspect(topics, questions):
    del _first_answerable(questions)["expected_aspect"]


def _unanswerable_with_aspect(topics, questions):
    q = _first_unanswerable(questions)
    q["expected_aspect"] = topics["topics"][0]["must_cover"][0]["id"]


def _topic(topics, topic_id):
    return next(t for t in topics["topics"] if t["id"] == topic_id)


def _aspect_from_other_topic(topics, questions):
    q = _first_answerable(questions)
    own = {a["id"] for a in _topic(topics, q["topic_id"])["must_cover"]}
    other = next(t for t in topics["topics"] if t["id"] != q["topic_id"])
    q["expected_aspect"] = next(a["id"] for a in other["must_cover"] if a["id"] not in own)


def _unknown_topic(topics, questions):
    questions["questions"][0]["topic_id"] = "no-such-topic"


def _wrong_split(topics, questions):
    q = _first_unanswerable(questions)
    q["answerable"] = True
    q["expected_aspect"] = _topic(topics, q["topic_id"])["must_cover"][0]["id"]


def _missing_question(topics, questions):
    questions["questions"].pop()


def _version_mismatch(topics, questions):
    questions["version"] = topics["version"] + 1


@pytest.mark.parametrize(
    ("mutate", "error"),
    [
        pytest.param(
            _set(("t", "topics", 0, "topic"), "EVs"), "at least 5 characters", id="topic-too-short"
        ),
        pytest.param(
            _set(("t", "topics", 0, "topic"), "x" * 201),
            "at most 200 characters",
            id="topic-too-long",
        ),
        pytest.param(
            _set(("t", "topics", 0, "domain"), "sports"),
            "Input should be 'tech'",
            id="unknown-domain",
        ),
        pytest.param(
            _set(("t", "topics", 0, "id"), "Bad Id"), "should match pattern", id="non-slug-id"
        ),
        pytest.param(
            _set(("t", "topics", 0, "notes"), "x"),
            "Extra inputs are not permitted",
            id="unknown-field",
        ),
        pytest.param(_drop_aspect, "at least 4 items", id="three-aspects"),
        pytest.param(_seventh_aspect, "at most 6 items", id="seven-aspects"),
        pytest.param(_duplicate_topic_id, "duplicate topic id", id="duplicate-topic-id"),
        pytest.param(_duplicate_aspect_id, "duplicate aspect id", id="duplicate-aspect-id"),
        pytest.param(_missing_domain, "no topic for domain", id="domain-not-covered"),
        pytest.param(_duplicate_question_id, "duplicate question id", id="duplicate-question-id"),
        pytest.param(
            _answerable_without_aspect, "needs expected_aspect", id="answerable-without-aspect"
        ),
        pytest.param(
            _unanswerable_with_aspect, "must not set expected_aspect", id="unanswerable-with-aspect"
        ),
        pytest.param(_aspect_from_other_topic, "is not an aspect of", id="aspect-from-other-topic"),
        pytest.param(_unknown_topic, "unknown topic", id="unknown-topic"),
        pytest.param(_wrong_split, "4 answerable", id="four-answerable"),
        pytest.param(_missing_question, "has 4 questions", id="four-questions"),
        pytest.param(_version_mismatch, "version mismatch", id="version-mismatch"),
        pytest.param(
            _set(("q", "questions", 0, "question"), "  "),
            "at least 1 character",
            id="blank-question",
        ),
    ],
)
def test_invalid_datasets_are_rejected(raw, mutate, error):
    topics, questions = copy.deepcopy(raw)
    mutate(topics, questions)

    with pytest.raises((ValidationError, ValueError), match=re.escape(error)):
        parse(topics, questions)


def test_build_payloads_shapes_langsmith_examples():
    topics, questions = load()
    topic_payload, question_payload = build_payloads(topics, questions)

    first_topic = topics.topics[0]
    assert topic_payload.name == f"researchpilot-topics-v{topics.version}"
    assert topic_payload.examples[0] == {
        "inputs": {"topic_id": first_topic.id, "topic": first_topic.topic},
        "outputs": {"must_cover": [a.model_dump() for a in first_topic.must_cover]},
        "metadata": {"domain": first_topic.domain.value},
    }

    unanswerable = next(q for q in questions.questions if not q.answerable)
    example = question_payload.examples[questions.questions.index(unanswerable)]
    assert question_payload.name == f"researchpilot-chat-questions-v{questions.version}"
    assert example["inputs"]["question"] == unanswerable.question
    assert example["inputs"]["topic"] == next(
        t.topic for t in topics.topics if t.id == unanswerable.topic_id
    )
    assert example["outputs"] == {"answerable": False, "expected_aspect": None}
    assert len(question_payload.examples) == len(questions.questions)


class FakeClient:
    def __init__(self, existing: set[str]):
        self.existing = set(existing)
        self.calls: list[tuple] = []

    def has_dataset(self, *, dataset_name):
        return dataset_name in self.existing

    def delete_dataset(self, *, dataset_name):
        self.calls.append(("delete", dataset_name))
        self.existing.discard(dataset_name)

    def create_dataset(self, dataset_name, *, description):
        self.calls.append(("create", dataset_name))
        return SimpleNamespace(id=f"id-{dataset_name}")

    def create_examples(self, *, dataset_id, examples):
        self.calls.append(("examples", dataset_id, len(examples)))


@pytest.mark.parametrize(
    ("existing", "replace", "expected_calls"),
    [
        pytest.param(set(), False, ["create", "examples", "create", "examples"], id="fresh"),
        pytest.param({"T"}, False, None, id="exists-without-replace"),
        pytest.param(
            {"T"}, True, ["delete", "create", "examples", "create", "examples"], id="replace"
        ),
    ],
)
def test_upload_creates_and_guards_existing_datasets(existing, replace, expected_calls):
    payloads = build_payloads(*load())
    existing = {payloads[0].name} if existing else set()
    client = FakeClient(existing)

    if expected_calls is None:
        with pytest.raises(SystemExit, match="already exist"):
            upload(client, payloads, replace=replace)
        assert client.calls == []
        return

    upload(client, payloads, replace=replace)
    assert [c[0] for c in client.calls] == expected_calls
    created = [c for c in client.calls if c[0] == "examples"]
    assert [c[2] for c in created] == [len(p.examples) for p in payloads]
