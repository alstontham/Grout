"""Grout data pipeline: 200 MA bridges -> ranked, explainable triage list.

Inputs  (Grokathon/data/bridges): DERIVED_bridges.csv, DERIVED_rating_history.csv,
        DERIVED_elements.csv, DERIVED_unit_costs.csv, PUBLIC_storm_events.csv,
        SIMULATED_work_orders.csv, SIMULATED_crews_calendar.csv, build/reports.json
Output: web/data.js  (window.GROUT = {...}) and build/bridges_ranked.csv

Usage: python build.py <path-to-Grokathon/data/bridges> <repo-root>
"""
import json
import math
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

TODAY = date(2026, 12, 5)

# ---------------------------------------------------------------- scoring model
# Every bridge gets 0-100. Weights are published in the UI so a judge or an
# engineer can see exactly why a bridge ranks where it does.
WEIGHTS = {
    "condition": 30,     # lowest current NBI rating (items 58-62)
    "findings": 25,      # worst severity/urgency in the latest inspection report
    "trend": 15,         # how fast ratings are falling (last ~10 NBI years)
    "consequence": 15,   # traffic, trucks and detour length if it closes
    "hydraulic": 10,     # scour code (item 113) + floods since last inspection
    "status": 5,         # posted, shored, temporary, closed (item 41)
}
SEV_PTS = {"Critical": 1.0, "Severe": 0.7, "Moderate": 0.35, "Minor": 0.1}
URG_PTS = {"Immediate": 1.0, "ASAP": 0.8, "Prioritize": 0.4, "Schedule": 0.1}
STATUS_PTS = {"K": 1.0, "D": 1.0, "E": 0.8, "P": 0.8, "R": 0.6, "B": 0.6, "A": 0.0}
STATUS_TXT = {"A": "Open", "B": "Open, pending action", "D": "Open with temporary shoring",
              "E": "Temporary structure", "K": "Closed", "P": "Posted for load", "R": "Posted (other)"}
COUNTY = {"025": "SUFFOLK", "017": "MIDDLESEX", "003": "BERKSHIRE", "011": "FRANKLIN"}
FLOOD_TYPES = {"Flood", "Flash Flood", "Coastal Flood", "Heavy Rain", "Tropical Storm", "Hurricane"}

# ---------------------------------------------------------------- cost model
# Planning-level unit costs per report quantity, tied to 2026 MassDOT bid items
# where a matching item exists (DERIVED_unit_costs.csv, low bid). Where no bid
# item matches, the rate is an assumption and is labelled as such.
COST_RULES = [  # (regex on description, $/unit, basis)
    (r"undermining|scour", None, "156.1 Crushed stone for bridge foundations @ ${p156}/TON x 2 TON/LF + assumed $300/LF placement"),
    (r"invert rusted through|voids", 2500, "Assumed $2,500/LF emergency invert repair + void fill"),
    (r"invert|culvert", 400, "Assumed $400/LF culvert invert lining"),
    (r"pier cap spall|bridge seat|spall", 62, "909.5 Rapid-hardening cementitious repair @ $5,000/CY, 4 in. depth ≈ $62/SF"),
    (r"potholes|delaminated patches|wearing surface", 6, "451 HMA for patching @ $339/TON, 3 in. ≈ 0.0175 TON/SF ≈ $6/SF"),
    (r"partial-depth deck repair", 62, "909.5 Rapid-hardening cementitious repair ≈ $62/SF"),
    (r"joint seal", 45, "482.31 Sawing and sealing joints at bridges @ $45/FT"),
    (r"100% section loss|section loss", 7500, "107.970 Structural steel repairs @ $50/LB x ~150 LB per location"),
    (r"bearings frozen|bearing", 12500, "106.88 Jacking and shoring @ $10,000/EA + 913.21 anchor bolt action @ $2,500/EA"),
    (r"rusted-through bolts|diaphragm", 1500, "Assumed $1,500/connection (bolt replacement; no matching 2026 bid item)"),
    (r"paint system|corrosion", 85, "Assumed $85/LF spot clean & paint (961.201 full repaint was $1.6M LS on B-10-018)"),
    (r"railing", 38, "620.13 Guardrail TL-3 @ $37.50/FT (proxy for bridge rail repair)"),
    (r"map cracking|vertical cracks", 12, "Assumed $12/unit crack sealing/epoxy injection (no matching bid item)"),
    (r"wingwall rotation", 400, "691 Stone wall removed and rebuilt @ $400/FT (proxy)"),
    (r"bank erosion", 150, "Assumed $150/LF bank stabilization (stone + placement)"),
    (r"debris accumulation", 3000, "Assumed $3,000/event debris removal"),
    (r"posting required|load rating", 6115, "Posting signs + re-rating: assumed ≈ $6,000"),
    (r"graffiti|sign", 500, "Assumed $500"),
]
MARKUP = 1.30  # mobilization, traffic control, contingency


