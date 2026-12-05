"""Engineer sign-off on extracted findings. Nothing reaches the risk score until a named person approves it.

    python3 llm/review.py list [N]                         # most urgent pending findings
    python3 llm/review.py show F-xxxxxxxxxx                # full detail, with the quote and check results
    python3 llm/review.py approve F-xxxxxxxxxx --by "J. Smith" [--note "..."]
    python3 llm/review.py reject  F-xxxxxxxxxx --by "J. Smith" --note "reason (required)"

Decisions are appended to review/decisions.jsonl and never edited or deleted: a later decision on the same
finding supersedes the earlier one, and the full history stays. Each entry stores a snapshot of the finding
(bridge, component, severity, urgency, quote, page, source file and its SHA-256), so the risk model reads
approved findings from this log alone. Re-run python3 llm/checks.py after deciding to refresh the queue.
"""
from __future__ import annotations

import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FINDINGS = ROOT / "output" / "findings.csv"
DECISIONS = ROOT / "review" / "decisions.jsonl"
SNAPSHOT_FIELDS = ["structure_number", "bdept", "bin", "town", "report", "report_date", "source_label", "component",
                   "element", "description", "severity", "urgency", "page", "quote", "quote_check", "problems",
                   "model", "prompt_version", "source_sha256"]


def load() -> dict[str, dict]:
    if not FINDINGS.exists():
        sys.exit("No findings yet. Run python3 llm/checks.py first.")
    with open(FINDINGS, newline="", encoding="utf-8") as f:
        return {r["finding_id"]: r for r in csv.DictReader(f)}


def arg(flag: str) -> str | None:
    if flag in sys.argv:
        i = sys.argv.index(flag)
        return sys.argv[i + 1] if i + 1 < len(sys.argv) else None
    return None


def show(r: dict) -> None:
    print(f"{r['finding_id']}  {r['bdept']}/{r['bin']} {r['town']}  [{r['decision']}]")
    print(f"  {r['component']} / {r['element']}: {r['description']}" + (f" ({r['quantity']})" if r.get("quantity") else ""))
    print(f"  severity {r['severity']}, urgency {r['urgency']}")
    print(f"  source: {r['report']} p.{r['page']} ({r['source_label']}{', scanned' if r['is_scan'] == 'True' else ''})"
          + ("" if r["report_status"] == "current" else f"  [{r['report_status']}]"))
    print(f"  quote: \"{r['quote']}\"")
    print(f"  quote check: {r['quote_check']}" + (f"  PROBLEMS: {r['problems']}" if r["problems"] else ""))
    if r["report_flags"]:
        print(f"  report flags: {r['report_flags']}")
    print(f"  extracted by {r['model']} ({r['prompt_version']})")


def record_decision(fid: str, decision: str, by: str, note: str = "") -> dict:
    """Validate and append one decision. Raises ValueError with a plain-English reason if it isn't allowed."""
    if decision not in ("approve", "reject"):
        raise ValueError("Decision must be approve or reject.")
    rows = load()
    r = rows.get(fid)
    if not r:
        raise ValueError(f"Unknown finding id {fid}")
    by, note = (by or "").strip(), (note or "").strip()
    if not by:
        raise ValueError("A decision needs the reviewer's name.")
    if decision == "reject" and not note:
        raise ValueError("Rejecting needs a reason.")
    if decision == "approve" and (r["problems"] or r["quote_check"] == "scan_check_visually") and not note:
        raise ValueError(f"This finding has check issues ({r['problems'] or 'scanned: quote not machine-verifiable'}). "
                         "Add a note confirming you checked the source.")
    entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "finding_id": fid,
             "decision": decision, "by": by[:80], "note": note[:500], "finding": {k: r.get(k) for k in SNAPSHOT_FIELDS}}
    DECISIONS.parent.mkdir(exist_ok=True)
    with open(DECISIONS, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def decide(fid: str, decision: str) -> None:
    try:
        record_decision(fid, decision, arg("--by") or "", arg("--note") or "")
    except ValueError as e:
        sys.exit(str(e))
    print(f"{'APPROVED' if decision == 'approve' else 'REJECTED'} {fid} by {arg('--by')}. Logged to {DECISIONS.relative_to(ROOT)}.")
    print("Re-run ./run.sh (or python3 bridge_risk/run.py) to update the risk ranking.")


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "list":
        n = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 20
        pending = [r for r in load().values()
                   if r["decision"] == "pending" and r["structure_number"] and r["report_status"] == "current"]
        print(f"{len(pending)} findings pending review (most urgent first)\n")
        for r in pending[:n]:
            warn = " !" if r["problems"] else ""
            print(f"{r['finding_id']}  {r['urgency']:<10} {r['severity']:<9} {r['bdept']}/{r['bin']:<4} "
                  f"{r['town'][:12]:<12} {r['component'][:6]:<6} {r['description'][:60]}{warn}")
    elif cmd == "show" and len(sys.argv) > 2:
        show(load().get(sys.argv[2]) or sys.exit(f"Unknown finding id {sys.argv[2]}"))
    elif cmd in ("approve", "reject") and len(sys.argv) > 2:
        decide(sys.argv[2], cmd)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
