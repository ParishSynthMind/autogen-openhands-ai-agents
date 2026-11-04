"""AutoGen test double: a scripted model client that answers by role."""
from __future__ import annotations

import json

from autogen_core import FunctionCall
from autogen_core.models import ChatCompletionClient, CreateResult, ModelInfo, RequestUsage, SystemMessage


def calls(*pairs) -> list[FunctionCall]:
    return [FunctionCall(id=f"c{i}-{name}", name=name, arguments=json.dumps(args)) for i, (name, args) in enumerate(pairs)]


class ScriptedClient(ChatCompletionClient):
    """Answers by role (read from the system prompt). Each role has a queue of replies:
    a str (text) or a list of FunctionCall (tool calls). The last reply repeats when the queue runs dry."""

    def __init__(self, scripts: dict, usage=(1000, 200)):
        self.scripts = {k: list(v) for k, v in scripts.items()}
        self.usage = usage
        self.calls: list[str] = []

    @staticmethod
    def role_of(messages) -> str:
        for m in messages:
            if isinstance(m, SystemMessage):
                for role in ("planner", "researcher", "reviewer"):
                    if m.content.startswith(f"You are the {role}"):
                        return role
        return "unknown"

    async def create(self, messages, **kw) -> CreateResult:
        role = self.role_of(messages)
        self.calls.append(role)
        q = self.scripts.get(role) or ["(no script)"]
        reply = q.pop(0) if len(q) > 1 else q[0]
        usage = RequestUsage(prompt_tokens=self.usage[0], completion_tokens=self.usage[1])
        if isinstance(reply, list):
            return CreateResult(finish_reason="function_calls", content=reply, usage=usage, cached=False)
        return CreateResult(finish_reason="stop", content=reply, usage=usage, cached=False)

    def create_stream(self, messages, **kw):
        raise NotImplementedError

    async def close(self):
        pass

    def actual_usage(self):
        return RequestUsage(0, 0)

    def total_usage(self):
        return RequestUsage(0, 0)

    def count_tokens(self, messages, *, tools=()):
        return 0

    def remaining_tokens(self, messages, *, tools=()):
        return 100000

    @property
    def capabilities(self):
        return {"vision": False, "function_calling": True, "json_output": False}

    @property
    def model_info(self):
        return ModelInfo(vision=False, function_calling=True, json_output=False, family="unknown",
                         structured_output=False)
