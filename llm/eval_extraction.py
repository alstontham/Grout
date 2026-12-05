"""Measure how accurately Grok extracts reports, against ground truth parsed by plain code.

The SIMULATED reports share one fixed layout, so a regex parser reads them exactly. That gives a ground truth to
score the LLM against. Every scanned report also exists as a text PDF, so scans are scored too: this measures how
well Grok reads a noisy scan. (The PUBLIC reports have no ground truth: they're the real-world test.)

    .venv/bin/python llm/eval_extraction.py --score   # compare output/extractions with ground truth
    .venv/bin/python llm/eval_extraction.py --mock    # write ground truth as fake extractions to
                                                      # output/mock_extractions, to test checks.py offline
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path

import pypdf

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "data" / "bridges" / "docs"
EXTRACTIONS = ROOT / "output" / "extractions"
MOCK = ROOT / "output" / "mock_extractions"

ROW = re.compile(r"^(\d+) (DECK|SUPER|SUB|CHANNEL|CULVERT) / ")
TAIL = re.compile(r" (\d[\d,.]*) ?([A-Z]{1,3}) (Minor|Moderate|Severe|Critical) (Immediate|ASAP|Prioritize|Schedule)$")
HEAD = re.compile(r"^([A-Z]-\d\d-\d\d\d) (\w{3}) (.+?) ([A-Z0-9]{15}) ([A-Z]{3} \d\d, \d{4}) (\d\d)$", re.M)
RATING = re.compile(r"^(58|59|60|61|62) (DECK|SUPERSTRUCTURE|SUBSTRUCTURE|CHANNEL & CHANNEL PROTECTION|CULVERT) ([0-9N]) .*$", re.M)
COMP = {"DECK": "deck", "SUPER": "superstructure", "SUB": "substructure", "CHANNEL": "channel", "CULVERT": "culvert",
        "58": "deck", "59": "superstructure", "60": "substructure", "61": "channel", "62": "culvert"}


def parse_simulated(path: Path) -> tuple[dict, dict[str, str]]:
    pages = {str(i): (p.extract_text() or "") for i, p in enumerate(pypdf.PdfReader(str(path)).pages, 1)}
    t = pages["1"]
    h = HEAD.search(t)
    if not h:
        raise ValueError(f"Not the simulated layout: {path.name}")
    head_type = t.split("FORMAT)", 1)[1].strip().splitlines()[0].upper()
    itype = "post_flood" if "FLOOD" in head_type else "special" if "SPECIAL" in head_type else "routine"
    ratings = {c: {"value": None, "page": None, "quote": None} for c in ["deck", "superstructure", "substructure", "channel", "culvert"]}
    for m in RATING.finditer(t):
        ratings[COMP[m.group(1)]] = {"value": m.group(3), "page": 1, "quote": m.group(0).strip()}
    rows: list[str] = []
    for line in t.split("SEVERITY URGENCY", 1)[1].split("Severity:", 1)[0].strip().splitlines():
        if ROW.match(line):
            rows.append(line)
        elif rows:
            rows[-1] += " " + line
    findings = []
    for r in rows:
        m, tail = ROW.match(r), TAIL.search(r)
        desc = r[m.end(): tail.start()].strip()
        findings.append({"component": COMP[m.group(2)], "element": "", "description": desc,
                         "quantity": f"{tail.group(1)} {tail.group(2)}", "severity": tail.group(3).lower(),
                         "urgency": tail.group(4).lower(), "quote": desc[:250], "page": 1})
    result = {
        "bridge": {"bdept": h.group(1), "bin": h.group(2), "structure_number": h.group(4), "town": h.group(3).title(),
                   "facility_carried": None},
        "inspection": {"date": datetime.strptime(h.group(5).title(), "%b %d, %Y").date().isoformat(), "type": itype},
        "ratings": ratings, "findings": findings, "recommendations": [], "document_is_synthetic": True,
        "notes": "GROUND TRUTH from regex parser",
    }
    return result, pages


def truth_source(extraction_file: Path, source_file: str) -> Path | None:
    """Text PDF holding the ground truth for an extraction (a scan maps to its text twin)."""
    src = ROOT / source_file
    if "SIMULATED_scanned" in source_file:
        twin = DOCS / "SIMULATED_inspection_reports" / src.name.replace("_SCANNED", "")
        return twin if twin.exists() else None
    return src if src.parent.name.startswith("SIMULATED_inspection_reports") else None


def qty_key(q: str | None) -> str:
    m = re.search(r"(\d[\d,.]*)\s*([A-Za-z]{1,3})", q or "")
    return f"{m.group(1).replace(',', '')}{m.group(2).upper()}" if m else ""


def words(s: str) -> set[str]:
    return set(re.findall(r"[a-z]{3,}", (s or "").lower()))


def match_findings(truth: list[dict], got: list[dict]) -> list[tuple[dict, dict | None]]:
    remaining = list(got)
    pairs = []
    for t in truth:
        best, best_score = None, 0.0
        for g in remaining:
            if g.get("component") != t["component"]:
                continue
            score = 1.0 if qty_key(g.get("quantity")) == qty_key(t["quantity"]) else 0.0
            tw = words(t["description"])
            score += len(tw & words(g.get("description", "") + " " + g.get("quote", ""))) / max(len(tw), 1)
            if score > best_score:
                best, best_score = g, score
        if best is not None and best_score >= 0.6:
            remaining.remove(best)
            pairs.append((t, best))
        else:
            pairs.append((t, None))
    return pairs


def score() -> None:
    files = sorted(EXTRACTIONS.glob("*.json"))
    tot = {"reports": 0, "id_ok": 0, "date_ok": 0, "ratings": 0, "ratings_ok": 0, "truth_findings": 0,
           "found": 0, "extra": 0, "severity_ok": 0, "urgency_ok": 0}
    by_kind = {"text": dict(tot), "scan": dict(tot)}
    rows = []
    for fp in files:
        rec = json.loads(fp.read_text())
        src = truth_source(fp, rec["source_file"])
        if not src or not rec.get("result"):
            continue
        truth, _ = parse_simulated(src)
        got = rec["result"]
        k = by_kind["scan" if rec.get("is_scan") else "text"]
        k["reports"] += 1
        gb = got.get("bridge") or {}
        k["id_ok"] += (gb.get("bdept"), (gb.get("bin") or "").upper()) == (truth["bridge"]["bdept"], truth["bridge"]["bin"])
        k["date_ok"] += (got.get("inspection") or {}).get("date") == truth["inspection"]["date"]
        for c, tv in truth["ratings"].items():
            k["ratings"] += 1
            k["ratings_ok"] += str(((got.get("ratings") or {}).get(c) or {}).get("value") or "").upper() == (tv["value"] or "")
        pairs = match_findings(truth["findings"], got.get("findings") or [])
        found = [(t, g) for t, g in pairs if g]
        k["truth_findings"] += len(pairs)
        k["found"] += len(found)
        k["extra"] += len(got.get("findings") or []) - len(found)
        k["severity_ok"] += sum(t["severity"] == g.get("severity") for t, g in found)
        k["urgency_ok"] += sum(t["urgency"] == g.get("urgency") for t, g in found)
        missed = [t["description"][:50] for t, g in pairs if not g]
        rows.append({"report": Path(rec["source_file"]).name, "found": f"{len(found)}/{len(pairs)}", "missed": missed})
    if not any(v["reports"] for v in by_kind.values()):
        sys.exit("No extractions of SIMULATED reports to score yet. Run llm/extract.py first.")

    def pct(a, b):
        return f"{a / b:.0%} ({a}/{b})" if b else "n/a"

    out = {}
    for kind, k in by_kind.items():
        if not k["reports"]:
            continue
        out[kind] = {
            "reports": k["reports"], "bridge_id": pct(k["id_ok"], k["reports"]), "date": pct(k["date_ok"], k["reports"]),
            "ratings": pct(k["ratings_ok"], k["ratings"]), "findings_found (recall)": pct(k["found"], k["truth_findings"]),
            "extra_findings": k["extra"], "severity_correct": pct(k["severity_ok"], k["found"]),
            "urgency_correct": pct(k["urgency_ok"], k["found"]),
        }
        print(f"\n{kind.upper()} reports ({k['reports']})")
        for key, v in out[kind].items():
            if key != "reports":
                print(f"  {key:<26} {v}")
    misses = [r for r in rows if r["missed"]]
    if misses:
        print("\nMissed findings:")
        for r in misses:
            print(f"  {r['report']}: {r['missed']}")
    (ROOT / "output" / "extraction_accuracy.json").write_text(json.dumps({"summary": out, "per_report": rows}, indent=1))
    print(f"\nWrote {ROOT / 'output' / 'extraction_accuracy.json'}")


def mock() -> None:
    """Ground truth written in the extraction format: lets checks.py and review.py be tested without an API key."""
    import hashlib
    MOCK.mkdir(parents=True, exist_ok=True)
    n = 0
    for src in sorted(DOCS.glob("SIMULATED_inspection_reports*/*.pdf")):
        result, pages = parse_simulated(src)
        (MOCK / f"{src.stem}.json").write_text(json.dumps({
            "source_file": str(src.relative_to(ROOT)), "source_label": "SIMULATED",
            "source_sha256": hashlib.sha256(src.read_bytes()).hexdigest(), "is_scan": False,
            "prompt_version": "mock", "model": "ground-truth-parser (NOT an LLM: pipeline test only)",
            "temperature": None, "extracted_at": None, "usage": {}, "est_cost_usd": 0,
            "result": result, "raw_if_unparsed": None, "pages_text": pages}, indent=1))
        n += 1
    print(f"Wrote {n} mock extractions to {MOCK.relative_to(ROOT)}. Test with: python3 llm/checks.py --dir {MOCK.relative_to(ROOT)}")


if __name__ == "__main__":
    if "--score" in sys.argv:
        score()
    elif "--mock" in sys.argv:
        mock()
    else:
        print(__doc__)
