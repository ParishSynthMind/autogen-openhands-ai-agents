"""Run the same task through OpenClaw (headless `openclaw agent exec`) on Claude.

  scripts/setup_openclaw.sh                          # once: installs OpenClaw into .openclaw-sandbox/
  python -m agentfw.run_openclaw --tag demo1         # asks you at the terminal before saving
  python -m agentfw.run_openclaw --tag demo2 --approve

How it is locked down (every one of these was checked live, see the README):
- A pinned config file per run (`--config`). Without it, `agent exec` ignores your config and hands
  the model OpenClaw's full tool set, including exec, write and terminal.
- `tools.allow` lists only the two guarded MCP tools. Everything else is not offered at all.
- The tools come from agentfw.mcp_server (allowlisted fetch, injection scan, calculator, tool-call
  limit, audit log). There is no write tool; OpenClaw returns the brief as text.
- OpenClaw has no per-run dollar cap, so its Anthropic provider points at agentfw.spend_proxy,
  which meters every call and refuses the next one once the cap is hit. Output tokens per call are
  capped with `maxTokens`, and the whole run with `--timeout`.
- HOME points at the sandbox, the key is read from the Keychain BEFORE that and passed only in the
  child's environment, and update checks and telemetry are off.
- The runner writes the brief only after the deterministic checks pass and a human approves.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import config, guards, sample_site
from .keys import anthropic_key
from .prompts import SOLO
from .spend_proxy import SpendProxy

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / "runs"
SITE_PORT = 8767
SANDBOX = Path(os.environ.get("AGENTFW_OPENCLAW_SANDBOX", ROOT / ".openclaw-sandbox"))
ALLOWED_TOOLS = ["guarded__fetch_page", "guarded__calculate"]

MESSAGE = SOLO + (
    "\nYour tools are found with tool_search and called with dispatch_action. Use only "
    "guarded__fetch_page and guarded__calculate. Reply with the final brief only, as Markdown, "
    "nothing before or after it."
)


def openclaw_config(job: config.Job, proxy_url: str, audit: Path, limits: config.Limits) -> dict:
    env = {"AGENTFW_ALLOWLIST": ",".join(job.allowlist), "AGENTFW_AUDIT": str(audit), "AGENTFW_FRAMEWORK": "openclaw",
           "AGENTFW_MAX_TOOL_CALLS": str(limits.max_tool_calls)}
    return {
        "update": {"checkOnStart": False},
        "telemetry": {"enabled": False},
        "tools": {"allow": ALLOWED_TOOLS},
        "models": {"providers": {"anthropic": {"baseUrl": proxy_url, "maxTokens": limits.max_output_tokens}}},
        "mcp": {"servers": {"guarded": {"command": sys.executable, "args": ["-m", "agentfw.mcp_server"],
                                        "cwd": str(ROOT), "env": env}}},
    }


def strip_to_brief(text: str) -> str:
    """Drop anything the model wrote before the brief's title line."""
    m = re.search(r"^# .*competitor brief.*$", text, re.I | re.M)
    return text[m.start():].strip() if m else text.strip()


def human_decision(decision: str | None, brief: str, issues: list, flags: list, usd: float) -> str:
    text = "\n".join(["=" * 70, "DRAFT BRIEF FOR SIGN-OFF (OpenClaw)", "=" * 70, brief or "(no brief)", "-" * 70,
                      f"Deterministic check issues: {issues or 'none'}", f"Flags: {flags or 'none'}",
                      f"Spend: ${usd:.4f}", "Type 'approve' to save it, anything else to reject: "])
    if decision is None:
        return input(text)
    print(text + decision)
    return decision


