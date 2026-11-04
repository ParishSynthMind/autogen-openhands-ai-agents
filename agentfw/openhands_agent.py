"""The same competitor-brief task as one OpenHands agent (OpenHands Software Agent SDK 1.x) on Claude.

OpenHands is a single-agent framework, so the planner/researcher/reviewer roles go into one prompt.
What is OpenHands-native here:

- Three custom tools (ToolDefinition + Action + Observation): fetch_page and calculate are marked
  read-only; save_brief is the only write, and it only writes name.md inside one output folder.
- No terminal, no file editor, no browser: the agent gets exactly these tools plus OpenHands'
  built-in finish/think.
- Human sign-off with OpenHands' own confirmation mode: a small security analyzer rates save_brief
  HIGH risk and everything else LOW, and ConfirmRisky(HIGH) pauses the run before any write.
  The run state is persisted to disk, so the approval can come later from a different process.
- Hard limits: max_iteration_per_run, OpenHands' max_budget_per_run (dollars), our ToolBox
  tool-call limit, and a per-call output-token cap.
"""
from __future__ import annotations

import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Self

from openhands.sdk import LLM, Action, Agent, Observation, Tool, ToolDefinition, register_tool
from openhands.sdk.event import ActionEvent
from openhands.sdk.security.analyzer import SecurityAnalyzerBase
from openhands.sdk.security.confirmation_policy import ConfirmRisky
from openhands.sdk.security.risk import SecurityRisk
from openhands.sdk.tool import ToolAnnotations, ToolExecutor
from pydantic import Field, SecretStr

from . import config, guards
from .prompts import SECURITY, SOLO
from .toolbox import CALC_DESCRIPTION, FETCH_DESCRIPTION, ToolBox

if TYPE_CHECKING:
    from openhands.sdk.conversation.state import ConversationState

WRITE_TOOLS = {"save_brief"}

PERSONA = SOLO + (
    "\nDo the self-review BEFORE saving. When the final brief is ready, call save_brief once with the whole "
    "brief (live run 1 saved first and revised after, which cost a second approval). A human must approve "
    "the save; if they reject it, stop and report their note. Then call finish. You have no terminal, "
    "no file editor and no browser, only the tools listed. " + SECURITY
)


# --------------------------------------------------------------------------- actions / observations

class FetchPageAction(Action):
    url: str = Field(description="One URL from the allowed list.")


class CalculateAction(Action):
    expression: str = Field(description="Plain arithmetic, e.g. '(4.80 - 4.20) / 4.20 * 100'.")


class SaveBriefAction(Action):
    filename: str = Field(description="Plain file name ending in .md, e.g. 'harbour-lane-competitor-brief.md'.")
    content: str = Field(description="The full Markdown brief.")


class TextObservation(Observation):
    pass


# --------------------------------------------------------------------------- executors

class _FetchExec(ToolExecutor):
    def __init__(self, box: ToolBox):
        self.box = box

    def __call__(self, action: FetchPageAction, conversation=None) -> TextObservation:
        out = self.box.fetch_page(action.url)
        return TextObservation.from_text(text=out, is_error=out.startswith(("FETCH FAILED", "REFUSED")))


class _CalcExec(ToolExecutor):
    def __init__(self, box: ToolBox):
        self.box = box

    def __call__(self, action: CalculateAction, conversation=None) -> TextObservation:
        out = self.box.calculate(action.expression)
        return TextObservation.from_text(text=out, is_error=out.startswith(("ERROR", "REFUSED")))


class _SaveExec(ToolExecutor):
    """Only ever runs after the human approved this exact action (confirmation mode)."""

    def __init__(self, out_dir: Path, saved: list):
        self.out_dir = out_dir
        self.saved = saved

    def __call__(self, action: SaveBriefAction, conversation=None) -> TextObservation:
        problems = guards.deterministic_review(action.content)
        if problems:
            return TextObservation.from_text(text="NOT SAVED, fix first: " + "; ".join(problems), is_error=True)
        try:
            path = guards.save_brief(action.filename, action.content.rstrip() + "\n", self.out_dir)
        except ValueError as e:
            return TextObservation.from_text(text=f"NOT SAVED: {e}", is_error=True)
        self.saved.append(str(path))
        return TextObservation.from_text(text=f"Saved {path.name}.")


