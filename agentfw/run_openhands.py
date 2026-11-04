"""Run the OpenHands agent against the local sample site. Needs the .venv-openhands environment.

  python -m agentfw.run_openhands start  --tag demo1             # runs until the save needs approval
  python -m agentfw.run_openhands resume --tag demo1 --approve   # later, from any terminal
  python -m agentfw.run_openhands resume --tag demo1 --reject "too long"
  python -m agentfw.run_openhands start  --tag demo2 --approve   # one shot, approve when asked

State lives in runs/openhands-state/, so `resume` picks up the paused run in a new process.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

os.environ.setdefault("OPENHANDS_SUPPRESS_BANNER", "1")

from openhands.sdk import Conversation  # noqa: E402
from openhands.sdk.conversation.state import ConversationExecutionStatus, ConversationState  # noqa: E402

from . import config, sample_site  # noqa: E402
from .keys import anthropic_key  # noqa: E402
from .openhands_agent import (  # noqa: E402
    WriteNeedsHuman,
    build_agent,
    claude_llm,
    confirmation_policy,
    conversation_id,
    usage_from_metrics,
)
from .toolbox import ToolBox  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / "runs"
SITE_PORT = 8766   # fixed, because the allowlist in the saved task includes the port


def _event_row(e) -> dict:
    kind = type(e).__name__
    row = {"type": kind, "source": getattr(e, "source", "")}
    if kind == "ActionEvent":
        args = {}
        if e.action is not None:
            args = e.action.model_dump(exclude={"kind"})
            if "content" in args:
                args["content"] = f"<{len(args['content'])} chars>"
        row.update(tool=e.tool_name, args=args, risk=str(getattr(e, "security_risk", "")))
    elif kind == "ObservationEvent":
        text = "".join(getattr(c, "text", "") for c in e.observation.content)
        row.update(tool=e.tool_name, text=text[:300])
    elif kind == "MessageEvent":
        text = "".join(getattr(c, "text", "") for c in e.llm_message.content)
        row.update(role=e.llm_message.role, text=text[:600])
    elif kind in ("UserRejectObservation", "AgentErrorEvent", "ConversationErrorEvent"):
        row.update(text=str(getattr(e, "rejection_reason", "") or getattr(e, "error", "") or getattr(e, "detail", ""))[:300])
    return row


def make_conversation(tag: str, limits: config.Limits, base: str, llm=None, http_client=None, runs: Path = RUNS,
                      saved: list | None = None):
    job = sample_site.demo_job(base)
    box = ToolBox(job.allowlist, limits, http_client=http_client, audit_path=runs / f"openhands-{tag}-audit.jsonl",
                  framework="openhands")
    saved = [] if saved is None else saved
    agent = build_agent(llm or claude_llm(anthropic_key(), limits), box, runs / "output", saved)
    events: list = []
    conv = Conversation(agent=agent, workspace=str(runs / "openhands-workspace"),
                        persistence_dir=str(runs / "openhands-state"), conversation_id=conversation_id(tag),
                        max_iteration_per_run=limits.max_turns * 2, max_budget_per_run=limits.max_usd,
                        callbacks=[lambda e: events.append(e)], visualizer=None, delete_on_close=False)
    conv.set_security_analyzer(WriteNeedsHuman())
    conv.set_confirmation_policy(confirmation_policy())
    return conv, job, box, events, saved


def pending_writes(conv) -> list:
    return [a for a in ConversationState.get_unmatched_actions(conv.state.events) if a.tool_name == "save_brief"]


def report(tag: str, phase: str, conv, box: ToolBox, events: list, saved: list, t0: float, runs: Path,
           decision: str = "") -> dict:
    status = conv.state.execution_status
    pend = pending_writes(conv)
    rows = [_event_row(e) for e in events]
    if saved:
        state = "published"
    elif status == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION:
        state = "awaiting approval"
    elif decision and decision != "approve":
        state = "rejected"
    else:
        state = str(status.value if hasattr(status, "value") else status)
    out = {
        "framework": "openhands", "tag": tag, "phase": phase, "model": config.MODEL, "status": state,
        "execution_status": str(getattr(status, "value", status)), "decision": decision,
        "pending_write": [{"filename": a.action.filename, "chars": len(a.action.content)} for a in pend],
        "usage": usage_from_metrics(conv.conversation_stats.get_combined_metrics(), conv.max_budget_per_run or 0.0),
        "tools": box.summary(), "events": rows, "output_path": saved[0] if saved else "",
        "seconds": round(time.time() - t0, 1),
    }
    (runs / f"openhands-{tag}-{phase}.json").write_text(json.dumps(out, indent=2, default=str))
    if pend:
        (runs / f"openhands-{tag}-draft.md").write_text(pend[-1].action.content.rstrip() + "\n")
    return out


def run(cmd: str, tag: str, decision: str | None, limits: config.Limits | None = None, llm=None, base: str | None = None,
        http_client=None, runs: Path = RUNS) -> dict:
    limits = limits or config.Limits()
    runs.mkdir(parents=True, exist_ok=True)
    srv = None
    if base is None:
        srv, base = sample_site.serve(SITE_PORT)
    t0 = time.time()
    try:
        conv, job, box, events, saved = make_conversation(tag, limits, base, llm=llm, http_client=http_client, runs=runs)
        if cmd == "start":
            if conv.state.events and len(conv.state.events) > 1:
                raise SystemExit(f"run {tag!r} already exists; use resume or a new --tag")
            conv.send_message(job.task_text())
            conv.run()
            r = report(tag, "start", conv, box, events, saved, t0, runs)
            if decision is None or r["status"] != "awaiting approval":
                return r
        elif not pending_writes(conv):
            raise SystemExit(f"run {tag!r} is not waiting for approval")
        # the human's decision on the pending save
        if decision == "approve":
            conv.run()                    # running again approves the pending action
        else:
            conv.reject_pending_actions(decision or "rejected")
        return report(tag, "final", conv, box, events, saved, t0, runs, decision=decision or "")
    finally:
        if srv:
            srv.shutdown()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["start", "resume"])
    ap.add_argument("--tag", required=True)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--approve", action="store_true")
    g.add_argument("--reject", metavar="NOTE")
    a = ap.parse_args(argv)
    decision = "approve" if a.approve else (a.reject if a.reject else None)
    if a.cmd == "resume" and decision is None:
        raise SystemExit("resume needs --approve or --reject NOTE")
    r = run(a.cmd, a.tag, decision)
    print(json.dumps({k: r[k] for k in ("status", "execution_status", "pending_write", "usage", "output_path", "seconds")},
                     indent=2))
    print("tool calls:", r["tools"]["tool_calls"], "| flags:", [(f["type"], f["url"]) for f in r["tools"]["flags"]])
    if r["status"] == "awaiting approval":
        print(f"\nPaused before the write. Draft: runs/openhands-{a.tag}-draft.md\n"
              f"Approve with: python -m agentfw.run_openhands resume --tag {a.tag} --approve")


if __name__ == "__main__":
    main()
