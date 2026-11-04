"""Run the AutoGen team against the local sample site.

  python -m agentfw.run_autogen --tag demo1              # asks you at the terminal before saving
  python -m agentfw.run_autogen --tag demo2 --approve    # non-interactive sign-off (for recorded runs)
  python -m agentfw.run_autogen --tag demo3 --reject "too long"
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import time
from pathlib import Path

from autogen_agentchat.base import TaskResult
from autogen_agentchat.messages import BaseChatMessage

from . import config, guards, sample_site
from .autogen_team import build_team, claude_client, human_prompt, is_approval
from .keys import anthropic_key

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / "runs"
SITE_PORT = 8765


def brief_name(business: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "-", business.lower()).strip("-") + "-competitor-brief.md"


async def run(tag: str, decision: str | None, model_client=None, limits: config.Limits | None = None,
              base: str | None = None, http_client=None, out_dir: Path | None = None) -> dict:
    """decision: None = ask on the terminal, 'approve', or a rejection note."""
    limits = limits or config.Limits()
    # A hard stop inside an agent makes every AutoGen agent container log a full traceback. The
    # stop is recorded in the run report instead, so keep the console readable.
    logging.getLogger("autogen_core").setLevel(logging.CRITICAL)
    runs = out_dir or RUNS
    runs.mkdir(parents=True, exist_ok=True)
    srv = None
    if base is None:
        srv, base = sample_site.serve(SITE_PORT)
    job = sample_site.demo_job(base)
    holder: dict = {}
    human: dict = {}

    def input_func(_prompt: str) -> str:
        p = holder["parts"]
        text = human_prompt(p.record, p.toolbox, p.budget)
        reply = input(text) if decision is None else decision
        if decision is not None:
            print(text + reply)
        human["reply"] = reply
        return reply

    mc = model_client or claude_client(anthropic_key(), max_tokens=limits.max_output_tokens)
    parts = build_team(mc, job, input_func, limits=limits, http_client=http_client,
                       audit_path=runs / f"autogen-{tag}-audit.jsonl")
    holder["parts"] = parts
    t0 = time.time()
    messages, transcript, stop_reason, error, crashed = [], [], "", "", False
    try:
        # run_stream so the transcript survives a crash or a hard stop part-way through.
        async for item in parts.team.run_stream(task=job.task_text()):
            if isinstance(item, TaskResult):
                stop_reason = item.stop_reason or ""
                continue
            row = {"source": item.source, "type": type(item).__name__, "text": item.to_text()[:400]}
            transcript.append(row)
            if isinstance(item, BaseChatMessage):
                messages.append(row)
    except Exception as e:
        # AutoGen re-raises an agent's exception as RuntimeError("BudgetExceeded: ...\nTraceback...").
        first = str(e).splitlines()[0][:300] if str(e) else type(e).__name__
        if isinstance(e, guards.BudgetExceeded) or first.startswith("BudgetExceeded"):
            stop_reason, error = "stopped: hard budget limit", first
        else:
            stop_reason, error, crashed = "crashed", f"{type(e).__name__}: {first}", True
    finally:
        if srv:
            srv.shutdown()

    approved = "reply" in human and is_approval(human["reply"])
    if crashed:
        status = "error"
    elif error:
        status = "stopped"
    else:
        status = "approved" if approved else ("rejected" if "reply" in human else "no sign-off")
    output_path = ""
    if approved and parts.record.draft and not error:
        output_path = str(guards.save_brief(brief_name(job.business), parts.record.draft + "\n", runs / "output"))
        status = "published"
    if parts.record.draft:
        (runs / f"autogen-{tag}-draft.md").write_text(parts.record.draft + "\n")
    report = {
        "framework": "autogen", "tag": tag, "model": config.MODEL, "status": status,
        "stop_reason": stop_reason, "error": error, "human_reply": human.get("reply"),
        "review_rounds": parts.record.review_rounds, "open_review_issues": parts.record.open_issues,
        "usage": parts.budget.as_dict(), "tools": parts.toolbox.summary(), "messages": messages,
        "transcript": transcript, "trace": parts.record.trace,
        "request_fixes": getattr(getattr(getattr(mc, "_client", None), "messages", None), "fixes", 0),
        "output_path": output_path, "seconds": round(time.time() - t0, 1),
    }
    (runs / f"autogen-{tag}.json").write_text(json.dumps(report, indent=2))
    return report


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--approve", action="store_true")
    g.add_argument("--reject", metavar="NOTE")
    a = ap.parse_args(argv)
    decision = "approve" if a.approve else (a.reject if a.reject else None)
    r = asyncio.run(run(a.tag, decision))
    print(json.dumps({k: r[k] for k in ("status", "stop_reason", "review_rounds", "usage", "output_path",
                                        "seconds")}, indent=2))
    print("tool calls:", r["tools"]["tool_calls"], "| flags:", [(f["type"], f["url"]) for f in r["tools"]["flags"]])
    print("order:", " -> ".join(m["source"] for m in r["messages"]))


if __name__ == "__main__":
    main()
