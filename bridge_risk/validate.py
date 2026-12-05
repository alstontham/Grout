"""Check that the ranking is sensible and doesn't hinge on the exact weights.

    python3 bridge_risk/validate.py

1. Sanity: do Poor / posted bridges rank high, Good bridges low?
2. Agreement with an independent measure: FHWA's sufficiency rating (last published per bridge in
   the NBI history, up to 2018). It mixes condition with geometry and traffic, so broad agreement
   is expected, not identity.
3. Sensitivity: multiply every tunable weight by a random factor in [1-p, 1+p], re-rank, repeat.
   If the same bridges stay at the top, the ranking is robust to reasonable disagreement about weights.
Writes output/validation.json.
"""
from __future__ import annotations

import copy
import json
import random
from collections import Counter, defaultdict
from statistics import mean

from model import DISTRICT_NAMES, ROOT, load_config, load_context, number, rank, read_csv, score_bridge

# Weights that encode judgment. The severity scale and log bounds are definitions, so they stay fixed.
TUNABLE = [
    ("condition", "component_weights", "*"),
    ("decline", "weight"),
    ("modifiers", "*"),
    ("consequence", "truck_weight"), ("consequence", "nhs_bonus"), ("consequence", "strahnet_bonus"),
    ("consequence", "floor"), ("consequence", "no_detour_bonus"), ("consequence", "no_detour_equivalent_km"),
]


