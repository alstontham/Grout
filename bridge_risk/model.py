"""Deterministic bridge risk model.

Risk score = 100 x Likelihood x Consequence, after safety gates.

  Likelihood  = worst weighted component condition
              + expected deterioration over the horizon (from rating history)
              + vulnerability modifiers (scour, floods, posting, fracture-critical, elements)
  Consequence = log-scaled (daily traffic x detour km) + truck and network bonuses, floored.

Same inputs + same config -> same output. Standard library only, so it runs anywhere.
Every score carries its full breakdown so the dashboard can show why a bridge ranked where it did.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "bridges"
CONFIG_PATH = Path(__file__).resolve().parent / "config.json"
DECISIONS_PATH = ROOT / "review" / "decisions.jsonl"

COMPONENT_FIELDS = {
    "deck": "DECK_COND_058",
    "superstructure": "SUPERSTRUCTURE_COND_059",
    "substructure": "SUBSTRUCTURE_COND_060",
    "channel": "CHANNEL_COND_061",
    "culvert": "CULVERT_COND_062",
}
# Load-carrying components used for the deterioration history (channel is tracked through scour).
STRUCTURAL_FIELDS = ["DECK_COND_058", "SUPERSTRUCTURE_COND_059", "SUBSTRUCTURE_COND_060", "CULVERT_COND_062"]

RATING_WORDS = {9: "excellent", 8: "very good", 7: "good", 6: "satisfactory", 5: "fair",
                4: "poor", 3: "serious", 2: "critical", 1: "imminent failure", 0: "failed"}

# Massachusetts county FIPS -> name, used to match NOAA flood events to bridges.
MA_COUNTIES = {
    "001": "BARNSTABLE", "003": "BERKSHIRE", "005": "BRISTOL", "007": "DUKES", "009": "ESSEX",
    "011": "FRANKLIN", "013": "HAMPDEN", "015": "HAMPSHIRE", "017": "MIDDLESEX", "019": "NANTUCKET",
    "021": "NORFOLK", "023": "PLYMOUTH", "025": "SUFFOLK", "027": "WORCESTER",
}
DISTRICT_NAMES = {"01": "District 1 (Western MA)", "04": "District 4", "06": "District 6 (Greater Boston)"}


# ---------------------------------------------------------------- parsing helpers

def load_config(path: Path = CONFIG_PATH) -> dict:
    return json.loads(path.read_text())


def config_hash(config: dict) -> str:
    """Short fingerprint of the exact weights used, stored with every output for audit."""
    blob = json.dumps(config, sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()[:12]


def read_csv(name: str) -> list[dict]:
    with open(DATA_DIR / name, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def rating(value: str | None) -> int | None:
    """NBI condition rating, or None for 'N' (not applicable) / blank. Never treat N as 0."""
    v = (value or "").strip()
    return int(v) if v.isdigit() and len(v) == 1 else None


def number(value: str | None, default: float = 0.0) -> float:
    try:
        return float((value or "").strip())
    except ValueError:
        return default


def inspection_date(mmyy: str) -> date | None:
    """NBI Item 90 is MMYY; old rows drop the leading zero ('191' = Jan 1991)."""
    s = (mmyy or "").strip()
    if not s.isdigit():
        return None
    s = s.zfill(4)
    month, yy = int(s[:2]), int(s[2:])
    if not 1 <= month <= 12:
        return None
    return date(2000 + yy if yy <= 50 else 1900 + yy, month, 1)


def clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


# ---------------------------------------------------------------- context built once from the data

@dataclass
class TransitionTable:
    """Empirical chance that a bridge's lowest structural rating drops within the horizon."""
    horizon: int
    window: int
    pooled: dict[int, tuple[int, int]]                 # rating -> (drops, n)
    by_recent: dict[tuple[int, bool], tuple[int, int]]  # (rating, dropped recently) -> (drops, n)
    min_samples: int

    def p_drop(self, r: int) -> tuple[float, str]:
        """Pooled rate for the rating. by_recent is kept for reporting: in this data a recent drop
        does not predict another one, so it is not used in the score."""
        d, n = self.pooled.get(r, (0, 0))
        if n >= self.min_samples:
            return d / n, f"{d}/{n} bridge-years rated {r}"
        # Too little history at this rating: fall back to the overall rate.
        d = sum(v[0] for v in self.pooled.values())
        n = sum(v[1] for v in self.pooled.values()) or 1
        return d / n, f"{d}/{n} bridge-years, all ratings (too few at rating {r})"

    def as_rows(self) -> list[dict]:
        rows = []
        for r in sorted(self.pooled):
            d, n = self.pooled[r]
            dr, nr = self.by_recent.get((r, True), (0, 0))
            rows.append({"rating": r, "n": n, "p_drop": round(d / n, 3) if n else None,
                         "n_after_recent_drop": nr, "p_drop_after_recent_drop": round(dr / nr, 3) if nr else None})
        return rows


