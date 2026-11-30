"""A scripted fake LLM for the analysis graph tests (RP-36).

The fake answers with a tool call, so LangChain's real `with_structured_output` parsing (and its
real validation failures, e.g. a sentiment label outside the allowed set) runs on the output.
Each schema gets a `reply(prompt_text)` that returns the tool-call args or an exception to raise,
so answers can depend on the prompt (parallel `Send` branches call in any order).
"""

from collections.abc import Callable, Sequence
from typing import Any

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.agents.analysis import graph

Reply = Callable[[str], Any]


class ScriptedLLM(BaseChatModel):
    reply: Any
    tool: str
    tier: str
    calls: Any  # shared list of (schema name, tier, human message); Any so pydantic keeps it

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> "ScriptedLLM":
        return self

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        text = str(messages[-1].content)
        self.calls.append((self.tool, self.tier, text))
        out = self.reply(text)
        if isinstance(out, BaseException):
            raise out
        message = AIMessage(content="", tool_calls=[{"name": self.tool, "args": out, "id": "c1"}])
        return ChatResult(generations=[ChatGeneration(message=message)])


def install(
    monkeypatch: pytest.MonkeyPatch, replies: dict[type, Reply]
) -> list[tuple[str, str, str]]:
    """Patch the graph's `get_llm`; returns the shared list of calls made."""
    calls: list[tuple[str, str, str]] = []

    def get_llm(tier: str, *, schema: type) -> Any:
        fake = ScriptedLLM(reply=replies[schema], tool=schema.__name__, tier=tier, calls=calls)
        return fake.with_structured_output(schema)

    monkeypatch.setattr(graph, "get_llm", get_llm)
    return calls


def sequence(*answers: Any) -> Reply:
    """A reply that gives `answers` in order, whatever the prompt."""
    it = iter(answers)
    return lambda _text: next(it)
