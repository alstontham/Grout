"""Extract structured findings from MassDOT-format inspection report PDFs.

Reads every PDF under <data>/docs/SIMULATED_inspection_reports and
SIMULATED_inspection_reports_prior, page by page, and pulls out:
  - header (BR. DEPT. NO., BIN, town, structure no., inspection type and date)
  - NBI condition ratings as written in the report (items 58-62)
  - every row of the deficiency table, with the page it came from
  - recommendations

Real town reports (PUBLIC_inspection_reports) are scanned forms with a
different layout; they are listed as linked documents, not parsed.

Usage: python parse_reports.py <path-to-Grokathon/data/bridges> <out.json>
"""
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

SEV = "(Minor|Moderate|Severe|Critical)"
URG = "(Immediate|ASAP|Prioritize|Schedule)"
UNIT = "(SF|LF|EA|CY|SY|FT|LS|%)"
ROW_START = re.compile(r"^(\d+) (DECK|SUPER|SUB|CHANNEL|CULVERT|APPR\w*|OTHER|JOINTS?|RAIL\w*) / (.*)$")
ROW_END = re.compile(rf"^(.*?)\s*(\d[\d,\.]*) {UNIT} {SEV} {URG}$")
RATING = re.compile(r"^(58|59|60|61|62) (DECK|SUPERSTRUCTURE|SUBSTRUCTURE|CHANNEL & CHANNEL PROTECTION|CULVERT) (\w) ")
HDR = re.compile(r"^([A-Z]-\d\d-\d{3}) (\w{3}) (.+?) ([A-Z0-9]{12,15}) ([A-Z]{3} \d\d, \d{4}) (\d\d)$")


def page_text(pdf: Path, page: int) -> list[str]:
    out = subprocess.run(["pdftotext", "-raw", "-f", str(page), "-l", str(page), str(pdf), "-"],
                         capture_output=True, text=True).stdout
    lines = [l.strip() for l in out.splitlines()]
    # drop watermark fragments ("SYNTHETIC", "- NO", "T", "A", ...)
    return [l for l in lines if l and not re.fullmatch(r"(SYNTHETIC|- ?NO|REAL|INSPECTIO|[A-Z]{1,2}|N)", l)]


def n_pages(pdf: Path) -> int:
    info = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True).stdout
    return int(re.search(r"Pages:\s+(\d+)", info).group(1))


def split_element(text: str, known: list[str]) -> tuple[str, str]:
    for k in sorted(known, key=len, reverse=True):
        if text.startswith(k + " "):
            return k, text[len(k) + 1:]
    return "", text


def parse(pdf: Path, root: Path) -> dict:
    rep = {"file": str(pdf.relative_to(root)), "ratings": {}, "deficiencies": [], "recommendations": []}
    pages = [page_text(pdf, p) for p in range(1, n_pages(pdf) + 1)]
    full = " ".join(" ".join(p) for p in pages)
    # element names as they appear in remarks: "Wearing surface: Potholes ... (approximately"
    known = set(re.findall(r"(?:^|\. |condition\. )([A-Z][a-z][\w/ ]{2,30}?): ", full))
    for pno, lines in enumerate(pages, 1):
        pending = None
        in_recs = False
        for line in lines:
            if "INSPECTION" in line and line.isupper() and "TYPE" not in rep and ("ROUTINE" in line or "SPECIAL" in line):
                rep["type"] = line.replace(" INSPECTION", "").title()
            if (m := HDR.match(line)):
                rep.update(bdept=m[1], bin=m[2], town=m[3].title(), structure_no=m[4],
                           date=datetime.strptime(m[5].title(), "%b %d, %Y").date().isoformat())
            if (m := RATING.match(line)):
                rep["ratings"][m[1]] = m[3]
            if line.startswith("RECOMMENDATIONS"):
                in_recs = True
                continue
            if in_recs and line.startswith("•"):
                rep["recommendations"].append(line.lstrip("• ").strip())
            elif in_recs and rep["recommendations"] and not line.startswith(("SIMULATED", "PHOTO", "SKETCH")):
                rep["recommendations"][-1] += " " + line
            if line.startswith(("SIMULATED report", "PHOTO LOG")):
                in_recs = False
            if (m := ROW_START.match(line)):
                pending = {"n": int(m[1]), "component": m[2], "text": m[3], "page": pno}
            elif pending is not None:
                pending["text"] += " " + line
            if pending is not None and (e := ROW_END.match(pending["text"])):
                body = e[1].strip()
                element, desc = split_element(body, list(known))
                rep["deficiencies"].append({
                    "component": pending["component"], "element": element, "description": desc,
                    "qty": float(e[2].replace(",", "")), "unit": e[3], "severity": e[4], "urgency": e[5],
                    "page": pending["page"]})
                pending = None
    return rep


def main():
    root = Path(sys.argv[1])
    out = []
    for sub in ["SIMULATED_inspection_reports", "SIMULATED_inspection_reports_prior"]:
        for pdf in sorted((root / "docs" / sub).glob("*.pdf")):
            r = parse(pdf, root)
            r["cycle"] = "prior" if sub.endswith("prior") else "latest"
            out.append(r)
    Path(sys.argv[2]).write_text(json.dumps(out, indent=1))
    nd = sum(len(r["deficiencies"]) for r in out)
    bad = [r["file"] for r in out if "bdept" not in r]
    print(f"{len(out)} reports, {nd} deficiencies; header misses: {bad}")


if __name__ == "__main__":
    main()
