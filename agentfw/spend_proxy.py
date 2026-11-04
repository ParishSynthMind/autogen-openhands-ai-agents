"""A tiny local proxy in front of the Anthropic API that enforces a hard spend cap.

Used for OpenClaw, which has no per-run dollar limit of its own. OpenClaw's Anthropic provider is
pointed at http://127.0.0.1:<port>; every request is forwarded to api.anthropic.com unchanged, and
the token usage in each response (JSON or streamed SSE) is added to a guards.Budget. Once the
budget's cap or call limit is reached, the next request is refused with an API-style error and
never reaches Anthropic. Same rule as the other runs: checked before each call, so a run can
overshoot by at most one call.

Headers are passed through and never logged (they carry the API key). Only token counts are kept.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from . import guards

UPSTREAM = "https://api.anthropic.com"
HOP = {"connection", "keep-alive", "transfer-encoding", "content-length", "host", "accept-encoding",
       "content-encoding", "proxy-connection", "upgrade", "te", "trailer"}


def usage_from_body(body: bytes, content_type: str) -> dict:
    """Total usage from a Messages API response, plain JSON or SSE stream."""
    totals = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    text = body.decode("utf-8", errors="replace")
    if "text/event-stream" in content_type:
        out_tokens = 0
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            try:
                ev = json.loads(line[5:].strip())
            except json.JSONDecodeError:
                continue
            u = (ev.get("message") or {}).get("usage") if ev.get("type") == "message_start" else ev.get("usage")
            if not u:
                continue
            for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                totals[k] = max(totals[k], int(u.get(k) or 0))
            out_tokens = max(out_tokens, int(u.get("output_tokens") or 0))   # cumulative in message_delta
        totals["output_tokens"] = out_tokens
        return totals
    try:
        u = json.loads(text).get("usage") or {}
    except (json.JSONDecodeError, AttributeError):
        return totals
    return {k: int(u.get(k) or 0) for k in totals}


class SpendProxy:
    def __init__(self, budget: guards.Budget, upstream: str = UPSTREAM, client: httpx.Client | None = None):
        self.budget = budget
        self.upstream = upstream.rstrip("/")
        self.client = client or httpx.Client(timeout=httpx.Timeout(300, connect=20))
        self.refused = 0
        self.lock = threading.Lock()
        self.server: ThreadingHTTPServer | None = None

    def handler(self):
        proxy = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, status: int, body: bytes, ctype="application/json", headers=()):
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _proxy(self, method: str):
                length = int(self.headers.get("content-length") or 0)
                data = self.rfile.read(length) if length else b""
                is_model_call = method == "POST" and self.path.split("?")[0].endswith("/v1/messages")
                if is_model_call:
                    with proxy.lock:
                        try:
                            proxy.budget.check()
                        except guards.BudgetExceeded as e:
                            proxy.refused += 1
                            err = {"type": "error", "error": {"type": "invalid_request_error",
                                                               "message": f"agentfw spend proxy: {e}"}}
                            return self._send(400, json.dumps(err).encode())
                fwd = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
                r = proxy.client.request(method, proxy.upstream + self.path, headers=fwd, content=data)
                body = r.content
                if is_model_call and r.status_code == 200:
                    u = usage_from_body(body, r.headers.get("content-type", ""))
                    with proxy.lock:
                        proxy.budget.add(input_tokens=u["input_tokens"], output_tokens=u["output_tokens"],
                                         cache_read=u["cache_read_input_tokens"],
                                         cache_write=u["cache_creation_input_tokens"])
                keep = [(k, v) for k, v in r.headers.items() if k.lower() not in HOP | {"content-type"}]
                self._send(r.status_code, body, r.headers.get("content-type", "application/json"), keep)

            def do_POST(self):
                self._proxy("POST")

            def do_GET(self):
                self._proxy("GET")

        return H

    def start(self, port: int = 0) -> str:
        self.server = ThreadingHTTPServer(("127.0.0.1", port), self.handler())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self):
        if self.server:
            self.server.shutdown()
