"""Build web/data.js for the Grout dashboard from the risk model and the LLM findings.

    python3 pipeline/build_dashboard.py

Sources of truth (decide score, rank and tier):
  output/risk_scores.json   bridge_risk model: gates, 100 x likelihood x consequence, approved findings
  output/findings.csv       Grok-extracted findings with checks and review decisions (llm/checks.py)
  output/rating_mismatches.csv, extraction_summary.json, extraction_accuracy.json, validation.json, explanations.json
Display only (never affect the score): rating history, element condition states, recent floods, work orders,
planning-level repair costs and crew suggestions. The cost and crew rules come from the original Grout pipeline
(legacy/grout_pipeline/build.py), now driven by the LLM findings and the model's ranking.
Standard library only.
"""
from __future__ import annotations

import csv
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bridge_risk"))
sys.path.insert(0, str(ROOT / "pipeline"))
import steps as steps_mod  # noqa: E402
from model import DATA_DIR, MA_COUNTIES, inspection_date, load_config, config_hash, number, rating, read_csv  # noqa: E402

OUT = ROOT / "output"
WEB = ROOT / "web"
DOCS = DATA_DIR / "docs"
TODAY = date(2026, 12, 5)

STATUS_TXT = {"A": "Open", "B": "Open, pending action", "D": "Open with temporary shoring", "E": "Temporary structure",
              "K": "Closed", "P": "Posted for load", "R": "Posted (other)"}
SEV_TITLE = {"critical": "Critical", "severe": "Severe", "moderate": "Moderate", "minor": "Minor", "not_stated": "Not stated"}
URG_TITLE = {"immediate": "Immediate", "asap": "ASAP", "prioritize": "Prioritize", "schedule": "Schedule", "not_stated": "Not stated"}
BANDS = [  # label, minimum score (Immediate tier is always "Act now", whatever its score)
    ("High", 50), ("Watch", 30), ("Routine", 0)]

# Planning-level cost rules from the Grout pipeline: (regex on description, $/unit, basis). None = derived below.
# NBI Item 75A: type of work proposed (FHWA Recording and Coding Guide)
WORK_75A = {"31": "Replace bridge (load capacity or geometry)", "32": "Replace bridge (road relocation)",
            "33": "Widen bridge", "34": "Widen and rehabilitate or replace deck", "35": "Rehabilitate bridge (deterioration or strength)",
            "36": "Rehabilitate deck (incidental widening)", "37": "Replace deck", "38": "Other structural work"}

COST_RULES = [
    (r"undermining|scour", None, "156.1 Crushed stone for bridge foundations @ ${p156}/TON x 2 TON/LF + assumed $300/LF placement"),
    (r"invert rusted through|voids", 2500, "Assumed $2,500/LF emergency invert repair + void fill"),
    (r"invert|culvert", 400, "Assumed $400/LF culvert invert lining"),
    (r"pier cap spall|bridge seat|spall", 62, "909.5 Rapid-hardening cementitious repair @ $5,000/CY, 4 in. depth ≈ $62/SF"),
    (r"potholes|delaminated patches|wearing surface", 6, "451 HMA for patching @ $339/TON, 3 in. ≈ $6/SF"),
    (r"partial-depth deck repair", 62, "909.5 Rapid-hardening cementitious repair ≈ $62/SF"),
    (r"joint seal", 45, "482.31 Sawing and sealing joints at bridges @ $45/FT"),
    (r"100% section loss|section loss", 7500, "107.970 Structural steel repairs @ $50/LB x ~150 LB per location"),
    (r"bearings frozen|bearing", 12500, "106.88 Jacking and shoring @ $10,000/EA + 913.21 anchor bolt action @ $2,500/EA"),
    (r"rusted-through bolts|diaphragm", 1500, "Assumed $1,500/connection (no matching 2026 bid item)"),
    (r"paint system|corrosion", 85, "Assumed $85/LF spot clean & paint"),
    (r"railing", 38, "620.13 Guardrail TL-3 @ $37.50/FT (proxy for bridge rail repair)"),
    (r"map cracking|vertical cracks", 12, "Assumed $12/unit crack sealing/epoxy injection"),
    (r"wingwall rotation", 400, "691 Stone wall removed and rebuilt @ $400/FT (proxy)"),
    (r"bank erosion", 150, "Assumed $150/LF bank stabilization"),
    (r"debris accumulation", 3000, "Assumed $3,000/event debris removal"),
    (r"posting required|load rating", 6115, "Posting signs + re-rating: assumed ≈ $6,000"),
    (r"graffiti|sign", 500, "Assumed $500"),
]
MARKUP = 1.30


