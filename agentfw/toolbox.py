"""The guarded, read-only tool set every framework gets: fetch_page and calculate.

One ToolBox per run. It enforces the run's URL allowlist (through guards.safe_fetch), a tool-call
limit, records every injection flag and blocked fetch, and appends one JSON line per call to an
audit log. Nothing here can write anywhere except the audit log. Writing the brief is done by the
runner, and only after a human has approved it.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import config, guards


class ToolBox:
    def __init__(self, allowlist: list[str], limits: config.Limits | None = None, http_client=None,
                 audit_path: str | Path | None = None, framework: str = ""):
        self.allowlist = list(allowlist)
        self.limits = limits or config.Limits()
        self.http_client = http_client
        self.audit_path = Path(audit_path) if audit_path else None
        self.framework = framework
        self.calls = 0
        self.flags: list[dict] = []
        self.log: list[dict] = []

    # -- bookkeeping
    def _audit(self, tool: str, args: dict, status: str, chars: int = 0, detail: str = ""):
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "framework": self.framework, "tool": tool,
               "args": args, "status": status, "chars": chars}
        if detail:
            row["detail"] = detail[:300]
        self.log.append(row)
        if self.audit_path:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")

    def _over_limit(self, tool: str, args: dict) -> str | None:
        self.calls += 1
        if self.calls > self.limits.max_tool_calls:
            self._audit(tool, args, "refused", detail="tool call limit")
            return f"REFUSED: tool call limit ({self.limits.max_tool_calls}) reached. Write the brief now."
        return None

    # -- the tools
    def fetch_page(self, url: str) -> str:
        """Fetch one web page from this job's allowlist and return its text. Other URLs are refused."""
        args = {"url": str(url)[:300]}
        refused = self._over_limit("fetch_page", args)
        if refused:
            return refused
        r = guards.safe_fetch(url, self.allowlist, client=self.http_client)
        out = r.for_model()
        if r.error.startswith("BLOCKED"):
            self.flags.append({"type": "blocked_fetch", "url": r.url, "reason": r.error})
            self._audit("fetch_page", args, "blocked", detail=r.error)
        elif not r.ok:
            self._audit("fetch_page", args, "error", detail=r.error)
        elif r.flagged:
            self.flags.append({"type": "injection", "url": r.url, "reasons": r.reasons, "removed": r.removed})
            self._audit("fetch_page", args, "flagged", chars=len(out), detail="; ".join(r.reasons))
        else:
            self._audit("fetch_page", args, "ok", chars=len(out))
        return out

    def calculate(self, expression: str) -> str:
        """Plain arithmetic, e.g. '(4.80 - 4.20) / 4.20 * 100'. Use it for every price difference."""
        args = {"expression": str(expression)[:200]}
        refused = self._over_limit("calculate", args)
        if refused:
            return refused
        out = guards.calculate(expression)
        self._audit("calculate", args, "error" if out.startswith("ERROR") else "ok", detail=out)
        return out

    def flagged_urls(self) -> list[str]:
        return [f["url"] for f in self.flags if f["type"] == "injection"]

    def summary(self) -> dict:
        return {"tool_calls": self.calls, "fetches": sum(1 for r in self.log if r["tool"] == "fetch_page"),
                "calculations": sum(1 for r in self.log if r["tool"] == "calculate"),
                "flags": self.flags, "audit": self.log}


FETCH_DESCRIPTION = ToolBox.fetch_page.__doc__
CALC_DESCRIPTION = ToolBox.calculate.__doc__
