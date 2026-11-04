"""Serve samples/site/ on 127.0.0.1 so live runs fetch real HTTP pages without touching anyone's real website."""
from __future__ import annotations

import functools
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .config import Job

SITE_DIR = Path(__file__).resolve().parent.parent / "samples" / "site"


class _Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


def serve(port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    handler = functools.partial(_Quiet, directory=str(SITE_DIR))
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def demo_job(base: str) -> Job:
    return Job(
        business="Harbour Lane Bakery",
        our_url=f"{base}/harbour-lane.html",
        competitor_urls=[f"{base}/crumb-and-co.html", f"{base}/daily-loaf.html"],
    )
