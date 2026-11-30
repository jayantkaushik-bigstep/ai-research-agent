"""plan_outline node (RP-10).

Cases: an over-long answer (12 sections, 6 subtopics, 5 queries) is clamped to 8/4/3 in order,
with unique ids assigned by the node, the strong tier and the topic passed as delimited data;
a malformed answer (wrong shape, no tool call, too few sections) is retried once, then raises
`PlanningError`; a malformed answer followed by a good one succeeds; a topic outside 5-200
characters raises before any LLM call.

The fake chat model answers with tool calls, so LangChain's real `with_structured_output`
parsing (and its real failure modes) runs on the output.
"""

from collections.abc import Sequence
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage

from app.agents.research.nodes import plan
from app.agents.research.nodes.plan import PlanningError, plan_outline
from app.agents.research.state import Outline


class ToolCallingFake(GenericFakeChatModel):
    """Replays scripted AI messages and records the prompts it received."""

    prompts: list[list[BaseMessage]] = []

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> "ToolCallingFake":
        return self

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> Any:
        self.prompts.append(messages)
        return super()._generate(messages, *args, **kwargs)


def _section(i: int, subtopics: int = 3, queries: int = 2) -> dict[str, Any]:
    return {
        "id": "same",  # the LLM may invent ids; the node must replace them
        "title": f"Section {i}",
        "subtopics": [f"sub {i}.{j}" for j in range(subtopics)],
        "queries": [f"query {i}.{j}" for j in range(queries)],
    }


def _answer(args: Any) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": "Outline", "args": args, "id": "call_1"}])


@pytest.fixture
def llm(monkeypatch: pytest.MonkeyPatch):
    """Install a fake strong LLM answering with the given messages; returns the fake."""

    def install(*messages: AIMessage) -> ToolCallingFake:
        fake = ToolCallingFake(messages=iter(messages), prompts=[])

        def get_llm(tier: str, *, schema: type) -> Any:
            assert (tier, schema) == ("strong", Outline)
            return fake.with_structured_output(schema)

        monkeypatch.setattr(plan, "get_llm", get_llm)
        return fake

    return install


async def test_over_long_answer_is_clamped(llm) -> None:
    sections = [_section(i, subtopics=6, queries=5) for i in range(12)]
    sections[0]["subtopics"][0] = "  "  # blank entries are dropped before clamping
    fake = llm(_answer({"sections": sections}))

    outline = (await plan_outline({"report_id": "r1", "topic": "  Solid-state batteries "}))[
        "outline"
    ]

    assert [s.title for s in outline.sections] == [f"Section {i}" for i in range(8)]
    assert outline.sections[0].subtopics == ["sub 0.1", "sub 0.2", "sub 0.3", "sub 0.4"]
    assert all(len(s.subtopics) == 4 and len(s.queries) == 3 for s in outline.sections)
    assert len({s.id for s in outline.sections}) == 8
    assert "same" not in {s.id for s in outline.sections}
    assert fake.prompts[0][-1].content == "<topic>Solid-state batteries</topic>"


@pytest.mark.parametrize(
    "bad",
    [
        _answer({"sections": "not a list"}),  # wrong shape → pydantic ValidationError
        AIMessage(content="Here is an outline: ..."),  # no tool call → parsed as None
        _answer({"sections": [_section(i) for i in range(3)]}),  # fewer than 4 sections
        _answer({"sections": [_section(i, subtopics=1) for i in range(4)]}),  # 1 subtopic
    ],
    ids=["wrong-shape", "no-tool-call", "too-few-sections", "too-few-subtopics"],
)
async def test_malformed_twice_raises_after_one_retry(llm, bad: AIMessage) -> None:
    fake = llm(bad, bad)

    with pytest.raises(PlanningError, match="malformed"):
        await plan_outline({"report_id": "r1", "topic": "Solid-state batteries"})

    assert len(fake.prompts) == 2


async def test_malformed_then_valid_succeeds_on_retry(llm) -> None:
    fake = llm(
        _answer({"sections": "not a list"}), _answer({"sections": [_section(i) for i in range(5)]})
    )

    outline = (await plan_outline({"topic": "Solid-state batteries"}))["outline"]

    assert len(outline.sections) == 5
    assert len(fake.prompts) == 2


@pytest.mark.parametrize("topic", ["abcd", "  abcd   ", "x" * 201])
async def test_bad_topic_length_rejected_before_llm_call(llm, topic: str) -> None:
    fake = llm()

    with pytest.raises(PlanningError, match="5-200 characters"):
        await plan_outline({"topic": topic})

    assert fake.prompts == []
