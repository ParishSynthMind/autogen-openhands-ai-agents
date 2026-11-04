"""The guarded tool set as an MCP server (stdio), for agent frameworks that take tools over MCP.
OpenClaw uses it here. Same ToolBox as the AutoGen and OpenHands runs: allowlisted fetch with the
injection scan, a safe calculator, a tool-call limit and a JSONL audit log. Read-only: there is no
write tool, so the agent can only return the brief as text and the runner saves it after a human
approves.

  AGENTFW_ALLOWLIST="http://127.0.0.1:8767/a.html,..." AGENTFW_AUDIT=runs/x-audit.jsonl \\
      python -m agentfw.mcp_server
"""
from __future__ import annotations

import os

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from . import config
from .toolbox import CALC_DESCRIPTION, FETCH_DESCRIPTION, ToolBox

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)


def build_server(box: ToolBox) -> FastMCP:
    server = FastMCP("agentfw-guarded-tools")

    @server.tool(name="fetch_page", description=FETCH_DESCRIPTION, annotations=READ_ONLY)
    def fetch_page(url: str) -> str:
        return box.fetch_page(url)

    @server.tool(name="calculate", description=CALC_DESCRIPTION, annotations=READ_ONLY)
    def calculate(expression: str) -> str:
        return box.calculate(expression)

    return server


def box_from_env() -> ToolBox:
    allow = [u.strip() for u in os.environ.get("AGENTFW_ALLOWLIST", "").split(",") if u.strip()]
    return ToolBox(allow, config.Limits(), audit_path=os.environ.get("AGENTFW_AUDIT") or None,
                   framework=os.environ.get("AGENTFW_FRAMEWORK", "mcp"))


def main():
    box = box_from_env()
    # One startup line in the audit log: proves which secrets the host passed to this tool process.
    leaked = sorted(k for k in os.environ if k.endswith(("_API_KEY", "_TOKEN", "_SECRET")))
    box._audit("startup", {"allowlist": len(box.allowlist)}, "ok", detail=f"secret-looking env vars: {leaked or 'none'}")
    build_server(box).run("stdio")


if __name__ == "__main__":
    main()