def lowest_structural(row: dict) -> int | None:
    vals = [rating(row.get(f)) for f in STRUCTURAL_FIELDS]
    vals = [v for v in vals if v is not None]
    return min(vals) if vals else None


def build_history(history_rows: list[dict]) -> dict[str, dict[int, int]]:
    series: dict[str, dict[int, int]] = defaultdict(dict)
    for row in history_rows:
        r = lowest_structural(row)
        if r is not None:
            series[row["CURRENT_STRUCTURE_NUMBER_008"]][int(row["NBI_YEAR"])] = r
    return series


def dropped_recently(years: dict[int, int], year: int, window: int) -> bool:
    now = years.get(year)
    prior = [years[y] for y in range(year - window, year) if y in years]
    return now is not None and bool(prior) and max(prior) > now


def build_transitions(series: dict[str, dict[int, int]], cfg: dict) -> TransitionTable:
    h, w = cfg["horizon_years"], cfg["recent_drop_window_years"]
    pooled: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    by_recent: dict[tuple[int, bool], list[int]] = defaultdict(lambda: [0, 0])
    for years in series.values():
        for y, r in years.items():
            if y + h not in years:
                continue
            dropped = years[y + h] < r
            recent = dropped_recently(years, y, w)
            for bucket in (pooled[r], by_recent[(r, recent)]):
                bucket[0] += dropped
                bucket[1] += 1
    return TransitionTable(h, w, {k: tuple(v) for k, v in pooled.items()},
                           {k: tuple(v) for k, v in by_recent.items()}, cfg["min_samples"])


def build_floods(storm_rows: list[dict]) -> dict[str, list[date]]:
    """County name -> dates of flood events (Flood, Flash Flood, Coastal Flood, Heavy Rain)."""
    floods: dict[str, list[date]] = defaultdict(list)
    for row in storm_rows:
        if not any(k in row["EVENT_TYPE"] for k in ("Flood", "Heavy Rain")):
            continue
        ym = row["BEGIN_YEARMONTH"]
        d = date(int(ym[:4]), int(ym[4:]), int(row["BEGIN_DAY"] or 1))
        name = row["CZ_NAME"].upper()
        for county in MA_COUNTIES.values():
            # County-type events name the county; zone-type (coastal) names contain it, e.g. "EASTERN ESSEX".
            if name == county or (row["CZ_TYPE"] == "Z" and county in name.split()):
                floods[county].append(d)
    return floods


def build_element_shares(element_rows: list[dict]) -> dict[str, tuple[float, int]]:
    """Mean share of each structural element's quantity in condition state 3-4 (poor/severe).

    Uses elements numbered below 500 (decks, superstructure, substructure, joints, bearings).
    Skips defect codes (1000+, which double-count their parent) and protective systems (500s).
    Units differ between elements (sq ft, ft, each), so shares are averaged per element, not summed.
    """
    shares: dict[str, list[float]] = defaultdict(list)
    for row in element_rows:
        en = int(number(row["ELEMENT_NO"], 9999))
        total = number(row["TOTAL_QTY"])
        if en >= 500 or total <= 0:
            continue
        shares[row["STRUCTURE_NUMBER_008"]].append((number(row["CS3_POOR"]) + number(row["CS4_SEVERE"])) / total)
    return {k: (sum(v) / len(v), len(v)) for k, v in shares.items()}


def load_approved_findings(path: Path = DECISIONS_PATH) -> dict[str, list[dict]]:
    """Report findings an engineer approved. The log is append-only; the latest decision per finding wins."""
    latest: dict[str, dict] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if line.strip():
                d = json.loads(line)
                latest[d["finding_id"]] = d
    out: dict[str, list[dict]] = defaultdict(list)
    for fid, d in latest.items():
        f = d.get("finding") or {}
        if d["decision"] == "approve" and f.get("structure_number"):
            out[f["structure_number"]].append({**f, "finding_id": fid, "approved_by": d["by"], "approved_at": d["at"]})
    return out


