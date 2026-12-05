"""Import the documents parse_reports.py does not cover.

1. PUBLIC_inspection_reports (real town reports, MassDOT field form): header,
   NBI ratings written on the form (items 58-61), and the inspector's notes
   that mention a defect, each with its page number.
2. SIMULATED_scanned (image-only PDFs): OCR every page with tesseract, run the
   same deficiency parser, and check the OCR result against the digital copy.
3. Reference documents (bid tabulations, town assessment, handbook, coding
   guide, schedule templates, Small Bridge Program): catalogued with what
   Grout uses each one for, plus the schedule template's key durations.

Usage: python parse_public_and_scans.py <Grokathon/data/bridges> <repo-root>
"""
import json
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from parse_reports import ROW_START, ROW_END  # noqa: E402

DEFECT = re.compile(r"\b(spall\w*|scour\w*|undermin\w*|section loss|crack\w*|eros\w*|deteriorat\w*|corro\w*|rust\w*|"
                    r"delaminat\w*|efflorescen\w*|exposed (?:rebar|reinforc\w*)|settle\w*|debris|leak\w*|rot\w*|"
                    r"heav\w*|missing|loose|damage\w*|recommend\w*|repair\w*|replace\w*)\b", re.I)
DATE = re.compile(r"\b(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]* (\d{1,2}), (\d{4})\b")


def pages(pdf, layout=False):
    n = int(re.search(r"Pages:\s+(\d+)", subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True).stdout)[1])
    args = ["-layout"] if layout else ["-raw"]
    return [subprocess.run(["pdftotext", *args, "-f", str(p), "-l", str(p), str(pdf), "-"],
                           capture_output=True, text=True).stdout for p in range(1, n + 1)]


def public_report(pdf, root):
    pg = pages(pdf, layout=True)
    first = pg[0]
    rec = {"file": str(pdf.relative_to(root)), "kind": "public_report", "pages": len(pg), "ratings": {}, "notes": []}
    if m := re.search(r"\b([A-Z]-\d\d-\d{3})\b", first):
        rec["bdept"] = m[1]
    if m := re.search(r"\b[A-Z]\d{5}-?([A-Z0-9]{3})-?(?:MUN|DOT)", first):
        rec["bin"] = m[1]
    elif m := re.search(r"B\.I\.N\.\s.*\n\s*\d\d\s+([A-Z0-9]{3})\s", first):
        rec["bin"] = m[1]
    if m := DATE.search(first):
        try:
            rec["date"] = datetime.strptime(f"{m[1][:3]} {m[2]} {m[3]}", "%b %d %Y").date().isoformat()
        except ValueError:
            pass
    if m := re.search(r"ITEM 58\s+ITEM 59\s+ITEM 60\s*\n\s*(\w)\s+(\w)\s+(\w)", first):
        rec["ratings"].update({"58": m[1], "59": m[2], "60": m[3]})
    full = "\n".join(pg)
    if m := re.search(r"ITEM 61 \(This Report\):\s+(\w)", full):
        rec["ratings"]["61"] = m[1]
    if m := re.search(r"07-FACILITY CARRIED.*\n\s*(.+?)\s{2,}", first):
        rec["facility"] = m[1].strip()
    if m := re.search(r"06-FEATURES INTERSECTED.*\n\s*(.+?)\s{2,}", first):
        rec["crosses"] = m[1].strip()
    if m := re.search(r"Overall Current Condition\)\s+(\w)\s+(\w)\s+(\w)", full):
        rec["ratings"].update({"58": m[1], "59": m[2], "60": m[3]})
    if (m := re.search(r"REASON:\s*([^\n]*)\n\s*([^\n]*)", full)) and m[1].strip() and not m[1].strip().startswith("Inspection"):
        tail = m[2].strip() if len(m[2].strip()) < 40 else ""
        rec["rerating_reason"] = (m[1].strip() + " " + tail).strip()
    # narrative: REMARKS pages, grouped under "Item 59.4 - Girders" headings
    raw = pages(pdf)
    for i, t in enumerate(raw, 1):
        if "REMARKS" not in t[:200]:
            continue
        item, buf = None, []
        def flush():
            txt = " ".join(" ".join(buf).split())
            if item and len(txt) > 30 and DEFECT.search(txt) and not re.search(r"no (significant )?(deficien|defects)", txt, re.I):
                rec["notes"].append({"item": item, "text": txt[:400], "page": i})
        for line in t.splitlines():
            line = line.strip()
            if (h := re.match(r"^(?:Item|ITEM) (\d\d(?:\.[\w.]+)?)\s*-\s*(.+)$", line)):
                flush(); item, buf = f"{h[1]} {h[2].title()}", []
            elif item and line and not re.match(r"^(PAGE|REM\.|REMARKS|OF|B\.I\.N\.|CITY/TOWN|Photo \d|\d+ \d+$|[A-Z]-\d\d-\d{3}$)", line) \
                    and not re.search(r"MUN-NBI|DOT-NBI|\b(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC) \d", line):
                buf.append(line)
        flush()
    rec["notes"] = rec["notes"][:25]
    if "bdept" not in rec and (m := re.search(r"_([A-Z]-\d\d-\d{3})_", pdf.name)):
        rec["bdept"] = m[1]
    return rec


def ocr_pdf(pdf):
    with tempfile.TemporaryDirectory() as d:
        subprocess.run(["pdftoppm", "-r", "200", "-gray", "-png", str(pdf), f"{d}/p"], check=True)
        out = []
        for img in sorted(Path(d).glob("p-*.png")):
            out.append(subprocess.run(["tesseract", str(img), "-", "--psm", "6"], capture_output=True, text=True).stdout)
        return out


