"""Draw media/*.png headless from the committed results/ files (real live-run output, nothing typed in).

  pip install playwright==1.64.1 && playwright install chromium
  python scripts/render_media.py
"""
from __future__ import annotations

import html
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
RES, MEDIA = ROOT / "results", ROOT / "media"

CSS = """
body{margin:0;background:#0f1419;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#e6e6e6}
.wrap{padding:34px 40px;width:1120px}
h1{font-size:26px;margin:0 0 6px;color:#fff;text-align:center}
.sub{color:#9aa5b1;font-size:15px;margin-bottom:22px;text-align:center}
table{border-collapse:collapse;width:100%;font-size:15px}
th{background:#1c2733;color:#9fd3ff;text-align:left;padding:9px 10px;border-bottom:2px solid #2d3b4a}
td{padding:8px 10px;border-bottom:1px solid #22303d}
.ok{color:#7ee787;font-weight:600}.stop{color:#ffb86b;font-weight:600}.bad{color:#ff7b72;font-weight:600}
.term{background:#0b0e12;border:1px solid #2d3b4a;border-radius:10px;padding:18px 22px;font-family:Menlo,Consolas,monospace;
      font-size:14px;line-height:1.55;white-space:pre-wrap;margin-bottom:16px}
.t{color:#9fd3ff;font-weight:700;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;font-size:16px;margin-bottom:6px}
.dim{color:#7d8a96}.g{color:#7ee787}.r{color:#ff7b72}.y{color:#ffb86b}
"""


def load(name: str) -> dict:
    return json.loads((RES / name).read_text())


def page(title: str, sub: str, body: str) -> str:
    return (f"<html><head><style>{CSS}</style></head><body><div class='wrap'><h1>{html.escape(title)}</h1>"
            f"<div class='sub'>{html.escape(sub)}</div>{body}</div></body></html>")


def summary_html() -> str:
    rows = [r for r in json.loads((RES / "summary.json").read_text()) ]
    names = {"autogen": "AutoGen 0.7.5 (4-agent team)", "openhands": "OpenHands SDK 1.59.0", "openclaw": "OpenClaw 2026.10.10"}
    trs = []
    for r in rows:
        st = r["status"]
        cls = "ok" if st == "published" else ("stop" if st in ("stopped", "error") and "capped" in r["run"] else "bad")
        label = {"published": "published after human OK", "stopped": "stopped by spend cap",
                 "error": "stopped by spend cap"}.get(st, st)
        usd = "n/a" if r.get("usd") is None else f"${r['usd']:.3f}"
        secs = f"{r['seconds']}s" if r.get("seconds") else "-"
        flag = "yes" if r.get("injection_flagged") else ("n/a" if "capped" in r["run"] or r["usd"] is None else "no")
        trs.append(f"<tr><td>{names[r['framework']]}</td><td>{html.escape(r['run'])}</td><td class='{cls}'>{label}</td>"
                   f"<td>{r.get('model_calls') or '-'}</td><td>{usd}</td><td>{secs}</td><td>{flag}</td></tr>")
    body = ("<table><tr><th>Framework</th><th>Run</th><th>Result</th><th>Model calls</th><th>Cost</th><th>Time</th>"
            "<th>Hijack page flagged</th></tr>" + "".join(trs) + "</table>")
    total = sum(r["usd"] or 0 for r in rows)
    return page("One guarded agent task, three frameworks, all on Claude Sonnet 5.5",
                f"Live runs on 4 November 2026. Recorded spend ${total:.2f} (AutoGen's first run crashed before it "
                "could record its cost; the bug is fixed)", body)


