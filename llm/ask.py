"""Ask a question in plain English; Grok writes a read-only SQL query; the database answers.

    python3 llm/ask.py "Which Fair bridges in Boston have scour issues?"
    python3 llm/ask.py --sql "SELECT ..."     # run your own query through the same read-only guard (no LLM)

The AI never answers from its own knowledge: it only writes the query, which is shown in full, and the numbers
come straight from the database. The query runs read-only: the data file is opened read-only, and an SQLite
authorizer refuses anything but reading (no writes, no ATTACH, no PRAGMA), with a time limit.

Tables available: the bridge data (bridges.sqlite) plus the current risk ranking and, if checks.py has run,
the extracted report findings.
"""
from __future__ import annotations

import csv
import json
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from grok_client import GrokError, chat  # noqa: E402
from prompts import QA_SCHEMA, QA_SYSTEM, QA_VERSION  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "bridges" / "bridges.sqlite"
RANKING = ROOT / "output" / "ranked_bridges.csv"
FINDINGS = ROOT / "output" / "findings.csv"
MAX_ROWS = 200
MAX_STEPS = 50_000_000  # VM steps before the query is stopped (a few seconds)

# Curated columns, so the model sees what matters instead of 125 raw NBI fields.
SCHEMA_DOC = """
derived_bridges (200 rows, one per bridge; all values stored as TEXT)
  STRUCTURE_NUMBER_008  NBI structure number (join key)
  TOWN, CLUSTER ('Greater Boston' | 'Western MA'), HIGHWAY_DISTRICT_002 ('01' Western MA, '04', '06' Greater Boston)
  FACILITY_CARRIED_007 (road on the bridge), FEATURES_DESC_006A (what it crosses; contains 'WATER' if over water)
  OWNER_022 ('01' state highway agency, '03' town, '04' city, '21' other state agency, '31' state toll authority)
  YEAR_BUILT_027, YEAR_RECONSTRUCTED_106 ('0' = never)
  ADT_029 (daily traffic), PERCENT_ADT_TRUCK_109, DETOUR_KILOS_019 (detour km; '199' = no detour)
  DECK_COND_058, SUPERSTRUCTURE_COND_059, SUBSTRUCTURE_COND_060, CHANNEL_COND_061, CULVERT_COND_062
      ratings '0'-'9' (9 excellent, 5 fair, 4 poor, 3 serious, 2 critical) or 'N' not applicable
  LOWEST_RATING, BRIDGE_CONDITION ('G' good, 'F' fair, 'P' poor)
  OPEN_CLOSED_POSTED_041 ('A' open, 'P' posted for load, 'R' other posting, 'K' closed, 'D' open on temporary shoring,
      'E' temporary structure, 'B' open pending action)
  SCOUR_CRITICAL_113 ('3' or lower scour critical, '4'-'5' stable but monitor, '7'-'9' stable, 'N' not over water)
  FRACTURE_092A ('Y24' fracture-critical, 'N' not), DATE_OF_INSPECT_090 (MMYY), INSPECT_FREQ_MONTHS_091
  MAX_SPAN_LEN_MT_048, STRUCTURE_LEN_MT_049, DECK_AREA (sq m), LAT_016 / LONG_017 (packed degrees-minutes-seconds)

derived_rating_history (one row per bridge per year, 1992-2025)
  NBI_YEAR, CURRENT_STRUCTURE_NUMBER_008 (join to derived_bridges.STRUCTURE_NUMBER_008; NOT STRUCTURE_NUMBER_008),
  DECK_COND_058, SUPERSTRUCTURE_COND_059, SUBSTRUCTURE_COND_060, CHANNEL_COND_061, ADT_029, SUFFICIENCY_RATING

derived_elements: STRUCTURE_NUMBER_008, ELEMENT_NO, ELEMENT_NAME, TOTAL_QTY, CS1_GOOD, CS2_FAIR, CS3_POOR, CS4_SEVERE
derived_unit_costs: item_no, item_description, unit, quantity, office_estimate_unit, low_bid_unit, avg_other_bids_unit,
  project_description, bid_open_date  (2026 MassDOT bid prices, $ per unit)
simulated_work_orders: WORK_ORDER_ID, STRUCTURE_NUMBER_008, BDEPT, TOWN, DATE_OPENED, WORK_TYPE,
  CATEGORY ('Routine','Preventive','Repair','Emergency'), CREW, EST_HOURS, STATUS, DATE_CLOSED, ACTUAL_HOURS  (SYNTHETIC)
simulated_crews_calendar: CREW, DISTRICT, CREW_SIZE, HOURS_PER_WEEK_AVAILABLE, CAN_DO, CANNOT_DO, WINTER_RESTRICTION,
  BOOKED_THROUGH  (SYNTHETIC)
public_storm_events: YEAR, BEGIN_YEARMONTH, EVENT_TYPE ('Flood','Flash Flood','Coastal Flood',...), CZ_NAME (county),
  DAMAGE_PROPERTY, EVENT_NARRATIVE

risk_ranking (this tool's deterministic risk model; numbers stored as REAL/INTEGER)
  structure_number (join to STRUCTURE_NUMBER_008), bdept, bin, town, district, tier ('Immediate' | 'Ranked'),
  rank_state, rank_district, score (0-100), likelihood (0-1), consequence (0-1), fhwa_condition, lowest_rating,
  p_drop_2yr, adt, detour_km, gates, top_reasons, flags
"""
FINDINGS_DOC = """
report_findings (findings extracted from inspection reports by AI, with automatic checks; TEXT)
  finding_id, structure_number, bdept, bin, town, report, report_date (YYYY-MM-DD), report_type, report_status
  ('current' or superseded/duplicate), source_label ('PUBLIC'|'SIMULATED'), component, element, description,
  quantity, severity ('minor','moderate','severe','critical','not_stated'),
  urgency ('immediate','asap','prioritize','schedule','not_stated'), page, quote, quote_check ('verified',...),
  decision ('pending','approve','reject'), decided_by
"""

ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}


