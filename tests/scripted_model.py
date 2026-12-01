"""Deterministic model responses for exercising the real agent graph."""

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field


class ScriptedModel(BaseChatModel):
    """Consume exact responses and fail if the framework calls unexpectedly."""

    responses: list[AIMessage]
    seen_messages: list[list] = Field(default_factory=list)
    tool_names: set[str] = Field(default_factory=set)

    @property
    def _llm_type(self):
        return "offline-framework-contract"

    def bind_tools(self, tools, **kwargs):
        self.tool_names.update(tool.name for tool in tools)
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen_messages.append(list(messages))
        if not self.responses:
            raise AssertionError("Unexpected extra model invocation")
        return ChatResult(generations=[ChatGeneration(message=self.responses.pop(0))])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages, stop, run_manager, **kwargs)


def call(name, args, call_id="contract-call"):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])