def nbi_int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def mmyy(v):
    s = str(v).strip().zfill(4)
    if not s.isdigit():
        return None
    m, y = int(s[:2]), int(s[2:])
    if not 1 <= m <= 12:
        return None
    return date(2000 + y if y < 50 else 1900 + y, m, 1)


def latlon(lat, lon):
    lat, lon = str(lat).zfill(8), str(lon).zfill(9)
    d = int(lat[:2]) + int(lat[2:4]) / 60 + int(lat[4:]) / 100 / 3600
    o = int(lon[:3]) + int(lon[3:5]) / 60 + int(lon[5:]) / 100 / 3600
    return round(d, 5), round(-o, 5)


def catalog(src, reports, docs, used):
    """Every document in the data pack, with how Grout used it."""
    cat = []
    for r in reports:
        cat.append({"file": r["file"], "group": "Inspection reports (simulated)" if r["cycle"] == "latest" else "Prior-cycle reports (simulated)",
                    "status": f"Parsed: {len(r['deficiencies'])} findings, ratings, recommendations", "bridge": r["bdept"]})
    for r in docs["public_reports"]:
        st = (f"Parsed: ratings + {len(r['notes'])} inspector remarks" if r["notes"] else "Read: no item remarks found")
        if r["file"] not in used:
            st += " · bridge not among the 200"
        cat.append({"file": r["file"], "group": "Real town inspection reports", "status": st, "bridge": r.get("bdept")})
    for r in docs["scanned"]:
        cat.append({"file": r["file"], "group": "Scanned reports (OCR)", "bridge": r["bdept"],
                    "status": f"OCR'd {r['pages']} pages: {r['matched']}/{r['digital_rows']} findings recognised vs digital copy"})
    for r in docs["reference"]:
        cat.append({"file": r["file"], "group": "Rules, prices and templates", "status": r["use"], "bridge": None})
    for f in sorted(src.glob("*.csv")):
        if f.name != "SOURCES.csv":
            cat.append({"file": f.name, "group": "Data tables", "status": "Loaded and joined on structure number", "bridge": None})
    for f in sorted((src / "stretch").glob("*")):
        cat.append({"file": f"stretch/{f.name}", "group": "Data tables", "bridge": None,
                    "status": "Statewide scale test (5,311 bridges): not used in the 200-bridge demo"})
    return cat