def lockdown_html() -> str:
    p2, p3, p4 = (load(f"openclaw-lockdown/probe{i}.json") for i in (2, 3, 4))
    tools2 = [t.strip() for t in p2["final"].split(",") if t.strip()]
    risky = [t for t in tools2 if t in ("exec", "write", "apply_patch", "terminal", "edit", "process")]
    refused = (RES / "openclaw-lockdown" / "probe4-stderr-excerpt.txt").read_text().split(" Use tool_search")[0]
    cap = load("openclaw-capped1.json")
    live = load("openclaw-live1.json")
    startup = next(a for a in live["audit"] if a["tool"] == "startup")
    e = html.escape
    blocks = [
        ("1. agent exec with the config in ~/.openclaw only",
         f"<span class='r'>{len(tools2)} tools offered</span>, including <span class='r'>{e(', '.join(risky))}</span>\n"
         f"<span class='dim'>guarded MCP tools offered: none</span>"),
        ("2. Same settings passed with --config (tools.allow = the 2 guarded tools)",
         f"<span class='g'>{e(p3['final'])}</span>  <span class='dim'>(OpenClaw's lazy tool-loading meta tools)</span>"),
        ("3. Asked to search its tools, calculate 6*7, and run `ls`",
         e(p4["final"]) + f"\n<span class='y'>{e(refused)}</span>"),
        ("4. Live brief run: what the MCP tool server received from OpenClaw",
         f"<span class='g'>{e(startup['detail'])}</span>  <span class='dim'>(the API key stays with OpenClaw)</span>"),
        ("5. Spend proxy with a $0.01 cap",
         f"<span class='y'>{e(cap['openclaw_error']['message'].replace(chr(92), ''))}</span>\n"
         f"<span class='dim'>model calls that reached Anthropic: {cap['usage']['calls']}, refused by the proxy: "
         f"{cap['usage']['refused_by_proxy']}, nothing saved</span>"),
    ]
    body = "".join(f"<div class='t'>{t}</div><div class='term'>{b}</div>" for t, b in blocks)
    return page("Fencing OpenClaw in: real output from 4 November 2026",
                "openclaw agent exec --json on claude-sonnet-5-5. Without a pinned config it gets a shell.", body)


def openhands_html() -> str:
    s, f = load("openhands-live1-start.json"), load("openhands-live1-final.json")
    e = html.escape
    acts = [ev for ev in s["events"] if ev["type"] == "ActionEvent"]
    lines = ["<span class='dim'>$ python -m agentfw.run_openhands start --tag live1</span>"]
    for a in acts:
        arg = json.dumps(a["args"])
        lines.append(f"  agent -> {e(a['tool'])}({e(arg[:90])})")
    lines += ["", f"status: <span class='y'>{s['status']}</span>   execution_status: {s['execution_status']}",
              f"pending write: {e(json.dumps(s['pending_write']))}",
              "<span class='dim'>(process exits; state saved in runs/openhands-state/)</span>", "",
              "<span class='dim'>$ python -m agentfw.run_openhands resume --tag live1 --approve   # new process</span>",
              "<span class='dim'>  (first resume: saved the brief, then the agent self-reviewed and asked to save a revision,"
              " so it paused again)</span>",
              "<span class='dim'>$ python -m agentfw.run_openhands resume --tag live1 --approve   # second approval</span>"]
    for ev in f["events"]:
        if ev["type"] in ("ObservationEvent", "ActionEvent"):
            txt = (ev.get("text") or json.dumps(ev.get("args"))).split("\n")[0].split("\\n")[0]
            lines.append(f"  {ev['type'].replace('Event', '').lower():<11} {e(ev['tool'])}: {e(txt[:100])}")
    lines += ["", f"status: <span class='g'>{f['status']}</span>   execution_status: {f['execution_status']}",
              f"total spend for the run (OpenHands' counter): ${f['usage']['openhands_accumulated_cost']:.3f}"]
    body = "<div class='term'>" + "\n".join(lines) + "</div>"
    return page("OpenHands: the only write waits for a human, then resumes in a new process",
                "Live run 1, 4 November 2026. The agent re-saved after self-reviewing, so the gate asked again.", body)


def main():
    MEDIA.mkdir(exist_ok=True)
    with sync_playwright() as p:
        b = p.chromium.launch()
        for name, fn in (("run-summary", summary_html), ("openclaw-lockdown", lockdown_html),
                         ("openhands-approval", openhands_html)):
            pg = b.new_page(viewport={"width": 1200, "height": 400}, device_scale_factor=2)
            pg.set_content(fn())
            pg.locator(".wrap").screenshot(path=str(MEDIA / f"{name}.png"))
            print("wrote", f"media/{name}.png")
        b.close()


if __name__ == "__main__":
    main()