def load_json(path: Path, default):
    return json.loads(path.read_text()) if path.exists() else default


def load_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def latlon(lat: str, lon: str) -> tuple[float, float]:
    lat, lon = str(lat).zfill(8), str(lon).zfill(9)
    d = int(lat[:2]) + int(lat[2:4]) / 60 + int(lat[4:]) / 100 / 3600
    o = int(lon[:3]) + int(lon[3:5]) / 60 + int(lon[5:]) / 100 / 3600
    return round(d, 5), round(-o, 5)


def qty_unit(q: str | None) -> tuple[float, str]:
    m = re.search(r"(\d[\d,]*\.?\d*)\s*([A-Za-z]{1,4})?", q or "")
    return (float(m.group(1).replace(",", "")), (m.group(2) or "").upper()) if m else (0.0, "")


def band(b: dict) -> str:
    if b["tier"] == "Immediate":
        return "Act now"
    return next(label for label, lo in BANDS if b["score"] >= lo)


def doc_index() -> dict[str, str]:
    """PDF filename -> path relative to the data pack (docs/<folder>/<file>), for source links."""
    return {p.name: str(p.relative_to(DATA_DIR)) for p in DOCS.glob("*/*.pdf")}


def extraction_index() -> dict[str, dict]:
    idx = {}
    for fp in (OUT / "extractions").glob("*.json"):
        rec = json.loads(fp.read_text())
        res = rec.get("result") or {}
        idx[Path(rec["source_file"]).name] = {
            "model": rec.get("model"), "prompt_version": rec.get("prompt_version"), "at": rec.get("extracted_at"),
            "n": len(res.get("findings") or []), "ok": bool(res), "bdept": (res.get("bridge") or {}).get("bdept"),
            "bin": (res.get("bridge") or {}).get("bin"), "date": (res.get("inspection") or {}).get("date"),
            "type": (res.get("inspection") or {}).get("type"), "cost": rec.get("est_cost_usd") or 0}
    return idx


FILENAME_ID = re.compile(r"([A-Z]-\d\d-\d\d\d)_(\w{3})_")


STEP_LOG: dict = {}


