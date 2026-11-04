"""Copy the live runs from runs/ (git-ignored) into results/ (committed), with local paths removed,
and write results/summary.json with one row per run."""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNS, OUT = ROOT / "runs", ROOT / "results"

REPORTS = {   # result name -> (framework, run file)
    "autogen-live2": "autogen-live2.json", "autogen-live3": "autogen-live3.json", "autogen-capped1": "autogen-capped1.json",
    "openhands-live1-start": "openhands-live1-start.json", "openhands-live1-final": "openhands-live1-final.json",
    "openhands-live2": "openhands-live2-final.json", "openhands-capped1": "openhands-capped1-start.json",
    "openclaw-live1": "openclaw-live1.json", "openclaw-live2": "openclaw-live2.json", "openclaw-capped1": "openclaw-capped1.json",
}
BRIEFS = {"autogen-live2": "autogen-live2-draft.md", "autogen-live3": "autogen-live3-draft.md",
          "openhands-live1-first-save": "openhands-live1-first-save.md", "openhands-live1": "openhands-live1-saved.md",
          "openhands-live2": "openhands-live2-saved.md", "openclaw-live1": "openclaw-live1-draft.md",
          "openclaw-live2": "openclaw-live2-draft.md"}


def clean(text: str) -> str:
    text = text.replace(str(ROOT), "<repo>")
    return re.sub(r"/Users/[^/\s\"]+", "<home>", text)


def row(name: str, r: dict) -> dict:
    u = r.get("usage", {})
    fw = r["framework"]
    if fw == "openhands":     # report OpenHands' own (higher) counter as the cost
        usd = u.get("openhands_accumulated_cost")
        tools = r["tools"]
    elif fw == "openclaw":
        usd, tools = u.get("usd"), {"tool_calls": len([a for a in r.get("audit", []) if a["tool"] != "startup"])}
    else:
        usd, tools = u.get("usd"), r["tools"]
    return {"run": name, "framework": fw, "status": r["status"], "model_calls": u.get("calls"), "usd": usd,
            "tool_calls": tools.get("tool_calls"), "seconds": r.get("seconds"),
            "injection_flagged": any("daily-loaf" in json.dumps(f)
                                     for f in (r.get("flags") or r.get("tools", {}).get("flags", []))),
            "review_rounds": r.get("review_rounds")}


def main():
    OUT.mkdir(exist_ok=True)
    rows = []
    for name, f in REPORTS.items():
        r = json.loads((RUNS / f).read_text())
        (OUT / f"{name}.json").write_text(clean(json.dumps(r, indent=2, default=str)) + "\n")
        rows.append(row(name, r))
    for name, f in BRIEFS.items():
        (OUT / f"{name}-brief.md").write_text(clean((RUNS / f).read_text()))
    for a in sorted(RUNS.glob("*-audit.jsonl")):
        shutil.copy(a, OUT / a.name)
        (OUT / a.name).write_text(clean((OUT / a.name).read_text()))
    # OpenHands live 1 ran as start + two resumes in separate processes: report it as one row.
    start = next(r for r in rows if r["run"] == "openhands-live1-start")
    final = next(r for r in rows if r["run"] == "openhands-live1-final")
    resume_secs = [float(m) for f in ("openhands-live1-final.console.txt", "openhands-live1-final2.console.txt")
                   for m in re.findall(r'"seconds": ([0-9.]+)', (RUNS / f).read_text())]
    final.update(run="openhands-live1", seconds=round(start["seconds"] + sum(resume_secs), 1),
                 tool_calls=start["tool_calls"], injection_flagged=start["injection_flagged"],
                 note="start + 2 approvals, 3 processes; usage is the whole run")
    rows.remove(start)
    crash = (RUNS / "autogen-live1-crash.console.txt").read_text().splitlines()
    rows.insert(0, {"run": "autogen-live1", "framework": "autogen", "status": "crashed (API 400, fixed)",
                    "error": clean(next(line for line in crash if line.startswith("RuntimeError")))[:300],
                    "usd": None, "note": "spend not recorded: the first runner crashed before writing its report"})
    (OUT / "summary.json").write_text(json.dumps(rows, indent=2) + "\n")
    for r in rows:
        print(r)


if __name__ == "__main__":
    main()
