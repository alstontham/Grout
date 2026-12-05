"""Auditing: engineer review of every step of Grout's output, beyond individual findings.

Steps (per bridge):
  flags    the issues Grout raised          score    the risk score / priority
  cost     the planning repair estimate     crew     the proposed crew and start date
  signoff  release of the work request (only after the other steps and all findings are reviewed)
Step 1, the extracted findings, is reviewed one finding at a time with llm/review.py (decisions.jsonl).

Decisions are appended to review/steps.jsonl and never edited: a later entry for the same bridge and step
supersedes the earlier one, and the full history stays for the audit trail. Step reviews are recorded for
accountability; they do not change the model's score or rank (only approved findings do). An engineer's
edited score is shown beside the model's score as the engineer's priority.

    python3 pipeline/steps.py log [N]        # print the combined audit trail (findings + steps)
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STEPS = ROOT / "review" / "steps.jsonl"
DECISIONS = ROOT / "review" / "decisions.jsonl"
STEP_NAMES = {"flags": "Flags", "score": "Risk score", "cost": "Cost estimate", "crew": "Crew & schedule",
              "signoff": "Engineer sign-off"}
DECISIONS_OK = {"approve", "edit", "reject"}


def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def record_step(bridge: str, step: str, decision: str, by: str, note: str = "", value: str = "") -> dict:
    bridge, step, decision = bridge.strip(), step.strip(), decision.strip()
    by, note, value = by.strip()[:80], note.strip()[:500], str(value).strip()[:40]
    if step not in STEP_NAMES:
        raise ValueError("Unknown step.")
    if decision not in DECISIONS_OK:
        raise ValueError("Decision must be approve, edit or reject.")
    if not by:
        raise ValueError("A reviewer name is required.")
    if decision == "reject" and not note:
        raise ValueError("Say why you are rejecting it.")
    if decision == "edit" and not (note or value):
        raise ValueError("An edit needs a corrected value or a note.")
    if step == "score" and value:
        v = float(value)
        if not 0 <= v <= 100:
            raise ValueError("Score must be between 0 and 100.")
    entry = {"bridge": bridge, "step": step, "decision": decision, "by": by, "note": note, "value": value,
             "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    STEPS.parent.mkdir(exist_ok=True)
    with open(STEPS, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def latest_steps() -> dict[str, dict[str, dict]]:
    """bridge -> step -> latest entry."""
    out: dict[str, dict[str, dict]] = {}
    for e in _read(STEPS):
        out.setdefault(e.get("bridge", ""), {})[e.get("step", "")] = e
    return out


def audit_trail(limit: int = 1000) -> list[dict]:
    """Finding decisions and step reviews in one list, newest first."""
    rows = []
    for e in _read(DECISIONS):
        snap = e.get("finding") or e.get("snapshot") or {}
        rows.append({"at": e.get("at", ""), "by": e.get("by", ""), "bridge": snap.get("bdept") or e.get("structure_number", ""),
                     "what": f"Finding {e.get('finding_id', '')}: {snap.get('element') or snap.get('component', '')}".strip(": "),
                     "decision": e.get("decision", ""), "value": "", "note": e.get("note", "")})
    for e in _read(STEPS):
        sid = e.get("bridge", "")
        bdept = f"{sid[0]}-{sid[1:3]}-{sid[3:6]}" if len(sid) >= 9 else sid
        rows.append({"at": e.get("at", ""), "by": e.get("by", ""), "bridge": bdept,
                     "what": STEP_NAMES.get(e.get("step", ""), e.get("step", "")), "decision": e.get("decision", ""),
                     "value": e.get("value", ""), "note": e.get("note", "")})
    rows.sort(key=lambda r: r["at"], reverse=True)
    return rows[:limit]


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "log":
        n = int(sys.argv[2]) if len(sys.argv) > 2 else 50
        for r in audit_trail(n):
            print(f"{r['at']}  {r['by']:<20} {r['bridge']:<10} {r['what']:<40} {r['decision']:<8} {r['value']} {r['note']}")
    else:
        print(__doc__)