def main() -> None:
    global STEP_LOG
    STEP_LOG = steps_mod.latest_steps()
    cfg = load_config()
    scores = load_json(OUT / "risk_scores.json", None)
    if not scores:
        sys.exit("Run python3 bridge_risk/run.py first.")
    model = {b["structure_number"]: b for b in scores["bridges"]}
    nbi = {r["STRUCTURE_NUMBER_008"]: r for r in read_csv("DERIVED_bridges.csv")}
    docs = doc_index()
    extracted = extraction_index()
    pdf_names = {p.name for p in (ROOT / "data" / "bridges" / "docs").glob("*/*.pdf")}  # everything extract.py --all reads
    findings = load_rows(OUT / "findings.csv")
    mismatches = load_rows(OUT / "rating_mismatches.csv")
    explanations = load_json(OUT / "explanations.json", {})
    validation = load_json(OUT / "validation.json", {})
    accuracy = load_json(OUT / "extraction_accuracy.json", {}).get("summary", {})

    # ---- display-only data
    hist = defaultdict(list)
    for r in read_csv("DERIVED_rating_history.csv"):
        hist[r["CURRENT_STRUCTURE_NUMBER_008"]].append({
            "year": int(r["NBI_YEAR"]), "deck": rating(r["DECK_COND_058"]), "super": rating(r["SUPERSTRUCTURE_COND_059"]),
            "sub": rating(r["SUBSTRUCTURE_COND_060"]), "channel": rating(r["CHANNEL_COND_061"]), "culvert": rating(r["CULVERT_COND_062"])})
    elems = defaultdict(list)
    for r in read_csv("DERIVED_elements.csv"):
        if number(r["ELEMENT_NO"], 9999) < 1000:
            elems[r["STRUCTURE_NUMBER_008"]].append({"no": int(number(r["ELEMENT_NO"])), "name": r["ELEMENT_NAME"],
                                                     "qty": number(r["TOTAL_QTY"]),
                                                     "cs": [number(r[c]) for c in ("CS1_GOOD", "CS2_FAIR", "CS3_POOR", "CS4_SEVERE")]})
    floods = defaultdict(list)
    for r in read_csv("PUBLIC_storm_events.csv"):
        if any(k in r["EVENT_TYPE"] for k in ("Flood", "Heavy Rain")):
            try:
                d = datetime.strptime(r["BEGIN_DATE_TIME"], "%d-%b-%y %H:%M:%S").date()
            except ValueError:
                continue
            for county in MA_COUNTIES.values():
                if county in r["CZ_NAME"].upper().split() or r["CZ_NAME"].upper() == county:
                    floods[county].append({"date": d.isoformat(), "type": r["EVENT_TYPE"], "zone": r["CZ_NAME"].title()})
    work = defaultdict(list)
    emergencies = Counter()
    for r in read_csv("SIMULATED_work_orders.csv"):
        if r["STATUS"] in ("Open", "Scheduled", "Deferred - winter"):
            work[r["STRUCTURE_NUMBER_008"]].append({"id": r["WORK_ORDER_ID"], "type": r["WORK_TYPE"], "status": r["STATUS"],
                                                    "opened": r["DATE_OPENED"], "crew": r["CREW"]})
        if r["CATEGORY"] == "Emergency" and r["DATE_OPENED"] >= "2024-12-01":
            emergencies[r["STRUCTURE_NUMBER_008"]] += 1
    crews = read_csv("SIMULATED_crews_calendar.csv")
    units = read_csv("DERIVED_unit_costs.csv")
    p156 = next(number(u["low_bid_unit"]) for u in units if u["item_no"].startswith("156.1"))
    rules = [(re.compile(rx, re.I), rate if rate is not None else 2 * p156 + 300, basis.replace("{p156}", f"{p156:,.0f}"))
             for rx, rate, basis in COST_RULES]
    projects = read_csv("DERIVED_projects.csv")

    # ---- findings per bridge
    f_by = defaultdict(list)
    for f in findings:
        if f["structure_number"]:
            f_by[f["structure_number"]].append(f)
    mm_by = defaultdict(list)
    for m in mismatches:
        mm_by[m["structure_number"]].append(m)

    out = []
    for sid, m in model.items():
        row = nbi[sid]
        lat, lon = latlon(row["LAT_016"], row["LONG_017"])
        county = MA_COUNTIES.get(row["COUNTY_CODE_003"].zfill(3), "")
        facts = m["facts"]
        status = facts["status_041"]
        ratings = {k: row[c] for k, c in [("deck", "DECK_COND_058"), ("super", "SUPERSTRUCTURE_COND_059"),
                   ("sub", "SUBSTRUCTURE_COND_060"), ("channel", "CHANNEL_COND_061"), ("culvert", "CULVERT_COND_062")]}
        nums = [rating(v) for v in ratings.values() if rating(v) is not None]

        # findings: current reports only on the main list; older ones counted
        fs = f_by.get(sid, [])
        current = [f for f in fs if f["report_status"] == "current"]
        ui_findings = []
        for f in current:
            q, unit = qty_unit(f["quantity"])
            ui_findings.append({
                "finding_id": f["finding_id"], "component": f["component"], "element": f["element"],
                "description": f["description"], "quantity": f["quantity"], "qty": q, "unit": unit,
                "severity": SEV_TITLE.get(f["severity"], f["severity"]), "urgency": URG_TITLE.get(f["urgency"], f["urgency"]),
                "page": int(f["page"]) if f["page"].isdigit() else None, "file": docs.get(f["report"], ""),
                "report_date": f["report_date"], "report_type": (f["report_type"] or "").replace("_", " ").title(),
                "quote": f["quote"], "quote_check": f["quote_check"], "problems": f["problems"],
                "decision": f["decision"], "decided_by": f["decided_by"], "decided_at": f["decided_at"],
                "decision_note": f["decision_note"], "source_label": f["source_label"], "is_scan": f["is_scan"] == "True",
                "model": f["model"]})
        sev_rank = {"Critical": 0, "Severe": 1, "Moderate": 2, "Minor": 3, "Not stated": 4}
        ui_findings.sort(key=lambda f: ({"approve": 0, "pending": 1, "reject": 2}.get(f["decision"], 1), sev_rank.get(f["severity"], 9)))

        # reports for this bridge: every PDF in the pack that names it, with extraction status
        key = sid[:9]
        bridge_docs = []
        for name, rel in docs.items():
            mt = FILENAME_ID.match(name)
            ex = extracted.get(name)
            named = (mt and (mt.group(1).replace("-", "") + mt.group(2)) == key) or \
                    (ex and ex["bdept"] and (ex["bdept"].replace("-", "") + (ex["bin"] or "").upper()) == key)
            if not named:
                continue
            status_txt = "not extracted yet"
            if ex:
                st = next((f["report_status"] for f in fs if f["report"] == name), "current")
                status_txt = f"{ex['n']} findings extracted by {ex['model']}" + ("" if st == "current" else f" · {st}")
            bridge_docs.append({"file": rel, "label": rel.split("/")[1].split("_")[0], "extracted": bool(ex),
                                "date": ex["date"] if ex else None, "status": status_txt, "scan": "SCANNED" in name})
        bridge_docs.sort(key=lambda d: d["file"])

        # notes ("what Grout noticed"): model gates and flags, report checks, display facts
        notes = [{"level": "high", "text": g} for g in m["gates"]]
        for x in mm_by.get(sid, []):
            if "WORSE" in x["kind"] or "same inspection" in x["kind"]:
                notes.append({"level": "high" if "WORSE" in x["kind"] else "med",
                              "text": f"{x['component'].title()}: report rates {x['report_rating']}, NBI says {x['nbi_rating']} ({x['kind']})",
                              "file": docs.get(x["report"], ""), "page": x["page"]})
        pending = [f for f in ui_findings if f["decision"] == "pending"]
        if pending:
            hot = sum(f["severity"] in ("Critical", "Severe") or f["urgency"] == "Immediate" for f in pending)
            notes.append({"level": "high" if hot else "med",
                          "text": f"{len(pending)} report finding(s) awaiting engineer review"
                                  + (f", {hot} critical/severe or immediate" if hot else "")
                                  + ". They don't affect the score until approved."})
        for f in ui_findings:
            if f["problems"]:
                notes.append({"level": "med", "text": f"Check before approving: {f['description'][:60]} ({f['problems']})",
                              "file": f["file"], "page": f["page"]})
            if f["urgency"] == "Immediate" and f["severity"] in ("Minor", "Not stated"):
                notes.append({"level": "med", "text": f"Report marks a {f['severity'].lower()} item as Immediate "
                              f"('{f['description'][:45]}'): likely a data-entry error, confirm with the inspector",
                              "file": f["file"], "page": f["page"]})
        if facts["floods_since_inspection"] and facts["scour_113"]:
            notes.append({"level": "high" if (facts["scour_113"] or "9").isdigit() and int(facts["scour_113"]) <= 5 else "med",
                          "text": f"{facts['floods_since_inspection']} flood event(s) in {facts['county']} County since the last "
                                  "inspection: post-flood scour check recommended"})
        if status in ("P", "R", "B"):
            notes.append({"level": "med", "text": f"NBI status: {STATUS_TXT[status]}"})
        for fl in m["flags"]:
            notes.append({"level": "info", "text": fl})
        last = inspection_date(row["DATE_OF_INSPECT_090"])
        for d in bridge_docs:
            if d["date"]:
                try:
                    last = max(last, date.fromisoformat(d["date"])) if last else date.fromisoformat(d["date"])
                except ValueError:
                    pass
        freq = int(number(row["INSPECT_FREQ_MONTHS_091"], 24)) or 24
        due = last + timedelta(days=int(freq * 30.44)) if last else None
        overdue = (TODAY - due).days if due else 0
        if due and overdue > 0:
            notes.append({"level": "med" if overdue > 365 else "info",
                          "text": f"Inspection past due by {overdue // 30} months (last {last:%b %Y}, {freq}-month cycle)"})
        span = number(row["MAX_SPAN_LEN_MT_048"])
        if row["OWNER_022"] in ("02", "03", "04") and 3.05 <= span <= 6.1 and (row["BRIDGE_CONDITION"] == "P" or status in ("P", "R")):
            notes.append({"level": "info", "text": f"Town-owned {span:.1f} m span: candidate for the Municipal Small Bridge "
                          "Program (up to $100K design + $500K construction)", "file": "rules/DERIVED_small_bridge_program.md"})
        bdept = m["bdept"]
        for p in projects:
            if bdept in p["description"]:
                notes.append({"level": "info", "text": f"Existing MassDOT project {p['project_id']} ({p['project_status']}): "
                              f"{p['description'][:90]}"})

        # planning-level costs and crew from current, non-rejected findings (display only)
        active = [f for f in ui_findings if f["decision"] != "reject"]
        cost_lines = []
        for f in active:
            for rx, rate, basis in rules:
                if rx.search(f["description"]) and f["qty"]:
                    cost_lines.append({"item": f"{f['element'] or f['component']}: {f['description'][:70]}", "qty": f["qty"],
                                       "unit": f["unit"], "rate": rate, "amount": round(rate * f["qty"]), "basis": basis,
                                       "status": f["decision"]})
                    break
        repair = round(sum(c["amount"] for c in cost_lines) * MARKUP)
        # MassDOT's own improvement estimate from the NBI (Items 94-97, reported in $1,000s): every bridge, no report needed
        k = lambda col: round(number(row.get(col)) or 0) * 1000
        nbi_cost = ({"total": k("TOTAL_IMP_COST_096"), "bridge": k("BRIDGE_IMP_COST_094"), "roadway": k("ROADWAY_IMP_COST_095"),
                     "year": row.get("YEAR_OF_IMP_097") or "", "work_code": row.get("WORK_PROPOSED_075A") or "",
                     "work": WORK_75A.get(row.get("WORK_PROPOSED_075A") or "", "")}
                    if k("TOTAL_IMP_COST_096") else None)
        crew_out = None
        if active or m["tier"] == "Immediate":
            prefix = "D6" if m["cluster"] == "Greater Boston" else "D1"
            dc = [c for c in crews if c["CREW"].startswith(prefix)]
            structural = any(re.search(r"section loss|bearing|undermin|scour|invert|posting", f["description"], re.I)
                             and f["severity"] in ("Severe", "Critical") for f in active)
            imm_finding = any(f["urgency"] == "Immediate" and f["severity"] not in ("Minor", "Not stated") for f in active)
            immediate = m["tier"] == "Immediate" or imm_finding
            if structural or immediate:
                crew = next(c for c in dc if "CONTRACTOR" in c["CREW"])
            else:
                crew = sorted((c for c in dc if "CONTRACTOR" not in c["CREW"]), key=lambda c: c["BOOKED_THROUGH"])[0]
            start = max(TODAY, date.fromisoformat(crew["BOOKED_THROUGH"]) + timedelta(days=1))
            note = ""
            if immediate:
                start, note = TODAY, ("Immediate tier: on-call contractor, emergency mobilization" if m["tier"] == "Immediate"
                                      else "Immediate finding awaiting review: on-call contractor on standby once approved")
            elif "CONTRACTOR" not in crew["CREW"] and any(f["component"] == "deck" for f in active) and (start.month == 12 or start.month <= 3):
                start = date(start.year if start.month <= 3 else start.year + 1, 4, 1)
                note = "Deck/joint work blocked Dec 1–Mar 31; earliest Apr 1"
            crew_out = {"crew": crew["CREW"], "size": int(number(crew["CREW_SIZE"])), "start": start.isoformat(),
                        "note": note, "can_do": crew["CAN_DO"]}

        exp = explanations.get(sid)
        out.append({
            "steps": {k: {kk: v.get(kk) for kk in ("decision", "by", "note", "value", "at")}
                      for k, v in STEP_LOG.get(sid, {}).items()},
            "id": sid, "bdept": bdept, "bin": m["bin"], "town": m["town"], "cluster": m["cluster"],
            "district": m["district"], "county": county.title(), "carried": m["carries"], "crosses": m["crosses"],
            "lat": lat, "lon": lon, "year_built": facts["year_built"],
            "year_rebuilt": int(number(row["YEAR_RECONSTRUCTED_106"])) or None,
            "adt": int(facts["adt"]), "trucks_pct": facts["truck_pct"], "detour_km": facts["detour_km"],
            "status": status, "status_txt": STATUS_TXT.get(status, status), "scour": facts["scour_113"] or "N",
            "ratings": ratings, "lowest": min(nums) if nums else None, "condition": row["BRIDGE_CONDITION"],
            "history": sorted(hist.get(sid, []), key=lambda h: h["year"]), "elements": elems.get(sid, []),
            "p_drop_2yr": facts["p_drop_next_horizon"],
            # risk model (source of truth)
            "score": m["score"], "tier": m["tier"], "band": band(m), "rank": m["rank_state"], "rank_district": m["rank_district"],
            "likelihood": m["likelihood"], "consequence": m["consequence"],
            "lparts": m["likelihood_parts"], "cparts": m["consequence_parts"], "gates": m["gates"], "reasons": m["reasons"],
            "approved_findings": facts.get("approved_report_findings", []),
            # LLM findings + review
            "findings": ui_findings, "older_findings": len(fs) - len(current), "reports": bridge_docs,
            "explanation": {"text": exp["text"], "label": exp["label"], "source": exp["source"]} if exp else None,
            # display only
            "flags": notes, "last_inspection": last.isoformat() if last else None, "freq_months": freq,
            "overdue_days": max(overdue, 0),
            "recent_floods": sorted(floods.get(county, []), key=lambda x: x["date"], reverse=True)[:5],
            "open_work_orders": work.get(sid, []), "emergency_wo_2y": emergencies.get(sid, 0),
            "repair_estimate": repair, "cost_lines": cost_lines, "nbi_cost": nbi_cost, "crew": crew_out,
        })
    out.sort(key=lambda x: x["rank"])

    # ---- meta
    status_counts = Counter(f["decision"] for f in findings if f["report_status"] == "current" and f["structure_number"])
    catalog = []
    for name, rel in sorted(docs.items(), key=lambda kv: kv[1]):
        ex = extracted.get(name)
        catalog.append({"file": rel, "group": rel.split("/")[1].replace("_", " ").title(),
                        "status": (f"Extracted by {ex['model']} ({ex['prompt_version']}): {ex['n']} findings" if ex else
                                   "Not extracted yet (run llm/extract.py)")})
    for p in sorted(DATA_DIR.glob("*.csv")):
        if p.name != "SOURCES.csv":
            catalog.append({"file": p.name, "group": "Data Tables", "status": "Loaded and joined on structure number"})
    sens = validation.get("sensitivity", {})
    meta = {
        "generated": TODAY.isoformat(), "built_at": datetime.now().isoformat(timespec="seconds"),
        "model": {"version": cfg["version"], "hash": config_hash(cfg), "formula": "Gates first; then score = 100 × likelihood × consequence",
                  "changelog": cfg.get("changelog", [])},
        "bands": [{"label": "Act now", "rule": "Immediate tier (safety gate)"}] + [{"label": l, "rule": f"score ≥ {lo}"} for l, lo in BANDS],
        "validation": {"sanity": validation.get("sanity"), "sufficiency": validation.get("sufficiency_agreement"),
                       "rank_corr_min": sens.get("rank_correlation_min"),
                       "districts": {d: {"top_n": v["top_n"], "overlap_mean": v["overlap_mean"], "stable": len(v["stable_in_90pct"])}
                                     for d, v in sens.get("districts", {}).items()}},
        "extraction": {"reports_total": len(pdf_names),
                       "extracted": len(pdf_names & set(extracted)), "findings": len(findings),
                       "pending": status_counts.get("pending", 0), "approved": status_counts.get("approve", 0),
                       "rejected": status_counts.get("reject", 0), "accuracy": accuracy,
                       "cost_usd": round(sum(e["cost"] for e in extracted.values()), 3),
                       "models": sorted({e["model"] for e in extracted.values() if e["model"]})},
        "markup": MARKUP, "n": len(out),
        "nbi_cost_total": sum((b["nbi_cost"] or {}).get("total", 0) for b in out),
        "nbi_cost_n": sum(1 for b in out if b["nbi_cost"]), "documents": catalog,
        "audit": steps_mod.audit_trail(1000),
    }
    WEB.mkdir(exist_ok=True)
    (WEB / "data.js").write_text("window.GROUT=" + json.dumps({"meta": meta, "bridges": out}, separators=(",", ":"), default=str) + ";")
    imm = sum(b["tier"] == "Immediate" for b in out)
    print(f"Wrote web/data.js: {len(out)} bridges, {imm} Immediate, {len(findings)} findings "
          f"({meta['extraction']['pending']} pending, {meta['extraction']['approved']} approved), "
          f"{meta['extraction']['extracted']}/{meta['extraction']['reports_total']} report PDFs read by Grok")


if __name__ == "__main__":
    main()