def connect() -> tuple[sqlite3.Connection, str]:
    # Open the data file itself read-only, then add the ranking/findings as temp tables.
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    doc = SCHEMA_DOC
    numeric = {"rank_state", "rank_district", "score", "likelihood", "consequence", "lowest_rating", "p_drop_2yr",
               "adt", "detour_km"}

    def load_csv(path: Path, table: str) -> None:
        with open(path, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        if not rows:
            return
        cols = list(rows[0])
        decl = ", ".join(f'"{c}" {"REAL" if c in numeric else "TEXT"}' for c in cols)
        con.execute(f'CREATE TEMP TABLE {table} ({decl})')

        def val(c, v):
            if c in numeric:
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None
            return v
        con.executemany(f'INSERT INTO {table} VALUES ({", ".join("?" * len(cols))})',
                        [[val(c, r[c]) for c in cols] for r in rows])

    if RANKING.exists():
        load_csv(RANKING, "risk_ranking")
    else:
        doc = doc.split("risk_ranking (")[0] + "(risk_ranking unavailable: run bridge_risk/run.py)\n"
    if FINDINGS.exists():
        load_csv(FINDINGS, "report_findings")
        doc += FINDINGS_DOC

    def authorizer(action, *_):
        return sqlite3.SQLITE_OK if action in ALLOWED_ACTIONS else sqlite3.SQLITE_DENY
    con.set_authorizer(authorizer)
    steps = {"n": 0}

    def progress():
        steps["n"] += 1000
        return 1 if steps["n"] > MAX_STEPS else 0
    con.set_progress_handler(progress, 1000)
    return con, doc


def run_sql(con: sqlite3.Connection, sql: str) -> tuple[list[str], list[tuple]]:
    s = sql.strip().rstrip(";").strip()
    if not re.match(r"(?is)^(select|with)\b", s):
        raise ValueError("Only SELECT queries are allowed.")
    if ";" in s:
        raise ValueError("Only one statement is allowed.")
    cur = con.execute(s)
    cols = [d[0] for d in cur.description or []]
    return cols, cur.fetchmany(MAX_ROWS)


def show(cols: list[str], rows: list[tuple]) -> None:
    if not rows:
        print("  (no rows)")
        return
    widths = [min(32, max(len(str(c)), *(len(str(r[i])) for r in rows))) for i, c in enumerate(cols)]
    print("  " + "  ".join(str(c)[:w].ljust(w) for c, w in zip(cols, widths)))
    for r in rows[:50]:
        print("  " + "  ".join(str(v if v is not None else "")[:w].ljust(w) for v, w in zip(r, widths)))
    if len(rows) > 50:
        print(f"  ... {len(rows) - 50} more rows")
    print(f"  {len(rows)} row(s){' (limit reached)' if len(rows) == MAX_ROWS else ''}")


def answer(question: str = "", sql: str | None = None) -> dict:
    """Question -> {explanation, sql, columns, rows}. With sql given, skips the LLM.
    Raises GrokError (API) or ValueError (refused/failed query)."""
    con, doc = connect()
    try:
        if sql is None:
            resp = chat([{"role": "system", "content": QA_SYSTEM + "\n\nTABLES:\n" + doc},
                         {"role": "user", "content": question}],
                        task="qa", model_role="qa", prompt_version=QA_VERSION, schema=QA_SCHEMA,
                        schema_name="sql_query", max_tokens=1200)
            p = resp["parsed"] or {}
            if not p.get("answerable", True):
                return {"answerable": False, "explanation": p.get("explanation", ""), "sql": "", "columns": [], "rows": []}
            sql, explanation = p.get("sql", ""), p.get("explanation", "")
        else:
            explanation = "Query supplied by user (no AI)."
        try:
            cols, rows = run_sql(con, sql)
        except sqlite3.DatabaseError as e:
            raise ValueError(f"Query refused or failed: {e}") from e
        return {"answerable": True, "explanation": explanation, "sql": sql.strip(), "columns": cols,
                "rows": [list(r) for r in rows], "truncated": len(rows) == MAX_ROWS}
    finally:
        con.close()


def main(argv: list[str]) -> None:
    if not argv:
        print(__doc__)
        return
    try:
        res = answer(sql=argv[1]) if argv[:1] == ["--sql"] else answer(" ".join(argv))
    except (GrokError, ValueError) as e:
        sys.exit(str(e))
    if not res["answerable"]:
        print(f"Can't answer from this data: {res['explanation']}")
        return
    print(f"What the query does: {res['explanation']}")
    print(f"SQL (read-only):\n  {res['sql']}\n")
    show(res["columns"], [tuple(r) for r in res["rows"]])
    print("\nAnswer = query result from the database. The AI only wrote the query; check it above.")


if __name__ == "__main__":
    main(sys.argv[1:])
