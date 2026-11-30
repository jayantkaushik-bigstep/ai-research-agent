"""Schema and cross-file checks for the evaluation datasets in eval/datasets/."""

from collections import Counter
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

DATASETS_DIR = Path(__file__).parent / "datasets"
TOPICS_FILE = DATASETS_DIR / "topics.yaml"
CHAT_QUESTIONS_FILE = DATASETS_DIR / "chat_questions.yaml"

TOPIC_COUNT = 15
QUESTIONS_PER_TOPIC = 5
ANSWERABLE_PER_TOPIC = 3

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Domain(StrEnum):
    TECH = "tech"
    POLICY = "policy"
    HEALTH = "health"
    FINANCE = "finance"
    SCIENCE = "science"
    INDIA = "india"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Aspect(_Strict):
    id: Slug
    description: Text


class Topic(_Strict):
    id: Slug
    domain: Domain
    # Same 5-200 character limit the app enforces on a report topic.
    topic: Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=200)]
    must_cover: list[Aspect] = Field(min_length=4, max_length=6)

    @model_validator(mode="after")
    def _unique_aspect_ids(self) -> "Topic":
        _reject_duplicates([a.id for a in self.must_cover], f"aspect id in topic {self.id!r}")
        return self


class TopicSet(_Strict):
    version: int = Field(ge=1)
    topics: list[Topic] = Field(min_length=TOPIC_COUNT, max_length=TOPIC_COUNT)

    @model_validator(mode="after")
    def _check(self) -> "TopicSet":
        _reject_duplicates([t.id for t in self.topics], "topic id")
        missing = set(Domain) - {t.domain for t in self.topics}
        if missing:
            raise ValueError(f"no topic for domain(s): {sorted(missing)}")
        return self


class ChatQuestion(_Strict):
    id: Slug
    topic_id: Slug
    question: Text
    answerable: bool
    # The must_cover aspect whose report section should answer the question.
    expected_aspect: Slug | None = None

    @model_validator(mode="after")
    def _aspect_matches_answerable(self) -> "ChatQuestion":
        if self.answerable and self.expected_aspect is None:
            raise ValueError(f"answerable question {self.id!r} needs expected_aspect")
        if not self.answerable and self.expected_aspect is not None:
            raise ValueError(f"unanswerable question {self.id!r} must not set expected_aspect")
        return self


class ChatQuestionSet(_Strict):
    version: int = Field(ge=1)
    questions: list[ChatQuestion]

    @model_validator(mode="after")
    def _unique_ids(self) -> "ChatQuestionSet":
        _reject_duplicates([q.id for q in self.questions], "question id")
        return self


def check_questions_against_topics(topics: TopicSet, questions: ChatQuestionSet) -> None:
    """Raise ValueError if the question set doesn't line up with the topic set."""
    if topics.version != questions.version:
        raise ValueError(
            f"version mismatch: topics v{topics.version}, questions v{questions.version}"
        )
    aspects = {t.id: {a.id for a in t.must_cover} for t in topics.topics}
    by_topic: dict[str, list[ChatQuestion]] = {t: [] for t in aspects}
    for q in questions.questions:
        if q.topic_id not in aspects:
            raise ValueError(f"question {q.id!r} refers to unknown topic {q.topic_id!r}")
        if q.expected_aspect is not None and q.expected_aspect not in aspects[q.topic_id]:
            raise ValueError(
                f"question {q.id!r}: {q.expected_aspect!r} is not an aspect of {q.topic_id!r}"
            )
        by_topic[q.topic_id].append(q)
    for topic_id, qs in by_topic.items():
        answerable = sum(q.answerable for q in qs)
        if len(qs) != QUESTIONS_PER_TOPIC or answerable != ANSWERABLE_PER_TOPIC:
            raise ValueError(
                f"topic {topic_id!r} has {len(qs)} questions ({answerable} answerable); "
                f"expected {QUESTIONS_PER_TOPIC} ({ANSWERABLE_PER_TOPIC} answerable)"
            )


def parse(topics_data: object, questions_data: object) -> tuple[TopicSet, ChatQuestionSet]:
    topics = TopicSet.model_validate(topics_data)
    questions = ChatQuestionSet.model_validate(questions_data)
    check_questions_against_topics(topics, questions)
    return topics, questions


def load(
    topics_file: Path = TOPICS_FILE, questions_file: Path = CHAT_QUESTIONS_FILE
) -> tuple[TopicSet, ChatQuestionSet]:
    return parse(
        yaml.safe_load(topics_file.read_text(encoding="utf-8")),
        yaml.safe_load(questions_file.read_text(encoding="utf-8")),
    )


def _reject_duplicates(ids: list[str], what: str) -> None:
    dupes = sorted(i for i, n in Counter(ids).items() if n > 1)
    if dupes:
        raise ValueError(f"duplicate {what}: {dupes}")
