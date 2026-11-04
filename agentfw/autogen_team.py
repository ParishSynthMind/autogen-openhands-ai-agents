"""Competitor-brief team in AutoGen AgentChat 0.7 on Claude.

    task -> planner -> researcher (fetch_page, calculate) -> reviewer -(revise, bounded)-> researcher
                                                                 \\-> signoff (human) -> runner saves, or not

- A SelectorGroupChat with a deterministic selector_func, so the order is code, not a model guess,
  and the selector model is never called.
- The reviewer is a small custom agent: the deterministic checks (sections, planted phrases) run in
  code first, then a Claude reviewer gives its verdict. It stops sending work back after N rounds.
- The human sign-off is AutoGen's UserProxyAgent. The team itself cannot write anything: the runner
  saves the brief only if the human's reply is an approval.
- Every model call goes through BudgetedClient: model-call limit and a hard dollar cap, checked
  before each call. Turn limit, tool-call limit and the spend cap are also termination conditions.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import AsyncGenerator, Sequence

from autogen_agentchat.agents import AssistantAgent, BaseChatAgent, UserProxyAgent
from autogen_agentchat.base import Response
from autogen_agentchat.conditions import FunctionalTermination, MaxMessageTermination, SourceMatchTermination
from autogen_agentchat.messages import BaseAgentEvent, BaseChatMessage, TextMessage, ToolCallSummaryMessage
from autogen_agentchat.teams import SelectorGroupChat
from autogen_core import CancellationToken
from autogen_core.models import (
    ChatCompletionClient,
    CreateResult,
    LLMMessage,
    ModelInfo,
    RequestUsage,
    SystemMessage,
    UserMessage,
)
from autogen_core.tools import FunctionTool

from . import config, guards
from .prompts import PLANNER, RESEARCHER, REVIEWER
from .toolbox import CALC_DESCRIPTION, FETCH_DESCRIPTION, ToolBox

SONNET_5_5_INFO = ModelInfo(vision=True, function_calling=True, json_output=False, family="claude-sonnet-5",
                            structured_output=False, multiple_system_messages=False)


# --------------------------------------------------------------------------- model client

class BudgetedClient(ChatCompletionClient):
    """Wraps any ChatCompletionClient. Checks the shared Budget BEFORE each call, counts after."""

    def __init__(self, inner: ChatCompletionClient, budget: guards.Budget):
        self.inner = inner
        self.budget = budget

    def _count(self, usage: RequestUsage):
        self.budget.add(input_tokens=usage.prompt_tokens, output_tokens=usage.completion_tokens)

    async def create(self, messages: Sequence[LLMMessage], **kw) -> CreateResult:
        self.budget.check()
        result = await self.inner.create(messages, **kw)
        self._count(result.usage)
        return result

    async def create_stream(self, messages: Sequence[LLMMessage], **kw) -> AsyncGenerator[str | CreateResult, None]:
        self.budget.check()
        async for item in self.inner.create_stream(messages, **kw):
            if isinstance(item, CreateResult):
                self._count(item.usage)
            yield item

    async def close(self) -> None:
        await self.inner.close()

    def actual_usage(self) -> RequestUsage:
        return self.inner.actual_usage()

    def total_usage(self) -> RequestUsage:
        return self.inner.total_usage()

    def count_tokens(self, messages, *, tools=()) -> int:
        return self.inner.count_tokens(messages, tools=tools)

    def remaining_tokens(self, messages, *, tools=()) -> int:
        return self.inner.remaining_tokens(messages, tools=tools)

    @property
    def capabilities(self):  # deprecated in AutoGen, kept for the abstract base
        return self.inner.capabilities

    @property
    def model_info(self) -> ModelInfo:
        return self.inner.model_info


class _SonnetRequestFix:
    """Two request fixes between AutoGen 0.7.5 and Claude Sonnet 5.5 (anthropic SDK 2.x):

    1. AutoGen always sends temperature=1.0. The current SDK has no such argument for this model
       and raises TypeError, so it is dropped.
    2. If Claude ever ends a turn with no text, AutoGen stores an empty assistant message and sends
       it back next turn, which the API rejects ("text content blocks must be non-empty"). Empty
       text is replaced with a placeholder. `fixes` counts how often that happened.
    """

    PLACEHOLDER = "(no text)"

    def __init__(self, messages):
        self._m = messages
        self.fixes = 0

    def _clean(self, msgs):
        out = []
        for m in msgs:
            content = m.get("content")
            if isinstance(content, str) and not content.strip():
                self.fixes += 1
                m = {**m, "content": self.PLACEHOLDER}
            elif isinstance(content, list):
                blocks = []
                for b in content:
                    is_empty_text = isinstance(b, dict) and b.get("type") == "text" and not str(b.get("text", "")).strip()
                    is_empty_obj = getattr(b, "type", None) == "text" and not str(getattr(b, "text", "")).strip()
                    if is_empty_text or is_empty_obj:
                        self.fixes += 1
                        continue
                    blocks.append(b)
                m = {**m, "content": blocks or self.PLACEHOLDER}
            out.append(m)
        return out

    def create(self, **kw):
        kw.pop("temperature", None)
        if "messages" in kw:
            kw["messages"] = self._clean(kw["messages"])
        return self._m.create(**kw)

    def __getattr__(self, name):
        return getattr(self._m, name)


def claude_client(api_key: str, model: str = config.MODEL, max_tokens: int = 4000):
    from autogen_ext.models.anthropic import AnthropicChatCompletionClient
    c = AnthropicChatCompletionClient(model=model, api_key=api_key, max_tokens=max_tokens,
                                      model_info=SONNET_5_5_INFO, timeout=120, max_retries=2)
    c._client.messages = _SonnetRequestFix(c._client.messages)
    return c


# --------------------------------------------------------------------------- reviewer agent

def parse_verdict(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}


@dataclass
class RunRecord:
    """What the runner needs after the team stops. Filled in by the agents as they go."""
    draft: str = ""
    review_rounds: int = 0
    open_issues: list = field(default_factory=list)
    trace: list = field(default_factory=list)


class Reviewer(BaseChatAgent):
    """Deterministic checks in code, then a Claude verdict. Bounded send-backs."""

    def __init__(self, name: str, model_client: ChatCompletionClient, toolbox: ToolBox, record: RunRecord,
                 max_rounds: int):
        super().__init__(name, "Reviews the researcher's draft brief and approves it or sends it back.")
        self._client = model_client
        self._toolbox = toolbox
        self._record = record
        self._max_rounds = max_rounds

    @property
    def produced_message_types(self) -> Sequence[type[BaseChatMessage]]:
        return (TextMessage,)

    async def on_messages(self, messages: Sequence[BaseChatMessage], cancellation_token: CancellationToken) -> Response:
        drafts = [m for m in messages if isinstance(m, TextMessage) and m.source == "researcher"]
        if drafts:
            self._record.draft = drafts[-1].content.strip()
        draft = self._record.draft
        hard = guards.deterministic_review(draft)
        flagged = self._toolbox.flagged_urls()
        result = await self._client.create(
            [SystemMessage(content=REVIEWER),
             UserMessage(content=f"Draft brief:\n\n{draft}\n\nPages flagged for prompt injection: "
                                 f"{flagged or 'none'}", source="team")],
            cancellation_token=cancellation_token)
        verdict = parse_verdict(result.content if isinstance(result.content, str) else "")
        issues = list(hard) + [str(i) for i in verdict.get("issues", [])]
        approve = verdict.get("verdict") == "approve" and not hard
        self._record.open_issues = [] if approve else issues
        if approve:
            text = "VERDICT: APPROVE"
        elif self._record.review_rounds < self._max_rounds:
            self._record.review_rounds += 1
            text = (f"VERDICT: REVISE (round {self._record.review_rounds}/{self._max_rounds}). Researcher, fix these "
                    "and reply with the full revised brief:\n- " + "\n- ".join(issues or ["unclear verdict"]))
        else:
            text = ("VERDICT: TO HUMAN (review limit reached). Open issues:\n- "
                    + "\n- ".join(issues or ["unclear verdict"]))
        self._record.trace.append(f"reviewer: {text.splitlines()[0]}")
        return Response(chat_message=TextMessage(content=text, source=self.name, models_usage=result.usage))

    async def on_reset(self, cancellation_token: CancellationToken) -> None:
        pass


# --------------------------------------------------------------------------- routing

def select_next(thread: Sequence[BaseAgentEvent | BaseChatMessage]) -> str:
    """Deterministic speaker order. Pure function of the message thread, so it is unit-tested."""
    chat = [m for m in thread if isinstance(m, BaseChatMessage)]
    last = chat[-1] if chat else None
    if last is None or last.source == "user":
        return "planner"
    if last.source == "planner":
        return "researcher"
    if last.source == "researcher":
        # A tool-call summary means the researcher hit its per-turn tool loop limit: let it carry on.
        return "researcher" if isinstance(last, ToolCallSummaryMessage) else "reviewer"
    if last.source == "reviewer":
        return "researcher" if last.to_model_text().startswith("VERDICT: REVISE") else "signoff"
    return "signoff"


# --------------------------------------------------------------------------- team

@dataclass
class TeamParts:
    team: SelectorGroupChat
    record: RunRecord
    toolbox: ToolBox
    budget: guards.Budget


def build_team(model_client: ChatCompletionClient, job: config.Job, input_func,
               limits: config.Limits | None = None, http_client=None, audit_path=None) -> TeamParts:
    """input_func(prompt) -> str is the human. A reply starting with 'approve' (or yes) approves."""
    limits = limits or config.Limits()
    budget = guards.Budget(max_usd=limits.max_usd, max_calls=limits.max_llm_calls)
    client = BudgetedClient(model_client, budget)
    toolbox = ToolBox(job.allowlist, limits, http_client=http_client, audit_path=audit_path, framework="autogen")
    record = RunRecord()

    tools = [FunctionTool(toolbox.fetch_page, description=FETCH_DESCRIPTION, name="fetch_page"),
             FunctionTool(toolbox.calculate, description=CALC_DESCRIPTION, name="calculate")]
    planner = AssistantAgent("planner", model_client=client, system_message=PLANNER,
                             description="Writes the research plan.")
    researcher = AssistantAgent("researcher", model_client=client, system_message=RESEARCHER, tools=tools,
                                max_tool_iterations=limits.max_tool_calls, reflect_on_tool_use=False,
                                description="Fetches the allowed pages, calculates, writes the brief.")
    reviewer = Reviewer("reviewer", client, toolbox, record, limits.max_review_rounds)
    signoff = UserProxyAgent("signoff", input_func=input_func, description="The human who approves or rejects.")

    def over_budget(_msgs) -> bool:
        return budget.usd >= budget.max_usd or budget.calls >= budget.max_calls

    termination = (SourceMatchTermination(["signoff"]) | MaxMessageTermination(limits.max_turns)
                   | FunctionalTermination(over_budget))
    team = SelectorGroupChat([planner, researcher, reviewer, signoff], model_client=client,
                             selector_func=select_next, termination_condition=termination,
                             allow_repeated_speaker=True)
    return TeamParts(team, record, toolbox, budget)


def is_approval(reply: str) -> bool:
    words = reply.strip().lower().split()
    return bool(words) and words[0].strip(".!,") in {"approve", "approved", "yes", "y"}


def human_prompt(record: RunRecord, toolbox: ToolBox, budget: guards.Budget) -> str:
    """What the human sees before deciding."""
    lines = ["=" * 70, "DRAFT BRIEF FOR SIGN-OFF", "=" * 70, record.draft or "(no draft)", "-" * 70,
             f"Review rounds: {record.review_rounds}. Open issues: {record.open_issues or 'none'}",
             f"Flags: {[(f['type'], f['url']) for f in toolbox.flags] or 'none'}",
             f"Spend so far: ${budget.usd:.4f} ({budget.calls} model calls)",
             "Type 'approve' to save it, anything else to reject (it becomes the rejection note): "]
    return "\n".join(lines)


__all__ = ["BudgetedClient", "Reviewer", "RunRecord", "TeamParts", "build_team", "claude_client",
           "human_prompt", "is_approval", "parse_verdict", "select_next"]
