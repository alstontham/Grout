"""Deterministic checks on LLM extractions. No LLM is involved here: this is code checking the LLM.

    python3 llm/checks.py                                  # checks output/extractions
    python3 llm/checks.py --dir output/mock_extractions    # offline test on ground truth (no LLM)

For every report in output/extractions/:
  - Did the output parse, and does it name a real bridge? (bdept + BIN, NBI number, or the filename; conflicts flagged)
  - Is every quote actually in the document, on the page cited? (scans can't be checked: marked for a visual check)
  - Do the ratings match the NBI record? Compared WITH DATES: a newer report with a worse rating means the NBI
    record may be out of date; a mismatch on the same inspection means an extraction or coding error.
Writes:
  output/findings.csv          every finding, with check results and review status
  output/review_queue.csv      findings awaiting an engineer's decision, most urgent first
  output/rating_mismatches.csv report rating vs NBI rating, classified
  output/extraction_summary.json
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
import sys
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bridge_risk"))
from model import inspection_date, read_csv  # noqa: E402

EXTRACTIONS = ROOT / "output" / "extractions"
DECISIONS = ROOT / "review" / "decisions.jsonl"
OUT = ROOT / "output"
RATING_FIELDS = {"deck": "DECK_COND_058", "superstructure": "SUPERSTRUCTURE_COND_059",
                 "substructure": "SUBSTRUCTURE_COND_060", "channel": "CHANNEL_COND_061", "culvert": "CULVERT_COND_062"}
SEVERITY_ORDER = {"critical": 0, "severe": 1, "moderate": 2, "minor": 3, "not_stated": 4}
URGENCY_ORDER = {"immediate": 0, "asap": 1, "prioritize": 2, "schedule": 3, "not_stated": 4}
FILENAME_ID = re.compile(r"([A-Z])-(\d\d)-(\d\d\d)_(\w{3})_")


def norm(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).split())


def finding_id(source_sha: str, f: dict) -> str:
    key = f"{source_sha}|{f.get('component')}|{norm(f.get('quote', ''))}|{f.get('page')}"
    return "F-" + hashlib.sha1(key.encode()).hexdigest()[:10]


def verify_quote(quote: str, page: int | None, pages: dict[str, str], is_scan: bool) -> tuple[str, int | None]:
    """-> (status, page where found). status: verified | wrong_page | approximate | not_found | scan_check_visually"""
    if is_scan:
        return "scan_check_visually", page
    q = norm(quote)
    if not q:
        return "not_found", None
    normed = {int(k): norm(v) for k, v in pages.items()}
    if page in normed and q in normed[page]:
        return "verified", page
    for n, text in normed.items():
        if q in text:
            return "wrong_page", n
    # Tolerate small differences (hyphenation, line breaks, an abbreviation): most of the words must be there.
    words = q.split()
    best, best_page = 0.0, None
    for n, text in normed.items():
        tw = set(text.split())
        cov = sum(w in tw for w in words) / len(words)
        if cov > best:
            best, best_page = cov, n
    if best >= 0.85 and len(words) >= 4:
        return "approximate", best_page
    return "not_found", None


def report_date(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def load_decisions() -> dict[str, dict]:
    """Latest decision per finding id (the log is append-only; later entries win)."""
    latest: dict[str, dict] = {}
    if DECISIONS.exists():
        for line in DECISIONS.read_text().splitlines():
            if line.strip():
                d = json.loads(line)
                latest[d["finding_id"]] = d
    return latest


def resolve_bridge(result: dict, filename: str, by_key: dict[str, dict], by_sid: dict[str, dict]) -> tuple[dict | None, str, list[str]]:
    flags = []
    b = result.get("bridge") or {}
    from_content = None
    if b.get("bdept") and b.get("bin"):
        key = re.sub(r"[^A-Z0-9]", "", b["bdept"].upper()) + b["bin"].upper().strip()
        from_content = by_key.get(key)
    if not from_content and b.get("structure_number"):
        from_content = by_sid.get(b["structure_number"].strip().upper())
    m = FILENAME_ID.match(filename)
    from_name = by_key.get("".join(m.groups())) if m else None
    if from_content and from_name and from_content is not from_name:
        flags.append(f"Bridge in report ({b.get('bdept')}/{b.get('bin')}) differs from filename: check which is right")
    if from_content:
        return from_content, "report content (BR. DEPT. NO. + BIN)", flags
    if from_name:
        flags.append("Bridge identified from filename only: the report text didn't give a matching ID")
        return from_name, "filename", flags
    flags.append(f"Bridge not in the 200-bridge set (report says {b.get('bdept')}/{b.get('bin')})")
    return None, "none", flags


def compare_rating(component: str, rep_val: str | None, nbi_val: str, rep_date: date | None,
                   nbi_date: date | None) -> dict | None:
    rv, nv = (rep_val or "").strip().upper(), (nbi_val or "").strip().upper()
    if not rv or rv == nv:
        return None
    if not (rv.isdigit() and nv.isdigit()):
        kind = "applicability differs (N vs a rating)"
    elif rep_date and nbi_date and (rep_date.year, rep_date.month) > (nbi_date.year, nbi_date.month):
        kind = ("report newer and WORSE: NBI record may be out of date" if int(rv) < int(nv)
                else "report newer and better: repaired, or NBI not yet updated")
    elif rep_date and nbi_date and (rep_date.year, rep_date.month) == (nbi_date.year, nbi_date.month):
        kind = "same inspection, different value: extraction or NBI coding error"
    else:
        kind = "older report: NBI has changed since (for information)"
    return {"component": component, "report_rating": rv, "nbi_rating": nv, "kind": kind}


def mark_report_status(rows: list[dict]) -> None:
    """Which reports are current for each bridge. The latest routine inspection (or condition assessment) is the
    baseline; special and post-flood reports after it add to it. Older reports are superseded. A scanned copy of a
    text report (same bridge, date and type) is a duplicate: the text version is used."""
    reports: dict[str, dict[str, tuple]] = {}
    for r in rows:
        reports.setdefault(r["structure_number"], {})[r["report"]] = (r["report_date"], r["report_type"], r["is_scan"])
    status: dict[str, str] = {}
    for sid, reps in reports.items():
        dated = {n: v for n, v in reps.items() if v[0]}
        routine = [v[0] for v in dated.values() if v[1] in ("routine", "condition_assessment")]
        baseline = max(routine) if routine else (min(v[0] for v in dated.values()) if dated else None)
        text_keys = {(v[0], v[1]) for v in reps.values() if not v[2]}
        for n, (d, t, scan) in reps.items():
            if d is None or baseline is None:
                status[n] = "current"
            elif d < baseline:
                status[n] = "superseded by a newer routine inspection"
            elif scan and (d, t) in text_keys:
                status[n] = "duplicate: scanned copy of a text report"
            else:
                status[n] = "current"
    for r in rows:
        r["report_status"] = status.get(r["report"], "current")


def main() -> None:
    bridges = read_csv("DERIVED_bridges.csv")
    by_sid = {b["STRUCTURE_NUMBER_008"]: b for b in bridges}
    by_key = {b["STRUCTURE_NUMBER_008"][:9]: b for b in bridges}
    decisions = load_decisions()
    src_dir = ROOT / sys.argv[sys.argv.index("--dir") + 1] if "--dir" in sys.argv else EXTRACTIONS
    files = sorted(src_dir.glob("*.json"))
    if not files:
        sys.exit("No extractions yet. Run: .venv/bin/python llm/extract.py --sample")

    findings_rows, mismatch_rows, report_rows = [], [], []
    stats = Counter()
    cost = 0.0
    for fp in files:
        rec = json.loads(fp.read_text())
        name = Path(rec["source_file"]).name
        res = rec.get("result")
        cost += rec.get("est_cost_usd") or 0
        stats["reports"] += 1
        if not res:
            stats["unparsed"] += 1
            report_rows.append({"report": name, "status": "FAILED: output not valid JSON"})
            continue
        bridge, how, flags = resolve_bridge(res, name, by_key, by_sid)
        sid = bridge["STRUCTURE_NUMBER_008"] if bridge else ""
        rdate = report_date((res.get("inspection") or {}).get("date"))
        if not rdate:
            flags.append("No inspection date found in report")
        nbi_date = inspection_date(bridge["DATE_OF_INSPECT_090"]) if bridge else None
        is_scan = rec.get("is_scan", False)
        pages = rec.get("pages_text", {})

        # ratings vs NBI
        for comp, field in RATING_FIELDS.items():
            r = (res.get("ratings") or {}).get(comp) or {}
            val = r.get("value")
            if val is not None and not re.fullmatch(r"[0-9N]", str(val).strip().upper()):
                flags.append(f"Invalid {comp} rating '{val}'")
                continue
            if bridge:
                mm = compare_rating(comp, val, bridge[field], rdate, nbi_date)
                if mm:
                    qs, _ = verify_quote(r.get("quote") or "", r.get("page"), pages, is_scan)
                    mismatch_rows.append({"structure_number": sid, "bdept": f"{sid[0]}-{sid[1:3]}-{sid[3:6]}",
                                          "bin": sid[6:9], "report": name, "report_date": rdate,
                                          "nbi_inspection": nbi_date, **mm, "page": r.get("page"),
                                          "quote_check": qs, "source_label": rec["source_label"]})
                    stats["rating_mismatches"] += 1

        # findings
        for f in res.get("findings") or []:
            fid = finding_id(rec["source_sha256"], f)
            page = f.get("page")
            qstatus, found_page = verify_quote(f.get("quote", ""), page, pages, is_scan)
            problems = []
            if pages and page is not None and str(page) not in pages:
                problems.append(f"page {page} doesn't exist")
            if f.get("severity") not in SEVERITY_ORDER:
                problems.append(f"unknown severity '{f.get('severity')}'")
            if f.get("urgency") not in URGENCY_ORDER:
                problems.append(f"unknown urgency '{f.get('urgency')}'")
            if qstatus == "not_found":
                problems.append("quote not found in document")
            elif qstatus == "wrong_page":
                problems.append(f"quote is on page {found_page}, not {page}")
            stats[f"quote_{qstatus}"] += 1
            stats["findings"] += 1
            dec = decisions.get(fid, {})
            findings_rows.append({
                "finding_id": fid, "structure_number": sid,
                "bdept": f"{sid[0]}-{sid[1:3]}-{sid[3:6]}" if sid else (res.get("bridge") or {}).get("bdept"),
                "bin": sid[6:9] if sid else (res.get("bridge") or {}).get("bin"),
                "town": bridge["TOWN"] if bridge else (res.get("bridge") or {}).get("town"),
                "report": name, "report_date": rdate, "report_type": (res.get("inspection") or {}).get("type"),
                "report_status": "", "source_label": rec["source_label"], "is_scan": is_scan,
                "component": f.get("component"), "element": f.get("element"), "description": f.get("description"),
                "quantity": f.get("quantity"), "severity": f.get("severity"), "urgency": f.get("urgency"),
                "page": page, "quote": f.get("quote"), "quote_check": qstatus,
                "problems": "; ".join(problems), "report_flags": "; ".join(flags),
                "decision": dec.get("decision", "pending"), "decided_by": dec.get("by", ""),
                "decided_at": dec.get("at", ""), "decision_note": dec.get("note", ""),
                "model": rec.get("model"), "prompt_version": rec.get("prompt_version"),
                "source_sha256": rec["source_sha256"],
            })
        report_rows.append({"report": name, "bridge": sid or "not matched", "matched_by": how,
                            "findings": len(res.get("findings") or []), "flags": flags,
                            "synthetic": res.get("document_is_synthetic"), "notes": res.get("notes")})

    def write(name: str, rows: list[dict]) -> None:
        with open(OUT / name, "w", newline="", encoding="utf-8") as f:
            if rows:
                w = csv.DictWriter(f, fieldnames=list(rows[0]))
                w.writeheader()
                w.writerows(rows)

    mark_report_status(findings_rows)
    findings_rows.sort(key=lambda r: (URGENCY_ORDER.get(r["urgency"], 9), SEVERITY_ORDER.get(r["severity"], 9),
                                      r["bdept"] or "", r["finding_id"]))
    write("findings.csv", findings_rows)
    queue = [r for r in findings_rows
             if r["decision"] == "pending" and r["structure_number"] and r["report_status"] == "current"]
    write("review_queue.csv", queue)
    write("rating_mismatches.csv", mismatch_rows)
    summary = {"reports": stats["reports"], "unparsed": stats["unparsed"], "findings": stats["findings"],
               "quote_checks": {k[6:]: v for k, v in stats.items() if k.startswith("quote_")},
               "rating_mismatches": stats["rating_mismatches"],
               "mismatch_kinds": Counter(m["kind"] for m in mismatch_rows),
               "pending_review": len(queue), "decided": len(findings_rows) - len(queue),
               "est_llm_cost_usd": round(cost, 3), "reports_detail": report_rows}
    (OUT / "extraction_summary.json").write_text(json.dumps(summary, indent=1, default=str))

    # console
    checkable = stats["findings"] - stats["quote_scan_check_visually"]
    ok = stats["quote_verified"] + stats["quote_approximate"]
    print(f"{stats['reports']} reports, {stats['findings']} findings, est. LLM cost ${cost:.3f}")
    if checkable:
        print(f"Quotes found in source: {ok}/{checkable} ({ok / checkable:.0%}); "
              f"wrong page {stats['quote_wrong_page']}, not found {stats['quote_not_found']}, "
              f"scans to check visually {stats['quote_scan_check_visually']}")
    for r in report_rows:
        if r.get("flags") or r.get("status"):
            print(f"  {r['report']}: {r.get('status') or '; '.join(r['flags'])}")
    print(f"Rating mismatches vs NBI: {stats['rating_mismatches']}")
    for k, v in Counter(m["kind"] for m in mismatch_rows).most_common():
        print(f"  {v:>3}  {k}")
    print(f"Findings from superseded or duplicate reports (kept, not queued): "
          f"{sum(r['report_status'] != 'current' for r in findings_rows)}")
    print(f"Review queue: {len(queue)} pending ({sum(r['urgency'] == 'immediate' for r in queue)} immediate)")
    print("Next: python3 llm/review.py list")


if __name__ == "__main__":
    main()
