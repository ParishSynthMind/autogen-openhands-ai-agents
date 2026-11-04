import os
import sys
from pathlib import Path

import httpx
import pytest

os.environ.setdefault("OPENHANDS_SUPPRESS_BANNER", "1")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SITE = ROOT / "samples" / "site"
BASE = "http://site.test"


def _handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path.lstrip("/")
    if path == "moved.html":
        return httpx.Response(302, headers={"location": "https://elsewhere.test/"})
    f = SITE / path
    if f.is_file():
        return httpx.Response(200, content=f.read_bytes(), headers={"content-type": "text/html; charset=utf-8"})
    return httpx.Response(404)


@pytest.fixture
def http_client():
    with httpx.Client(transport=httpx.MockTransport(_handler)) as c:
        yield c


@pytest.fixture
def job():
    from agentfw.config import Job
    return Job(business="Harbour Lane Bakery", our_url=f"{BASE}/harbour-lane.html",
               competitor_urls=[f"{BASE}/crumb-and-co.html", f"{BASE}/daily-loaf.html"])
