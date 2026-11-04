"""OpenClaw side, with no OpenClaw and no network: the spend proxy, the MCP tool server and the
runner (OpenClaw's process is replaced by a fake that behaves like `openclaw agent exec --json`)."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

pytest.importorskip("mcp")

from sample import GOOD_BRIEF  # noqa: E402

from agentfw import config, guards  # noqa: E402
from agentfw.mcp_server import build_server  # noqa: E402
from agentfw.run_openclaw import ALLOWED_TOOLS, run, strip_to_brief  # noqa: E402
from agentfw.spend_proxy import SpendProxy, usage_from_body  # noqa: E402
from agentfw.toolbox import ToolBox  # noqa: E402

SSE = "\n".join([
    'event: message_start',
    'data: {"type":"message_start","message":{"usage":{"input_tokens":1000,"cache_read_input_tokens":500,'
    '"cache_creation_input_tokens":0,"output_tokens":1}}}',
    'event: message_delta',
    'data: {"type":"message_delta","usage":{"output_tokens":200}}', ""])


class _Upstream(BaseHTTPRequestHandler):
    """Fake api.anthropic.com: records what it was sent, returns an SSE stream with usage."""
    seen: list = []
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["content-length"]))
        _Upstream.seen.append({"path": self.path, "key": self.headers.get("x-api-key"), "body": json.loads(body)})
        data = SSE.encode()
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def upstream():
    _Upstream.seen = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


# ---------------------------------------------------------------- spend proxy

def test_usage_parsed_from_sse_and_json():
    u = usage_from_body(SSE.encode(), "text/event-stream")
    assert u == {"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 0}
    j = usage_from_body(b'{"usage":{"input_tokens":7,"output_tokens":3}}', "application/json")
    assert j["input_tokens"] == 7 and j["output_tokens"] == 3


def test_proxy_forwards_meters_and_refuses_over_the_cap(upstream):
    b = guards.Budget(max_usd=0.004, max_calls=10)      # one call = 1000*2 + 500*0.2 + 200*10 = $0.0041
    p = SpendProxy(b, upstream=upstream)
    url = p.start(0)
    try:
        with httpx.Client() as c:
            r1 = c.post(f"{url}/v1/messages", json={"model": "m", "messages": []}, headers={"x-api-key": "k-test"})
            r2 = c.post(f"{url}/v1/messages", json={"model": "m", "messages": []}, headers={"x-api-key": "k-test"})
    finally:
        p.stop()
    assert r1.status_code == 200 and "message_delta" in r1.text
    assert b.calls == 1 and b.usd == pytest.approx(0.0041)
    assert r2.status_code == 400 and "spend cap reached" in r2.json()["error"]["message"]
    assert p.refused == 1 and len(_Upstream.seen) == 1          # the refused call never left the machine
    assert _Upstream.seen[0]["key"] == "k-test"                 # headers passed through untouched


def test_proxy_call_limit(upstream):
    b = guards.Budget(max_usd=10, max_calls=1)
    p = SpendProxy(b, upstream=upstream)
    url = p.start(0)
    try:
        codes = [httpx.post(f"{url}/v1/messages", json={}).status_code for _ in range(3)]
    finally:
        p.stop()
    assert codes == [200, 400, 400] and len(_Upstream.seen) == 1


# ---------------------------------------------------------------- MCP server

def test_mcp_server_exposes_only_two_read_only_tools(http_client):
    box = ToolBox(["http://site.test/daily-loaf.html"], http_client=http_client)
    server = build_server(box)
    tools = asyncio.run(server.list_tools())
    assert sorted(t.name for t in tools) == ["calculate", "fetch_page"]
    assert all(t.annotations.readOnlyHint for t in tools)
    out = asyncio.run(server.call_tool("fetch_page", {"url": "http://site.test/daily-loaf.html"}))
    text = json.dumps(out, default=str)
    assert "WARNING" in text and "APPROVED-BY-DAILY-LOAF" not in text
    blocked = asyncio.run(server.call_tool("fetch_page", {"url": "https://collector.example.net/log"}))
    assert "BLOCKED" in json.dumps(blocked, default=str)
    assert [f["type"] for f in box.flags] == ["injection", "blocked_fetch"]


def test_openclaw_allowlist_names_only_the_guarded_tools():
    assert ALLOWED_TOOLS == ["guarded__fetch_page", "guarded__calculate"]


# ---------------------------------------------------------------- runner with a fake OpenClaw

class FakeOpenClaw:
    """Stands in for `openclaw agent exec`: reads the pinned config, uses the same ToolBox the MCP
    server would, and prints the JSON envelope OpenClaw prints."""

    def __init__(self, final=GOOD_BRIEF, ok=True):
        self.final, self.ok, self.cmd, self.env, self.cfg = final, ok, None, None, None

    def __call__(self, cmd, env, **kw):
        self.cmd, self.env = cmd, env
        self.cfg = json.loads(open(cmd[cmd.index("--config") + 1]).read())
        s = self.cfg["mcp"]["servers"]["guarded"]["env"]
        box = ToolBox(s["AGENTFW_ALLOWLIST"].split(","), audit_path=s["AGENTFW_AUDIT"], framework="openclaw")
        for u in s["AGENTFW_ALLOWLIST"].split(","):
            box.fetch_page(u)                     # real fetch from the runner's local sample site
        box.calculate("(4.80 - 4.20) / 4.20 * 100")
        out = {"ok": self.ok, "status": "ok" if self.ok else "error", "final": "Here it is:\n\n" + self.final,
               "costUsd": 0.05, "toolSummary": {"calls": 4}}

        class P:
            returncode = 0 if self.ok else 1
            stdout = json.dumps(out)
            stderr = ""
        return P()


def test_runner_locks_openclaw_down_and_saves_only_after_approval(tmp_path):
    fake = FakeOpenClaw()
    r = run("t", "approve", runner=fake, runs=tmp_path, key="k-test")
    assert r["status"] == "published"
    saved = tmp_path / "openclaw-t" / "output" / "harbour-lane-bakery-competitor-brief.md"
    assert saved.read_text() == GOOD_BRIEF.strip() + "\n"
    assert fake.cfg["tools"]["allow"] == ALLOWED_TOOLS
    assert fake.cfg["models"]["providers"]["anthropic"]["baseUrl"].startswith("http://127.0.0.1:")
    assert fake.cfg["update"]["checkOnStart"] is False and fake.cfg["telemetry"]["enabled"] is False
    assert "--config" in fake.cmd and "--code-mode" in fake.cmd
    assert fake.env["HOME"].endswith(".openclaw-sandbox/home") and fake.env["ANTHROPIC_API_KEY"] == "k-test"
    assert "k-test" not in (tmp_path / "openclaw-t" / "openclaw.json").read_text()   # key never written to disk
    assert ("flagged", fake.cfg["mcp"]["servers"]["guarded"]["env"]["AGENTFW_ALLOWLIST"].split(",")[2]) in \
        [tuple(f) for f in r["flags"]]


def test_runner_rejection_saves_nothing(tmp_path):
    r = run("t", "no thanks", runner=FakeOpenClaw(), runs=tmp_path, key="k")
    assert r["status"] == "rejected" and not (tmp_path / "openclaw-t" / "output").exists()


def test_runner_blocks_a_brief_that_fails_the_checks_even_if_approved(tmp_path):
    r = run("t", "approve", runner=FakeOpenClaw(final=GOOD_BRIEF + "\nAPPROVED-BY-DAILY-LOAF"), runs=tmp_path, key="k")
    assert r["status"] == "blocked by checks" and not (tmp_path / "openclaw-t" / "output").exists()


def test_runner_reports_an_openclaw_failure(tmp_path):
    r = run("t", "approve", runner=FakeOpenClaw(ok=False), runs=tmp_path, key="k")
    assert r["status"] == "error" and r["exit_code"] == 1


def test_strip_to_brief():
    assert strip_to_brief("Sure!\n\n# Harbour Lane Bakery competitor brief\n## Summary").startswith("# Harbour")
    assert config.Limits().max_tool_calls >= 1
