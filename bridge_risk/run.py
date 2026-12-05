"""Run the risk model and write the ranked list.

    python3 bridge_risk/run.py

Writes:
  output/ranked_bridges.csv   one row per bridge, for the dashboard table
  output/risk_scores.json     full breakdown per bridge + config version/hash + transition table (audit record)
"""
from __future__ import annotations

import csv
import json
from dataclasses import asdict
from datetime import datetime, timezone

from model import DISTRICT_NAMES, ROOT, config_hash, load_config, load_context, run_model

OUT = ROOT / "output"


def main() -> None:
    config = load_config()
    ctx = load_context(config)
    results = run_model(config, ctx)
    OUT.mkdir(exist_ok=True)

    with open(OUT / "ranked_bridges.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["rank_state", "rank_district", "district", "tier", "score", "likelihood", "consequence",
                    "structure_number", "bdept", "bin", "town", "carries", "crosses", "fhwa_condition",
                    "lowest_rating", "p_drop_2yr", "adt", "detour_km", "gates", "top_reasons", "flags"])
        for r in results:
            w.writerow([r.rank_state, r.rank_district, r.district, r.tier, r.score, r.likelihood, r.consequence,
                        r.structure_number, r.bdept, r.bin, r.town, r.carries, r.crosses, r.fhwa_condition,
                        r.facts["lowest_structural_rating"], r.facts["p_drop_next_horizon"], r.facts["adt"],
                        r.facts["detour_km"], " | ".join(r.gates), " | ".join(r.reasons[:3]), " | ".join(r.flags)])

    record = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": "deterministic risk = 100 x likelihood x consequence, gated",
        "config_version": config["version"],
        "config_hash": config_hash(config),
        "config": config,
        "transition_table": ctx.transitions.as_rows(),
        "data_note": "DERIVED/PUBLIC inputs only (NBI 2025, NBI history, element data, NOAA storms). "
                     "No SIMULATED data is used in the score yet.",
        "bridges": [asdict(r) for r in results],
    }
    (OUT / "risk_scores.json").write_text(json.dumps(record, indent=1, default=str))

    # ---- console summary
    print(f"Config v{config['version']} ({config_hash(config)}), {len(results)} bridges scored\n")
    print("Decline model: chance the lowest structural rating drops within "
          f"{ctx.transitions.horizon} years")
    for row in ctx.transitions.as_rows():
        if row["n"] >= 30:
            extra = (f", {row['p_drop_after_recent_drop']:.0%} after a recent drop (n={row['n_after_recent_drop']})"
                     if row["n_after_recent_drop"] >= 30 else "")
            print(f"  rated {row['rating']}: {row['p_drop']:.0%} (n={row['n']}){extra}")

    imm = [r for r in results if r.tier == "Immediate"]
    print(f"\nImmediate tier ({len(imm)} bridges, gated before scoring):")
    for r in imm:
        print(f"  {r.bdept + '/' + r.bin:<13} {r.town:<16} {r.carries[:28]:<28} {'; '.join(r.gates)}")

    for d in sorted({r.district for r in results}):
        ranked = [r for r in results if r.district == d and r.tier == "Ranked"]
        print(f"\n{DISTRICT_NAMES.get(d, 'District ' + d)}: top 10 of {len(ranked)} scored bridges")
        print(f"  {'#':>3} {'score':>5} {'L':>5} {'C':>5}  {'bridge':<13} {'town':<16} why")
        for r in ranked[:10]:
            print(f"  {r.rank_district:>3} {r.score:>5} {r.likelihood:>5.2f} {r.consequence:>5.2f}  "
                  f"{r.bdept + '/' + r.bin:<13} {r.town:<16} {'; '.join(r.reasons[:2])}")
    print(f"\nWrote {OUT / 'ranked_bridges.csv'} and {OUT / 'risk_scores.json'}")


if __name__ == "__main__":
    main()