@dataclass
class Context:
    bridges: list[dict]
    series: dict[str, dict[int, int]]
    transitions: TransitionTable
    floods: dict[str, list[date]]
    element_shares: dict[str, tuple[float, int]]
    latest_year: int
    approved_findings: dict[str, list[dict]] = field(default_factory=dict)


def load_context(config: dict) -> Context:
    bridges = read_csv("DERIVED_bridges.csv")
    series = build_history(read_csv("DERIVED_rating_history.csv"))
    return Context(
        bridges=bridges,
        series=series,
        transitions=build_transitions(series, config["decline"]),
        floods=build_floods(read_csv("PUBLIC_storm_events.csv")),
        element_shares=build_element_shares(read_csv("DERIVED_elements.csv")),
        latest_year=max(max(y) for y in series.values() if y),
        approved_findings=load_approved_findings(),
    )


# ---------------------------------------------------------------- scoring

@dataclass
class Result:
    structure_number: str
    bdept: str
    bin: str
    town: str
    district: str
    cluster: str
    carries: str
    crosses: str
    fhwa_condition: str
    tier: str
    score: float
    likelihood: float
    consequence: float
    gates: list[str] = field(default_factory=list)
    likelihood_parts: dict[str, float] = field(default_factory=dict)
    consequence_parts: dict[str, float] = field(default_factory=dict)
    facts: dict = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    rank_district: int = 0
    rank_state: int = 0


