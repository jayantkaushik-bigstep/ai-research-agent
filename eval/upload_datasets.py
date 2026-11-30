"""Validate the evaluation datasets and push them to LangSmith.

    uv run python upload_datasets.py              # create both datasets
    uv run python upload_datasets.py --dry-run    # validate and print counts only
    uv run python upload_datasets.py --replace    # delete and recreate existing datasets

Needs LANGSMITH_API_KEY in the environment (except for --dry-run). Dataset names carry the
`version` from the YAML files, so a content change gets a new dataset instead of silently
altering one that past experiments ran against.
"""

import argparse
import sys
from dataclasses import dataclass
from typing import Any, Protocol

from dataset_schema import ChatQuestionSet, TopicSet, load

NAME_PREFIX = "researchpilot"


@dataclass(frozen=True)
class DatasetPayload:
    name: str
    description: str
    examples: list[dict[str, Any]]


class DatasetClient(Protocol):
    def has_dataset(self, *, dataset_name: str) -> bool: ...
    def delete_dataset(self, *, dataset_name: str) -> None: ...
    def create_dataset(self, dataset_name: str, *, description: str) -> Any: ...
    def create_examples(self, *, dataset_id: Any, examples: list[dict[str, Any]]) -> Any: ...


def build_payloads(topics: TopicSet, questions: ChatQuestionSet) -> list[DatasetPayload]:
    topic_text = {t.id: t.topic for t in topics.topics}
    return [
        DatasetPayload(
            name=f"{NAME_PREFIX}-topics-v{topics.version}",
            description="ResearchPilot report-generation topics with must_cover aspects (T44).",
            examples=[
                {
                    "inputs": {"topic_id": t.id, "topic": t.topic},
                    "outputs": {"must_cover": [a.model_dump() for a in t.must_cover]},
                    "metadata": {"domain": t.domain.value},
                }
                for t in topics.topics
            ],
        ),
        DatasetPayload(
            name=f"{NAME_PREFIX}-chat-questions-v{questions.version}",
            description="ResearchPilot chatbot questions, answerable and unanswerable (T44).",
            examples=[
                {
                    "inputs": {
                        "topic_id": q.topic_id,
                        "topic": topic_text[q.topic_id],
                        "question": q.question,
                    },
                    "outputs": {
                        "answerable": q.answerable,
                        "expected_aspect": q.expected_aspect,
                    },
                    "metadata": {"question_id": q.id},
                }
                for q in questions.questions
            ],
        ),
    ]


def upload(client: DatasetClient, payloads: list[DatasetPayload], *, replace: bool) -> None:
    existing = [p.name for p in payloads if client.has_dataset(dataset_name=p.name)]
    if existing and not replace:
        raise SystemExit(
            f"dataset(s) already exist: {', '.join(existing)}. "
            "Bump `version` in the YAML files, or pass --replace to recreate them."
        )
    for p in payloads:
        if p.name in existing:
            client.delete_dataset(dataset_name=p.name)
        dataset = client.create_dataset(p.name, description=p.description)
        client.create_examples(dataset_id=dataset.id, examples=p.examples)
        print(f"uploaded {p.name}: {len(p.examples)} examples")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="validate and print counts only")
    parser.add_argument("--replace", action="store_true", help="recreate existing datasets")
    args = parser.parse_args(argv)

    payloads = build_payloads(*load())
    if args.dry_run:
        for p in payloads:
            print(f"{p.name}: {len(p.examples)} examples (dry run, nothing uploaded)")
        return 0

    from langsmith import Client

    upload(Client(), payloads, replace=args.replace)
    return 0


if __name__ == "__main__":
    sys.exit(main())