# --------------------------------------------------------------------------- tool definitions

def _ro(title: str) -> ToolAnnotations:
    return ToolAnnotations(title=title, readOnlyHint=True, destructiveHint=False, idempotentHint=True,
                           openWorldHint=False)


class FetchPageTool(ToolDefinition[FetchPageAction, TextObservation]):
    @classmethod
    def create(cls, conv_state: ConversationState | None = None, **params) -> Sequence[Self]:
        raise NotImplementedError("registered as an instance, see make_tools()")


class CalculateTool(ToolDefinition[CalculateAction, TextObservation]):
    @classmethod
    def create(cls, conv_state: ConversationState | None = None, **params) -> Sequence[Self]:
        raise NotImplementedError("registered as an instance, see make_tools()")


class SaveBriefTool(ToolDefinition[SaveBriefAction, TextObservation]):
    @classmethod
    def create(cls, conv_state: ConversationState | None = None, **params) -> Sequence[Self]:
        raise NotImplementedError("registered as an instance, see make_tools()")


def make_tools(box: ToolBox, out_dir: Path, saved: list) -> list[Tool]:
    """Register this run's tool instances (bound to its ToolBox) and return the specs for the Agent."""
    register_tool("fetch_page", FetchPageTool(description=FETCH_DESCRIPTION, action_type=FetchPageAction,
                                              observation_type=TextObservation, executor=_FetchExec(box),
                                              annotations=_ro("Fetch an allowed page")))
    register_tool("calculate", CalculateTool(description=CALC_DESCRIPTION, action_type=CalculateAction,
                                             observation_type=TextObservation, executor=_CalcExec(box),
                                             annotations=_ro("Calculator")))
    register_tool("save_brief", SaveBriefTool(
        description="Save the final brief as a Markdown file. Needs a human's approval before it runs.",
        action_type=SaveBriefAction, observation_type=TextObservation, executor=_SaveExec(out_dir, saved),
        annotations=ToolAnnotations(title="Save brief", readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=False, openWorldHint=False)))
    return [Tool(name="fetch_page"), Tool(name="calculate"), Tool(name="save_brief")]


# --------------------------------------------------------------------------- the human gate

class WriteNeedsHuman(SecurityAnalyzerBase):
    """Rates by tool name, not by what the model claims: writes are HIGH, everything else LOW."""

    def security_risk(self, action: ActionEvent) -> SecurityRisk:
        return SecurityRisk.HIGH if action.tool_name in WRITE_TOOLS else SecurityRisk.LOW


def confirmation_policy() -> ConfirmRisky:
    return ConfirmRisky(threshold=SecurityRisk.HIGH, confirm_unknown=True)


# --------------------------------------------------------------------------- build

def claude_llm(api_key: str, limits: config.Limits, model: str = config.MODEL) -> LLM:
    return LLM(model=f"anthropic/{model}", api_key=SecretStr(api_key), usage_id="agent",
               max_output_tokens=limits.max_output_tokens, num_retries=2, timeout=120,
               input_cost_per_token=config.PRICE_INPUT / 1e6, output_cost_per_token=config.PRICE_OUTPUT / 1e6)


def build_agent(llm: LLM, box: ToolBox, out_dir: Path, saved: list) -> Agent:
    return Agent(llm=llm, tools=make_tools(box, out_dir, saved), include_default_tools=["FinishTool", "ThinkTool"],
                 persona=PERSONA)


def conversation_id(tag: str) -> uuid.UUID:
    """Stable id per tag, so a second process can find the paused run."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"agentfw-openhands/{tag}")


def usage_from_metrics(metrics, max_usd: float = 0.0) -> dict:
    """Our own dollar figure from OpenHands' token counts (prompt_tokens includes cache reads/writes)."""
    u = metrics.accumulated_token_usage
    b = guards.Budget(max_usd=max_usd)
    if u is not None:
        cached = u.cache_read_tokens + u.cache_write_tokens
        b.add(input_tokens=max(0, u.prompt_tokens - cached), output_tokens=u.completion_tokens,
              cache_read=u.cache_read_tokens, cache_write=u.cache_write_tokens)
    d = b.as_dict()
    d.pop("calls")
    d["calls"] = len(metrics.token_usages)
    d["openhands_accumulated_cost"] = round(metrics.accumulated_cost, 5)
    return d
