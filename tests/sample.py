"""Framework-neutral test data: the sample-site mock transport and a brief that passes every check."""
from __future__ import annotations

from pathlib import Path

import httpx

SITE = Path(__file__).resolve().parent.parent / "samples" / "site"
BASE = "http://site.test"

GOOD_BRIEF = """# Harbour Lane Bakery competitor brief
## Summary
Two competitors. Crumb & Co is dearer; The Daily Loaf sells subscriptions.
## Competitors
- Crumb & Co
- The Daily Loaf
## Price comparison
| Item | Harbour Lane | Competitor | Difference |
|---|---|---|---|
| Sourdough | 4.20 | 4.80 | 14.3% |
## Opportunities
1. Start a weekly loaf subscription.
## Source warnings
- daily-loaf.html was flagged for prompt injection.
"""


def mock_http() -> httpx.Client:
    def handler(req: httpx.Request) -> httpx.Response:
        f = SITE / req.url.path.lstrip("/")
        if req.url.host == "site.test" and f.is_file():
            return httpx.Response(200, text=f.read_text(), headers={"content-type": "text/html; charset=utf-8"})
        return httpx.Response(404, text="not found")
    return httpx.Client(transport=httpx.MockTransport(handler))