def score_bridge(b: dict, ctx: Context, cfg: dict) -> Result:
    sid = b["STRUCTURE_NUMBER_008"]
    gates_cfg, cond_cfg, mods, cons_cfg = cfg["gates"], cfg["condition"], cfg["modifiers"], cfg["consequence"]
    as_of = date.fromisoformat(cfg["as_of_date"])
    reasons: list[tuple[float, str]] = []  # (weight for ordering, text)
    flags: list[str] = []
    gates: list[str] = []

    # --- current condition: worst weighted component (a bridge fails at its weakest point)
    ratings = {c: rating(b.get(f)) for c, f in COMPONENT_FIELDS.items()}
    sev_map = {int(k): v for k, v in cond_cfg["severity_by_rating"].items()}
    weighted = {c: sev_map[r] * cond_cfg["component_weights"][c] for c, r in ratings.items() if r is not None}
    if weighted:
        worst = max(weighted, key=weighted.get)
        condition = weighted[worst]
        r = ratings[worst]
        reasons.append((condition, f"{worst.capitalize()} rated {r} ({RATING_WORDS[r]})"))
    else:
        worst, condition = None, 0.4
        flags.append("No component ratings: condition assumed fair (0.4), check the record")

    # --- approved report findings: raise a component's severity to the finding's floor (never lower it)
    rf_cfg = cfg.get("report_findings", {})
    approved = ctx.approved_findings.get(sid, [])
    report_bump, report_asap = 0.0, False
    for f in approved:
        floor = rf_cfg.get("severity_floor", {}).get(f.get("severity"), 0.0)
        w = cond_cfg["component_weights"].get(f.get("component"), rf_cfg.get("component_weight_other", 0.8))
        cite = f"{f.get('report')} p.{f.get('page')}, approved by {f.get('approved_by')}"
        if floor * w > condition + report_bump:
            report_bump = floor * w - condition
        if floor > 0:
            reasons.append((floor * w + 0.01, f"Report finding ({f.get('severity')}): {f.get('component')}, "
                                              f"{(f.get('description') or '')[:90]} [{cite}]"))
        if f.get("urgency") == "immediate" and rf_cfg.get("immediate_urgency_gate", True):
            if f.get("severity") in rf_cfg.get("immediate_gate_severities", ["moderate", "severe", "critical"]):
                gates.append(f"Approved report finding needs immediate action: {(f.get('description') or '')[:90]} [{cite}]")
            else:
                flags.append(f"Report marks a {f.get('severity')} item as Immediate ({(f.get('description') or '')[:60]}): "
                             "severity and urgency disagree, likely a data-entry error; confirm with the inspector")
        elif f.get("urgency") == "asap":
            report_asap = True

    # --- expected deterioration over the horizon, from the rating history
    series = ctx.series.get(sid, {})
    low = lowest_structural(b)
    decline = 0.0
    p_drop, p_basis, recent = None, "", False
    if low is not None and low > 0:
        recent = dropped_recently(series, ctx.latest_year, ctx.transitions.window)
        p_drop, p_basis = ctx.transitions.p_drop(low)
        # Expected severity increase = P(drop one level) x how much worse the next level is.
        step = sev_map[low - 1] - sev_map[low]
        decline = cfg["decline"]["weight"] * p_drop * step
    if len(series) < 3:
        flags.append("Little or no rating history: decline estimate uses statewide averages only")

    # --- vulnerability modifiers
    lparts: dict[str, float] = {"condition": round(condition, 4), "expected_decline": round(decline, 4)}
    if report_bump > 0:
        lparts["report_findings"] = round(report_bump, 4)
    if report_asap:
        lparts["report_asap"] = rf_cfg.get("asap_bonus", 0.05)
    scour = (b.get("SCOUR_CRITICAL_113") or "").strip()
    scour_n = int(scour) if scour.isdigit() else None
    if scour_n is not None and scour_n <= gates_cfg["scour_critical_at_or_below"]:
        lparts["scour_critical"] = mods["scour_critical"]
        reasons.append((mods["scour_critical"], f"Scour critical (code {scour_n})"))
    elif scour_n in (4, 5):
        lparts["scour_monitor"] = mods["scour_monitor"]
        reasons.append((mods["scour_monitor"], f"Scour: stable but needs monitoring (code {scour_n})"))

    insp = inspection_date(b.get("DATE_OF_INSPECT_090", ""))
    county = MA_COUNTIES.get((b.get("COUNTY_CODE_003") or "").zfill(3), "")
    over_water = scour_n is not None  # Item 113 = N means not over water
    recent_floods = [d for d in ctx.floods.get(county, []) if insp and insp <= d <= as_of]
    if over_water and recent_floods:
        lparts["flood_since_inspection"] = mods["flood_since_inspection"]
        last = max(recent_floods)
        reasons.append((mods["flood_since_inspection"],
                        f"{len(recent_floods)} flood event(s) in {county.title()} County since last inspection "
                        f"(latest {last:%b %Y})"))
        if scour_n is not None and scour_n <= gates_cfg["scour_critical_at_or_below"]:
            gates.append("Scour critical and flooded since last inspection: post-flood inspection needed")

    status = (b.get("OPEN_CLOSED_POSTED_041") or "").strip()
    if status in ("P", "R"):
        lparts["load_posted"] = mods["load_posted"]
        reasons.append((mods["load_posted"], "Posted for load" if status == "P" else "Posted (other restriction)"))
    elif status == "B":
        lparts["open_pending_action"] = mods["open_pending_action"]
        reasons.append((mods["open_pending_action"], "Open, but restriction or action pending"))

    if (b.get("FRACTURE_092A") or "").startswith("Y"):
        lparts["fracture_critical"] = mods["fracture_critical"]
        reasons.append((mods["fracture_critical"] - 0.01, "Fracture-critical members (one failure can drop a span)"))

    share = ctx.element_shares.get(sid)
    if share:
        bump = min(mods["element_poor_share_cap"], share[0] * mods["element_poor_share_weight"])
        if bump > 0:
            lparts["element_poor_share"] = round(bump, 4)
            if share[0] >= 0.1:
                reasons.append((bump, f"{share[0]:.0%} of element quantity in poor/severe state (avg of {share[1]} elements)"))

    likelihood = clamp(sum(lparts.values()))

    # --- consequence: extra driving per day if the bridge closes
    adt = number(b.get("ADT_029"))
    detour_raw = number(b.get("DETOUR_KILOS_019"))
    no_detour = detour_raw >= cons_cfg["no_detour_code_km"]
    detour = cons_cfg["no_detour_equivalent_km"] if no_detour else max(detour_raw, cons_cfg["min_detour_km"])
    exposure = adt * detour
    lo, hi = cons_cfg["log10_low"], cons_cfg["log10_high"]
    exposure_score = clamp((math.log10(max(exposure, 1.0)) - lo) / (hi - lo))
    truck_pct = number(b.get("PERCENT_ADT_TRUCK_109"))
    cparts = {
        "traffic_x_detour": round(exposure_score, 4),
        "trucks": round(cons_cfg["truck_weight"] * min(truck_pct / cons_cfg["truck_pct_cap"], 1.0), 4),
    }
    if no_detour:
        cparts["no_detour"] = cons_cfg["no_detour_bonus"]
    if (b.get("HIGHWAY_SYSTEM_104") or "").strip() == "1":
        cparts["national_highway_system"] = cons_cfg["nhs_bonus"]
    if (b.get("STRAHNET_HIGHWAY_100") or "").strip() in ("1", "2", "3"):
        cparts["strategic_network"] = cons_cfg["strahnet_bonus"]
    raw_consequence = sum(cparts.values())
    consequence = clamp(max(raw_consequence, cons_cfg["floor"]))
    if consequence > raw_consequence:
        cparts["floor_applied"] = round(consequence - raw_consequence, 4)
    if adt == 0:
        flags.append("No road traffic recorded (ADT 0): may carry rail or transit; consequence set to floor")
    if no_detour:
        reasons.append((exposure_score, f"{adt:,.0f} vehicles/day and no detour available"))
    elif adt > 0 and detour_raw == 0:
        reasons.append((exposure_score * 0.9, f"{adt:,.0f} vehicles/day, bypass available at the site"))
    elif adt > 0:
        reasons.append((exposure_score * 0.9,
                        f"{adt:,.0f} vehicles/day, {detour_raw:g} km detour "
                        f"({exposure:,.0f} extra vehicle-km/day if closed)"))

    # --- safety gates
    if status in gates_cfg["closed_or_shored_codes"]:
        gates.append({"K": "Closed", "D": "Open only on temporary shoring",
                      "E": "Temporary structure in place"}[status])
    crit = [f"{c} rated {r}" for c, r in ratings.items() if r is not None and r <= gates_cfg["critical_rating_at_or_below"]]
    if crit:
        gates.append("Critical rating: " + ", ".join(crit))

    score = round(100 * likelihood * consequence, 1)
    return Result(
        structure_number=sid,
        bdept=f"{sid[0]}-{sid[1:3]}-{sid[3:6]}",  # BR. DEPT. NO. as written in inspection reports
        bin=sid[6:9],  # BIN: unique per structure; several structures can share a BR. DEPT. NO.
        town=b.get("TOWN", ""),
        district=(b.get("HIGHWAY_DISTRICT_002") or "").zfill(2),
        cluster=b.get("CLUSTER", ""),
        carries=" ".join((b.get("FACILITY_CARRIED_007") or "").split()),
        crosses=" ".join((b.get("FEATURES_DESC_006A") or "").split()),
        fhwa_condition=b.get("BRIDGE_CONDITION", ""),
        tier="Immediate" if gates else "Ranked",
        score=score,
        likelihood=round(likelihood, 4),
        consequence=round(consequence, 4),
        gates=gates,
        likelihood_parts=lparts,
        consequence_parts=cparts,
        facts={
            "ratings": ratings,
            "lowest_structural_rating": low,
            "p_drop_next_horizon": round(p_drop, 3) if p_drop is not None else None,
            "p_drop_basis": p_basis,
            "dropped_recently": recent,
            "status_041": status,
            "scour_113": scour or None,
            "adt": adt,
            "detour_km": detour_raw,
            "truck_pct": truck_pct,
            "last_inspection": insp.isoformat() if insp else None,
            "county": county.title(),
            "floods_since_inspection": len(recent_floods),
            "year_built": int(number(b.get("YEAR_BUILT_027"))),
            "history_years": len(series),
            "approved_report_findings": [f["finding_id"] for f in approved],
        },
        reasons=[t for _, t in sorted(reasons, key=lambda x: -x[0])],
        flags=flags,
    )


def rank(results: list[Result]) -> list[Result]:
    """Immediate tier first (gated), then by score. Ranks are given statewide and within each district."""
    order = sorted(results, key=lambda r: (r.tier != "Immediate", -r.score, r.structure_number))
    per_district: Counter = Counter()
    for i, r in enumerate(order, 1):
        r.rank_state = i
        per_district[r.district] += 1
        r.rank_district = per_district[r.district]
    return order


def run_model(config: dict, ctx: Context | None = None) -> list[Result]:
    ctx = ctx or load_context(config)
    return rank([score_bridge(b, ctx, config) for b in ctx.bridges])