def main():
    src, repo = Path(sys.argv[1]), Path(sys.argv[2])
    b = pd.read_csv(src / "DERIVED_bridges.csv", dtype=str)
    hist = pd.read_csv(src / "DERIVED_rating_history.csv", dtype=str, usecols=[
        "NBI_YEAR", "CURRENT_STRUCTURE_NUMBER_008", "DECK_COND_058", "SUPERSTRUCTURE_COND_059",
        "SUBSTRUCTURE_COND_060", "CHANNEL_COND_061", "CULVERT_COND_062"])
    elems = pd.read_csv(src / "DERIVED_elements.csv")
    units = pd.read_csv(src / "DERIVED_unit_costs.csv")
    storms = pd.read_csv(src / "PUBLIC_storm_events.csv", low_memory=False)
    wo = pd.read_csv(src / "SIMULATED_work_orders.csv")
    crews = pd.read_csv(src / "SIMULATED_crews_calendar.csv")
    reports = json.loads((repo / "build" / "reports.json").read_text())
    docs = json.loads((repo / "build" / "documents.json").read_text())
    projects = pd.read_csv(src / "DERIVED_projects.csv")
    tmpl = [d for d in docs["reference"] if d["kind"] == "template"]
    ntp_months = max((d.get("to_construction_ntp_months") or 0) for d in tmpl) if tmpl else None
    pub_by = {}
    for r in docs["public_reports"]:
        if r.get("bdept"):
            pub_by.setdefault(r["bdept"], []).append(r)
    scan_by = {}
    for r in docs["scanned"]:
        scan_by.setdefault(r["bdept"], []).append(r)
    used_docs = set()

    p156 = units.loc[units.item_no.astype(str).str.startswith("156.1"), "low_bid_unit"].iloc[0]
    rules = [(re.compile(rx, re.I), rate if rate is not None else 2 * p156 + 300,
              basis.replace("{p156}", f"{p156:,.0f}")) for rx, rate, basis in COST_RULES]

    # storms: floods by county
    storms["begin"] = pd.to_datetime(storms.BEGIN_DATE_TIME, format="%d-%b-%y %H:%M:%S", errors="coerce")
    floods = storms[storms.EVENT_TYPE.isin(FLOOD_TYPES)].copy()

    # reports grouped by structure (BR. DEPT. NO. + BIN)
    by_key = {}
    for r in reports:
        by_key.setdefault(r["bdept"].replace("-", "") + r["bin"], []).append(r)

    out = []
    for _, row in b.iterrows():
        sn = row.STRUCTURE_NUMBER_008
        key = sn[:9]
        bdept = f"{sn[0]}-{sn[1:3]}-{sn[3:6]}"
        lat, lon = latlon(row.LAT_016, row.LONG_017)
        ratings = {k: row[c] for k, c in [("deck", "DECK_COND_058"), ("super", "SUPERSTRUCTURE_COND_059"),
                   ("sub", "SUBSTRUCTURE_COND_060"), ("channel", "CHANNEL_COND_061"), ("culvert", "CULVERT_COND_062")]}
        nums = [nbi_int(v) for v in ratings.values() if nbi_int(v) is not None]
        lowest = min(nums) if nums else 9
        adt, trucks, detour = nbi_int(row.ADT_029) or 0, nbi_int(row.PERCENT_ADT_TRUCK_109) or 0, nbi_int(row.DETOUR_KILOS_019) or 0
        scour = row.SCOUR_CRITICAL_113
        status = row.OPEN_CLOSED_POSTED_041

        # -- rating history & trend
        h = hist[hist.CURRENT_STRUCTURE_NUMBER_008 == sn].copy()
        h["yr"] = h.NBI_YEAR.astype(int)
        series = []
        for _, hr in h.sort_values("yr").iterrows():
            vals = {k: nbi_int(hr[c]) for k, c in [("deck", "DECK_COND_058"), ("super", "SUPERSTRUCTURE_COND_059"),
                    ("sub", "SUBSTRUCTURE_COND_060"), ("channel", "CHANNEL_COND_061"), ("culvert", "CULVERT_COND_062")]}
            series.append({"year": int(hr.yr), **vals})
        recent = [s for s in series if s["year"] >= 2015]
        slope = 0.0
        if len(recent) >= 4:
            ys = [min(v for k, v in s.items() if k != "year" and v is not None) for s in recent
                  if any(v is not None for k, v in s.items() if k != "year")]
            xs = [s["year"] for s in recent][:len(ys)]
            if len(set(ys)) > 1:
                slope = float(np.polyfit(xs, ys, 1)[0])  # rating points per year
        drop10 = -slope * 10

        # -- reports
        reps = sorted(by_key.get(key, []), key=lambda r: r["date"])
        routine = [r for r in reps if r["type"] == "Routine" and r["cycle"] == "latest"]
        latest_routine = routine[-1] if routine else None
        current = []
        if latest_routine:
            current.append(latest_routine)
        current += [r for r in reps if r["type"].startswith("Special") and
                    (latest_routine is None or r["date"] >= latest_routine["date"])]
        findings = []
        for r in current:
            for d in r["deficiencies"]:
                findings.append({**d, "file": r["file"], "report_date": r["date"], "report_type": r["type"]})
        prior = [r for r in reps if r["cycle"] == "prior"]

        # newest rating on record: a report newer than the NBI file can lower it
        rated_by = "NBI 2025"
        for r in current:
            rr = [nbi_int(v) for v in r["ratings"].values() if nbi_int(v) is not None]
            if rr and min(rr) < lowest:
                lowest, rated_by = min(rr), f"{r['type']} report {r['date']}"
        if any(f["severity"] == "Critical" for f in findings) and lowest > 3:
            lowest, rated_by = 3, "Critical finding in latest report"

        # -- flags (the agent's "notice this" list)
        flags = []
        comp_rating = {"DECK": ratings["deck"], "SUPER": ratings["super"], "SUB": ratings["sub"],
                       "CHANNEL": ratings["channel"], "CULVERT": ratings["culvert"]}
        for f in findings:
            nb = nbi_int(comp_rating.get(f["component"]))
            if f["severity"] in ("Severe", "Critical") and nb is not None and nb >= 5:
                flags.append({"level": "high", "text": f"{f['severity']} {f['element'].lower() or f['component'].lower()} finding "
                              f"({f['report_date']}) but NBI item rating is still {nb} — rating may be out of date",
                              "file": f["file"], "page": f["page"]})
        if prior and latest_routine:
            p = {(d["element"], d["description"]): d for d in prior[-1]["deficiencies"]}
            for d in latest_routine["deficiencies"]:
                pd_ = p.get((d["element"], d["description"]))
                if pd_ and pd_["qty"] > 0 and d["qty"] / pd_["qty"] >= 1.5:
                    flags.append({"level": "med", "text": f"{d['element']}: {d['description'].lower()} grew "
                                  f"{pd_['qty']:.0f}→{d['qty']:.0f} {d['unit']} since {prior[-1]['date'][:4]}",
                                  "file": latest_routine["file"], "page": d["page"]})
        last_insp = mmyy(row.DATE_OF_INSPECT_090)
        for r in pub_by.get(bdept, []):
            if r.get("date"):
                pdt = date.fromisoformat(r["date"])
                last_insp = max(last_insp, pdt) if last_insp else pdt
        if reps:
            rd = date.fromisoformat(reps[-1]["date"])
            last_insp = max(last_insp, rd) if last_insp else rd
        freq = nbi_int(row.INSPECT_FREQ_MONTHS_091) or 24
        due = (last_insp + timedelta(days=int(freq * 30.44))) if last_insp else None
        overdue_days = (TODAY - due).days if due else 0
        if due and overdue_days > 0:
            flags.append({"level": "med" if overdue_days > 365 else "info", "text": f"Inspection past due by {overdue_days // 30} months "
                          f"(last {last_insp:%b %Y}, {freq}-month cycle)"})
        over_water = str(row.FEATURES_DESC_006A).upper().startswith("WATER") or scour not in ("N", "", None)
        county = COUNTY.get(row.COUNTY_CODE_003, "")
        cf = floods[floods.CZ_NAME.str.upper().str.contains(county, na=False)] if county else floods.iloc[0:0]
        since = cf[cf.begin.dt.date > last_insp] if last_insp else cf.iloc[0:0]
        if over_water and len(since):
            flags.append({"level": "high" if (nbi_int(scour) or 9) <= 5 else "med",
                          "text": f"{len(since)} flood events in {county.title()} County since last inspection "
                                  f"(latest {since.begin.max():%b %d, %Y}) — post-flood scour check recommended"})
        for f in findings:
            if f["urgency"] in ("Immediate", "ASAP") and f["severity"] == "Minor":
                flags.append({"level": "med", "text": f"Report marks a Minor item ('{f['description'][:45]}') as {f['urgency']} — "
                              "severity and urgency disagree; likely a data-entry error, confirm with the inspector",
                              "file": f["file"], "page": f["page"]})
        if status in ("P", "R", "D", "K", "E", "B"):
            flags.append({"level": "high" if status in ("K", "D") else "med", "text": f"NBI status: {STATUS_TXT[status]}"})
        if any("posting required" in f["description"].lower() for f in findings) and status == "A":
            flags.append({"level": "high", "text": "Report says load posting required, but NBI shows bridge open without posting"})

        # -- real town reports (PUBLIC) and OCR'd scans
        public = pub_by.get(bdept, [])
        notes = []
        for r in public:
            used_docs.add(r["file"])
            rr = [nbi_int(v) for v in r["ratings"].values() if nbi_int(v) is not None]
            if rr and r.get("date") and min(rr) < lowest:
                lowest, rated_by = min(rr), f"Town report {r['date']}"
            for n in r["notes"]:
                notes.append({**n, "file": r["file"], "date": r.get("date")})
            serious = [n for n in r["notes"] if n["item"][:2] in ("59", "60", "61") and re.search(r"undermin|section loss|severe|90% loss|perforat|exposed footing|footing (is )?exposed|scoured out", n["text"], re.I)]
            if serious:
                n0 = serious[0]
                flags.append({"level": "high", "text": f"Real town inspection ({r.get('date') or 'n.d.'}), item {n0['item']}: {n0['text'][:140]}",
                              "file": r["file"], "page": n0["page"]})
        scans = scan_by.get(bdept, [])
        for r in scans:
            used_docs.add(r["file"])
        projs = projects[projects.description.str.contains(bdept, regex=False, na=False)]
        for pr in projs.itertuples():
            flags.append({"level": "info", "text": f"Existing MassDOT project {pr.project_id} ({pr.project_status}): {pr.description[:90]}"})
        span = float(row.MAX_SPAN_LEN_MT_048 or 0)
        small_bridge = row.OWNER_022 in ("02", "03", "04") and 3.05 <= span <= 6.1
        if small_bridge and (row.BRIDGE_CONDITION == "P" or status in ("P", "R")):
            flags.append({"level": "info", "text": f"Town-owned {span:.1f} m span: candidate for the Municipal Small Bridge Program "
                          "(up to $100K design + $500K construction)", "file": "rules/DERIVED_small_bridge_program.md"})

        # -- work orders
        w = wo[wo.STRUCTURE_NUMBER_008 == sn]
        open_wo = w[w.STATUS.isin(["Open", "Scheduled", "Deferred - winter"])]
        emerg = w[(w.CATEGORY == "Emergency") & (pd.to_datetime(w.DATE_OPENED) >= pd.Timestamp("2024-12-01"))]

        # -- score components (each 0..1)
        c_cond = float(np.clip((8 - lowest) / 5, 0, 1))
        c_find = 0.0
        if findings:
            c_find = max(SEV_PTS[f["severity"]] * 0.6 + URG_PTS[f["urgency"] if f["severity"] != "Minor" else "Schedule"] * 0.4
                         for f in findings)
        if public and any(f["level"] == "high" and "Real town" in f["text"] for f in flags):
            c_find = max(c_find, 0.7 * 0.6 + 0.8 * 0.4)  # treated as Severe / ASAP
        c_trend = float(np.clip(drop10 / 2.5, 0, 1))
        c_cons = float(np.clip(math.log10(max(adt, 1)) / 5, 0, 1) * 0.6 + min(trucks, 15) / 15 * 0.15 + min(detour, 30) / 30 * 0.25)
        sc = nbi_int(scour)
        c_hyd = (1.0 if sc is not None and sc <= 3 else 0.6 if sc is not None and sc <= 5 else 0.0)
        if over_water and len(since):
            c_hyd = min(1.0, c_hyd + 0.4)
        if any(re.search(r"undermin|scour", f["description"], re.I) and f["severity"] in ("Severe", "Critical") for f in findings):
            c_hyd = 1.0
        c_stat = STATUS_PTS.get(status, 0.0)
        if any("posting required" in f["description"].lower() for f in findings):
            c_stat = max(c_stat, STATUS_PTS["P"])
        comps = {"condition": c_cond, "findings": c_find, "trend": c_trend, "consequence": c_cons,
                 "hydraulic": c_hyd, "status": c_stat}
        pts = {k: round(v * WEIGHTS[k], 1) for k, v in comps.items()}
        score = round(sum(pts.values()))
        # safety overrides: an inspector's urgency call is never out-ranked by arithmetic
        override = None
        if any(f["urgency"] == "Immediate" and f["severity"] != "Minor" for f in findings) and score < 90:
            score, override = 90, "Immediate-urgency finding: floor of 90"
        elif any(f["severity"] == "Critical" for f in findings) and score < 80:
            score, override = 80, "Critical finding: floor of 80"

        # -- costs from findings
        cost_lines = []
        for f in findings:
            for rx, rate, basis in rules:
                if rx.search(f["description"]):
                    amt = rate * f["qty"]
                    cost_lines.append({"item": f"{f['element'] or f['component']}: {f['description'][:70]}",
                                       "qty": f["qty"], "unit": f["unit"], "rate": rate, "amount": round(amt), "basis": basis})
                    break
        repair = round(sum(c["amount"] for c in cost_lines) * MARKUP)

        # -- crew & next slot
        district = "D6" if row.HIGHWAY_DISTRICT_002 == "06" else "D1"
        structural = any(re.search(r"section loss|bearing|undermin|scour|invert|posting", f["description"], re.I)
                         and f["severity"] in ("Severe", "Critical") for f in findings)
        deck_work = any(f["component"] == "DECK" for f in findings)
        immediate = any(f["urgency"] == "Immediate" for f in findings)
        dc = crews[crews.CREW.str.startswith(district)].copy()
        dc["booked"] = pd.to_datetime(dc.BOOKED_THROUGH).dt.date
        if structural or immediate:
            crew = dc[dc.CREW.str.contains("CONTRACTOR")].iloc[0]
        else:
            crew = dc[~dc.CREW.str.contains("CONTRACTOR")].sort_values("booked").iloc[0]
        start = max(TODAY, crew.booked + timedelta(days=1))
        note = ""
        if immediate:
            start, note = TODAY, "Immediate finding: on-call contractor, emergency mobilization"
        elif "CONTRACTOR" not in crew.CREW and deck_work and (start.month == 12 or start.month <= 3):
            start, note = date(start.year if start.month <= 3 else start.year + 1, 4, 1), "Deck/joint work blocked Dec 1–Mar 31; earliest Apr 1"
        if not findings:
            crew_out = None
        else:
            crew_out = {"crew": crew.CREW, "size": int(crew.CREW_SIZE), "start": start.isoformat(), "note": note,
                        "can_do": crew.CAN_DO}

        # -- elements (NBE condition states)
        e = elems[(elems.STRUCTURE_NUMBER_008 == sn) & (elems.ELEMENT_NO < 1000)]
        el = [{"no": int(x.ELEMENT_NO), "name": x.ELEMENT_NAME, "qty": float(x.TOTAL_QTY),
               "cs": [float(x.CS1_GOOD), float(x.CS2_FAIR), float(x.CS3_POOR), float(x.CS4_SEVERE)]} for x in e.itertuples()]

        out.append({
            "id": sn, "bdept": bdept, "bin": sn[6:9], "town": row.TOWN, "cluster": row.CLUSTER,
            "district": row.HIGHWAY_DISTRICT_002, "county": county.title(),
            "carried": re.sub(r"\s+", " ", str(row.FACILITY_CARRIED_007)).strip(),
            "crosses": re.sub(r"\s+", " ", str(row.FEATURES_DESC_006A)).strip(),
            "lat": lat, "lon": lon, "year_built": nbi_int(row.YEAR_BUILT_027),
            "year_rebuilt": nbi_int(row.YEAR_RECONSTRUCTED_106) or None,
            "adt": adt, "trucks_pct": trucks, "detour_km": detour, "status": status, "status_txt": STATUS_TXT.get(status, status),
            "scour": scour, "ratings": ratings, "lowest": lowest, "condition": row.BRIDGE_CONDITION,
            "deck_area_m2": float(row.DECK_AREA or 0), "length_m": float(row.STRUCTURE_LEN_MT_049 or 0),
            "nbi_improvement_cost": (nbi_int(row.TOTAL_IMP_COST_096) or 0) * 1000,
            "last_inspection": last_insp.isoformat() if last_insp else None, "freq_months": freq,
            "next_due": due.isoformat() if due else None, "overdue_days": max(overdue_days, 0),
            "history": series, "trend_per_decade": round(drop10, 2),
            "score": score, "override": override, "rated_by": rated_by, "points": pts, "components": {k: round(v, 3) for k, v in comps.items()},
            "findings": findings, "reports": [{"file": r["file"], "date": r["date"], "type": r["type"], "cycle": r["cycle"],
                                               "n": len(r["deficiencies"])} for r in reps],
            "flags": flags, "town_notes": notes,
            "public_reports": [{"file": r["file"], "date": r.get("date"), "ratings": r["ratings"], "pages": r["pages"]} for r in public],
            "scans": [{"file": r["file"], "digital": r["digital_copy"], "matched": r["matched"], "of": r["digital_rows"]} for r in scans],
            "replacement_months": ntp_months if (lowest <= 4) else None, "recent_floods": [{"date": f"{x.begin:%Y-%m-%d}", "type": x.EVENT_TYPE, "zone": x.CZ_NAME.title()}
                                              for x in cf.sort_values("begin", ascending=False).head(5).itertuples()],
            "open_work_orders": [{"id": x.WORK_ORDER_ID, "type": x.WORK_TYPE, "status": x.STATUS, "opened": x.DATE_OPENED,
                                  "crew": x.CREW} for x in open_wo.itertuples()],
            "emergency_wo_2y": int(len(emerg)), "elements": el,
            "repair_estimate": repair, "cost_lines": cost_lines, "crew": crew_out,
        })

    out.sort(key=lambda x: (-x["score"], -x["adt"]))
    for i, x in enumerate(out, 1):
        x["rank"] = i
    meta = {"generated": TODAY.isoformat(), "weights": WEIGHTS, "markup": MARKUP,
            "n": len(out), "n_reports": len(reports),
            "n_findings": sum(len(x["findings"]) for x in out),
            "documents": catalog(src, reports, docs, used_docs)}
    web = repo / "web"
    web.mkdir(exist_ok=True)
    (web / "data.js").write_text("window.GROUT=" + json.dumps({"meta": meta, "bridges": out}, separators=(",", ":")) + ";")
    flat = pd.DataFrame([{**{k: x[k] for k in ["rank", "id", "bdept", "town", "carried", "crosses", "score", "lowest",
                                                "condition", "adt", "repair_estimate", "last_inspection", "overdue_days"]},
                          **{f"pts_{k}": v for k, v in x["points"].items()},
                          "flags": " | ".join(f["text"] for f in x["flags"])} for x in out])
    flat.to_csv(repo / "build" / "bridges_ranked.csv", index=False)
    print(flat.head(15).to_string())
    print("flags:", sum(len(x["flags"]) for x in out), "bridges w/ findings:", sum(1 for x in out if x["findings"]))


if __name__ == "__main__":
    main()