def spearman(xs: list[float], ys: list[float]) -> float:
    def ranks(v):
        order = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
                j += 1
            for k in range(i, j + 1):
                r[order[k]] = (i + j) / 2 + 1
            i = j + 1
        return r
    rx, ry = ranks(xs), ranks(ys)
    mx, my = mean(rx), mean(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    sx = sum((a - mx) ** 2 for a in rx) ** 0.5
    sy = sum((b - my) ** 2 for b in ry) ** 0.5
    return cov / (sx * sy)


def perturb(config: dict, rng: random.Random, p: float) -> dict:
    c = copy.deepcopy(config)
    for path in TUNABLE:
        node = c
        for key in path[:-1]:
            node = node[key]
        keys = [k for k in node if not k.startswith("_")] if path[-1] == "*" else [path[-1]]
        for k in keys:
            if isinstance(node[k], (int, float)):
                node[k] = node[k] * rng.uniform(1 - p, 1 + p)
    return c


def top_sets(results, top_n: int) -> dict[str, list[str]]:
    by_d = defaultdict(list)
    for r in results:
        if r.tier == "Ranked":
            by_d[r.district].append(r.structure_number)
    return {d: ids[: min(top_n, len(ids) // 2)] for d, ids in by_d.items()}


def main() -> None:
    config = load_config()
    ctx = load_context(config)
    results = rank([score_bridge(b, ctx, config) for b in ctx.bridges])
    ranked = [r for r in results if r.tier == "Ranked"]
    report: dict = {"config_version": config["version"]}

    # ---- 1. sanity
    print("1. Sanity checks")
    q = len(ranked) // 4
    top_q = {r.structure_number for r in ranked[:q]}
    by_cond = defaultdict(list)
    for r in ranked:
        by_cond[r.fhwa_condition].append(r.score)
    poor = [r for r in ranked if r.fhwa_condition == "P"]
    good = [r for r in ranked if r.fhwa_condition == "G"]
    posted = [r for r in ranked if r.facts["status_041"] in ("P", "R")]
    sanity = {
        "mean_score_by_condition": {k: round(mean(v), 1) for k, v in sorted(by_cond.items())},
        "poor_in_top_quarter": f"{sum(r.structure_number in top_q for r in poor)}/{len(poor)}",
        "good_in_top_quarter": f"{sum(r.structure_number in top_q for r in good)}/{len(good)}",
        "posted_in_top_half": f"{sum(r.structure_number in {x.structure_number for x in ranked[: len(ranked) // 2]} for r in posted)}/{len(posted)}",
        "immediate_tier": sum(r.tier == "Immediate" for r in results),
    }
    for k, v in sanity.items():
        print(f"   {k}: {v}")
    report["sanity"] = sanity

    # ---- 2. agreement with FHWA sufficiency rating
    print("\n2. Agreement with FHWA sufficiency rating (lower SR = more deficient)")
    latest_sr: dict[str, tuple[int, float]] = {}
    for row in read_csv("DERIVED_rating_history.csv"):
        sr = row.get("SUFFICIENCY_RATING", "").strip()
        if sr:
            y, sid = int(row["NBI_YEAR"]), row["CURRENT_STRUCTURE_NUMBER_008"]
            if sid not in latest_sr or y > latest_sr[sid][0]:
                latest_sr[sid] = (y, number(sr))
    pairs = [(r.score, latest_sr[r.structure_number][1]) for r in ranked if r.structure_number in latest_sr]
    rho = spearman([p[0] for p in pairs], [-p[1] for p in pairs])
    years = Counter(v[0] for v in latest_sr.values())
    print(f"   Spearman correlation, risk score vs (100 - SR): {rho:.2f} over {len(pairs)} bridges "
          f"(SR mostly from {years.most_common(1)[0][0]}; 0 = unrelated, 1 = same order)")
    report["sufficiency_agreement"] = {"spearman": round(rho, 3), "n": len(pairs), "sr_year_mode": years.most_common(1)[0][0]}

    # ---- 3. sensitivity
    s = config["sensitivity"]
    rng = random.Random(s["seed"])
    base_top = top_sets(results, s["top_n"])
    base_order = [r.structure_number for r in ranked]
    overlaps = defaultdict(list)
    in_top = defaultdict(Counter)
    rhos = []
    for _ in range(s["trials"]):
        c = perturb(config, rng, s["perturbation"])
        res = rank([score_bridge(b, ctx, c) for b in ctx.bridges])
        tops = top_sets(res, s["top_n"])
        for d, ids in base_top.items():
            overlaps[d].append(len(set(ids) & set(tops[d])) / len(ids))
            for sid in tops[d]:
                in_top[d][sid] += 1
        pos = {r.structure_number: i for i, r in enumerate(x for x in res if x.tier == "Ranked")}
        rhos.append(spearman(list(range(len(base_order))), [pos[sid] for sid in base_order]))

    print(f"\n3. Sensitivity: {s['trials']} trials, every tunable weight x random factor in "
          f"[{1 - s['perturbation']:.1f}, {1 + s['perturbation']:.1f}]")
    print(f"   Whole-list rank correlation with baseline: mean {mean(rhos):.3f}, worst {min(rhos):.3f}")
    names = {r.structure_number: f"{r.bdept}/{r.bin} {r.town}" for r in results}
    sens = {"rank_correlation_mean": round(mean(rhos), 3), "rank_correlation_min": round(min(rhos), 3), "districts": {}}
    for d in sorted(base_top):
        n = len(base_top[d])
        stable = [sid for sid in base_top[d] if in_top[d][sid] >= 0.9 * s["trials"]]
        print(f"   {DISTRICT_NAMES.get(d, d)}: top {n} overlap mean {mean(overlaps[d]):.0%}, worst {min(overlaps[d]):.0%}; "
              f"{len(stable)}/{n} stay in the top {n} in >=90% of trials")
        sens["districts"][d] = {
            "top_n": n, "overlap_mean": round(mean(overlaps[d]), 3), "overlap_min": round(min(overlaps[d]), 3),
            "stable_in_90pct": [names[x] for x in stable],
            "share_of_trials_in_top": {names[x]: round(in_top[d][x] / s["trials"], 2) for x in base_top[d]},
        }
    report["sensitivity"] = sens
    (ROOT / "output" / "validation.json").write_text(json.dumps(report, indent=1))
    print(f"\nWrote {ROOT / 'output' / 'validation.json'}")


if __name__ == "__main__":
    main()