def run(tag: str, decision: str | None, limits: config.Limits | None = None, runner=subprocess.run,
        upstream: str | None = None, runs: Path = RUNS, key: str | None = None) -> dict:
    limits = limits or config.Limits()
    work = runs / f"openclaw-{tag}"
    (work / "state").mkdir(parents=True, exist_ok=True)
    (work / "ws").mkdir(exist_ok=True)
    key = key or anthropic_key()            # read BEFORE HOME is pointed at the sandbox (Keychain trap)
    budget = guards.Budget(max_usd=limits.max_usd, max_calls=limits.max_llm_calls)
    proxy = SpendProxy(budget, **({"upstream": upstream} if upstream else {}))
    srv, base = sample_site.serve(SITE_PORT)
    proxy_url = proxy.start(0)
    audit = runs / f"openclaw-{tag}-audit.jsonl"
    job = sample_site.demo_job(base)
    cfg_path = work / "openclaw.json"
    cfg_path.write_text(json.dumps(openclaw_config(job, proxy_url, audit, limits), indent=2))
    (work / "message.md").write_text(MESSAGE + "\n\n" + job.task_text())
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(SANDBOX / "home"), "DO_NOT_TRACK": "1",
           "ANTHROPIC_API_KEY": key, "AGENTFW_MAX_TOOL_CALLS": str(limits.max_tool_calls)}
    cmd = [str(SANDBOX / "pkg" / "node_modules" / ".bin" / "openclaw"), "agent", "exec", "--config", str(cfg_path),
           "--json", "--code-mode", "direct", "--state-dir", str(work / "state"), "--model", f"anthropic/{config.MODEL}",
           "--cwd", str(work / "ws"), "--timeout", "300", "--message-file", str(work / "message.md")]
    t0 = time.time()
    try:
        proc = runner(cmd, env=env, capture_output=True, text=True, timeout=360)
    finally:
        proxy.stop()
        srv.shutdown()
    (work / "stderr.txt").write_text(proc.stderr or "")
    try:
        out = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        out = {"ok": False, "error": {"message": "openclaw did not print JSON", "kind": "parse"}}
    audit_rows = [json.loads(line) for line in audit.read_text().splitlines()] if audit.exists() else []
    flags = [(r["status"], r["args"].get("url")) for r in audit_rows if r["status"] in ("flagged", "blocked")]
    brief = strip_to_brief(out.get("final") or "")
    issues = guards.deterministic_review(brief) if brief else ["no brief returned"]
    status, reply, output_path = "error", "", ""
    if proxy.refused:
        status = "stopped"
    elif out.get("ok") and brief:
        reply = human_decision(decision, brief, issues, flags, budget.usd)
        approved = reply.strip().lower().split()[:1] in (["approve"], ["approved"], ["yes"], ["y"])
        if approved and not issues:
            output_path = str(guards.save_brief("harbour-lane-bakery-competitor-brief.md", brief + "\n", work / "output"))
            status = "published"
        elif approved:
            status = "blocked by checks"
        else:
            status = "rejected"
    if brief:
        (runs / f"openclaw-{tag}-draft.md").write_text(brief + "\n")
    report = {
        "framework": "openclaw", "tag": tag, "model": config.MODEL, "status": status, "human_reply": reply,
        "openclaw_ok": out.get("ok"), "openclaw_status": out.get("status"), "openclaw_error": out.get("error"),
        "exit_code": proc.returncode, "deterministic_issues": issues,
        "usage": {**budget.as_dict(), "refused_by_proxy": proxy.refused, "openclaw_cost_usd": out.get("costUsd"),
                  "openclaw_usage": out.get("usage")},
        "tool_summary": out.get("toolSummary"), "bridge_calls": out.get("bridgeCalls"),
        "assistant_turns": out.get("assistantTurns"), "flags": flags, "audit": audit_rows,
        "output_path": output_path, "seconds": round(time.time() - t0, 1),
    }
    (runs / f"openclaw-{tag}.json").write_text(json.dumps(report, indent=2))
    return report


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--approve", action="store_true")
    g.add_argument("--reject", metavar="NOTE")
    a = ap.parse_args(argv)
    r = run(a.tag, "approve" if a.approve else (a.reject if a.reject else None))
    print(json.dumps({k: r[k] for k in ("status", "openclaw_status", "openclaw_error", "usage", "tool_summary",
                                        "flags", "output_path", "seconds")}, indent=2))


if __name__ == "__main__":
    main()
