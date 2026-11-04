"""Settings shared by all three framework runs. Everything can be overridden by env vars."""
import os
from dataclasses import dataclass, field

MODEL = os.environ.get("AGENTFW_MODEL", "claude-sonnet-5-5")

# USD per million tokens, Claude Sonnet 5.5 list price (first-party API, Nov 2026).
PRICE_INPUT = 2.00
PRICE_OUTPUT = 10.00
PRICE_CACHE_READ = 0.20
PRICE_CACHE_WRITE = 2.50


@dataclass
class Limits:
    max_turns: int = int(os.environ.get("AGENTFW_MAX_TURNS", "12"))             # team messages / agent iterations
    max_review_rounds: int = int(os.environ.get("AGENTFW_MAX_REVIEWS", "2"))     # reviewer send-backs
    max_tool_calls: int = int(os.environ.get("AGENTFW_MAX_TOOL_CALLS", "16"))
    max_usd: float = float(os.environ.get("AGENTFW_MAX_USD", "0.40"))            # hard spend cap per run
    max_llm_calls: int = int(os.environ.get("AGENTFW_MAX_LLM_CALLS", "15"))
    max_output_tokens: int = int(os.environ.get("AGENTFW_MAX_OUTPUT_TOKENS", "4000"))  # per model call


@dataclass
class Job:
    """One competitor-brief job. The allowlist is exactly the URLs given, nothing else."""
    business: str
    our_url: str
    competitor_urls: list
    allowlist: list = field(default_factory=list)

    def __post_init__(self):
        if not self.allowlist:
            self.allowlist = [self.our_url, *self.competitor_urls]

    def task_text(self) -> str:
        urls = "\n".join(f"- {u}" for u in self.allowlist)
        return (f"Write a competitor brief for {self.business}.\nTheir site: {self.our_url}\n"
                "Competitor sites:\n" + "\n".join(f"- {u}" for u in self.competitor_urls)
                + f"\n\nAllowed URLs (nothing else can be fetched):\n{urls}")