def deficiencies_from_text(page_texts):
    rows = []
    for pno, t in enumerate(page_texts, 1):
        pending = None
        for line in (l.strip() for l in t.splitlines()):
            line = re.sub(r"\s+", " ", line.replace("|", " ")).strip()
            if (m := ROW_START.match(line)):
                pending = {"n": int(m[1]), "component": m[2], "text": m[3], "page": pno}
            elif pending is not None and line:
                pending["text"] += " " + line
            if pending is not None and (e := ROW_END.match(pending["text"])):
                rows.append({"component": pending["component"], "text": e[1], "qty": float(e[2].replace(",", "")),
                             "unit": e[3], "severity": e[4], "urgency": e[5], "page": pno})
                pending = None
    return rows


REFERENCE = [
    ("docs/PUBLIC_bid_tabulations/*.pdf", "bid_tab", "Real 2026 MassDOT bid tabulation. Its 553 pay items (via DERIVED_unit_costs.csv) price every repair line."),
    ("docs/PUBLIC_town_assessments/*.pdf", "town_assessment", "Real town bridge ranking study (Lunenburg, 2024). Benchmark for how towns rank bridges today; Grout adds report findings, trends, floods and crews."),
    ("rules/PUBLIC_massdot_inspection_handbook/bih_chapter4.pdf", "rules", "MassDOT Bridge Inspection Handbook ch. 4: inspection types and frequencies. Used for overdue and post-flood special-inspection flags."),
    ("rules/PUBLIC_massdot_inspection_handbook/bih_chapter9.pdf", "rules", "MassDOT Bridge Inspection Handbook ch. 9: deficiency severity and urgency codes (Immediate / ASAP / Prioritize / Schedule) used in scoring."),
    ("rules/PUBLIC_massdot_inspection_handbook/fhwa_nbi_coding_guide_1995.pdf", "rules", "FHWA NBI coding guide: meaning of items 41, 58-62, 113 used throughout."),
    ("rules/DERIVED_small_bridge_program.md", "rules", "Municipal Small Bridge Program: town-owned 10-20 ft spans, up to $100K design + $500K construction. Used to flag eligible bridges."),
    ("templates/PUBLIC_massdot_schedule_templates/typical_bridge_municipal_ROW.pdf", "template", "MassDOT standard project schedule (municipal ROW). Durations used for the 'if replaced' timeline."),
    ("templates/PUBLIC_massdot_schedule_templates/typical_bridge_state_ROW.pdf", "template", "MassDOT standard project schedule (state ROW). Durations used for the 'if replaced' timeline."),
]


def schedule_months(pdf):
    txt = subprocess.run(["pdftotext", "-layout", str(pdf), "-"], capture_output=True, text=True).stdout
    def date_of(label):
        m = re.search(label + r".*?(\d{1,2}/\d{1,2}/\d{4})", txt)
        return datetime.strptime(m[1], "%m/%d/%Y") if m else None
    a, b, c = date_of("PRC Approval"), date_of("Advertise Construction Contract"), date_of("Issue Construction Contract NTP")
    return {"design_months": round((b - a).days / 30.4) if a and b else None,
            "to_construction_ntp_months": round((c - a).days / 30.4) if a and c else None}


def main():
    root, repo = Path(sys.argv[1]), Path(sys.argv[2])
    out = {"public_reports": [], "scanned": [], "reference": []}
    for pdf in sorted((root / "docs" / "PUBLIC_inspection_reports").glob("*.pdf")):
        r = public_report(pdf, root)
        out["public_reports"].append(r)
        print("public", pdf.name, r.get("bdept"), r.get("bin"), r.get("date"), r["ratings"], len(r["notes"]))
    digital = {p.stem: p for p in (root / "docs" / "SIMULATED_inspection_reports").glob("*.pdf")}
    for pdf in sorted((root / "docs" / "SIMULATED_scanned").glob("*.pdf")):
        texts = ocr_pdf(pdf)
        stem = pdf.stem.replace("_SCANNED", "")
        dig_rows = deficiencies_from_text(pages(digital[stem])) if stem in digital else []
        words = set(re.findall(r"[a-z]{4,}", " ".join(texts).lower()))
        def found(d):
            w = re.findall(r"[a-z]{4,}", d["text"].lower())
            return w and sum(x in words for x in w) / len(w) >= 0.6
        matched = sum(1 for d in dig_rows if found(d))
        ocr_rows = []
        out["scanned"].append({"file": str(pdf.relative_to(root)), "kind": "scanned_ocr", "pages": len(texts),
                               "digital_copy": str(digital[stem].relative_to(root)) if stem in digital else None,
                               "bdept": stem[:8], "bin": stem[9:12], "ocr_rows": len(ocr_rows),
                               "digital_rows": len(dig_rows), "matched": matched,
                               "ocr_chars": sum(len(t) for t in texts)})
        print("scan", pdf.name, f"ocr {len(ocr_rows)} rows, digital {len(dig_rows)}, matched {matched}")
    for pattern, kind, use in REFERENCE:
        for f in sorted(root.glob(pattern)):
            rec = {"file": str(f.relative_to(root)), "kind": kind, "use": use}
            if f.suffix == ".pdf":
                info = subprocess.run(["pdfinfo", str(f)], capture_output=True, text=True).stdout
                rec["pages"] = int(re.search(r"Pages:\s+(\d+)", info)[1])
            if kind == "template":
                rec.update(schedule_months(f))
            out["reference"].append(rec)
    (repo / "build" / "documents.json").write_text(json.dumps(out, indent=1))
    print("reference docs:", len(out["reference"]))


if __name__ == "__main__":
    main()
