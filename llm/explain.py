"""Plain-English explanation of a bridge's rank, written by Grok from the model's own breakdown.

    python3 llm/explain.py B-16-017            # one bridge (BR. DEPT. NO., or the full NBI structure number)
    python3 llm/explain.py B-16-017/4WY        # pick one structure when several share a BR. DEPT. NO.
    python3 llm/explain.py --top 10            # the top 10 in every district

Guardrails: Grok sees only the facts the deterministic model produced. Every number in its text is checked
against those facts; if any number isn't there, the text is rejected and a template explanation is used instead.
Results are cached in output/explanations.json with the model, prompt version and verification status, and are
labelled "AI-generated summary: verify before use".
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from grok_client import GrokError, chat  # noqa: E402
from prompts import EXPLANATION_SCHEMA, EXPLANATION_SYSTEM, EXPLANATION_VERSION  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SCORES = ROOT / "output" / "risk_scores.json"
CACHE = ROOT / "output" / "explanations.json"
LABEL = "AI-generated summary: verify before use"
DISTRICTS = {"01": "District 1 (Western MA)", "04": "District 4", "06": "District 6 (Greater Boston)"}
NUM = re.compile(r"(?<![A-Za-z0-9-])\d[\d,]*(?:\.\d+)?")


def facts_for(b: dict) -> dict:
    """Only what the model computed, rounded the way it should be shown. Nothing else reaches the LLM."""
    f = b["facts"]
    return {
        "bridge": f"{b['bdept']} (BIN {b['bin']}), {b['town']}",
        "carries": b["carries"], "crosses": b["crosses"],
        "district": DISTRICTS.get(b["district"], b["district"]),
        "tier": b["tier"], "immediate_reasons": b["gates"],
        "rank_in_district": b["rank_district"],
        "risk_score_out_of_100": b["score"],
        "likelihood_0_to_1": round(b["likelihood"], 2), "consequence_0_to_1": round(b["consequence"], 2),
        "condition_ratings_0_to_9": {k: v for k, v in f["ratings"].items() if v is not None},
        "daily_traffic": int(f["adt"]), "detour_km": f["detour_km"], "truck_percent": f["truck_pct"],
        "reasons_ranked_by_weight": b["reasons"],
        "data_flags": b["flags"],
    }


def numbers(text: str) -> set[str]:
    out = set()
    for m in NUM.findall(text):
        v = m.replace(",", "").rstrip(".")
        if v:
            out.add(str(float(v)))
    return out


def verify(summary: str, facts: dict) -> list[str]:
    """Numbers in the summary that don't appear anywhere in the facts."""
    allowed = numbers(json.dumps(facts))
    return sorted(n for n in numbers(summary) if n not in allowed)


def template(facts: dict) -> str:
    lead = (f"In the Immediate tier: {'; '.join(facts['immediate_reasons'])}." if facts["tier"] == "Immediate"
            else f"Ranked {facts['rank_in_district']} in {facts['district']} (risk score {facts['risk_score_out_of_100']}).")
    return f"{lead} Main factors: {'; '.join(facts['reasons_ranked_by_weight'][:3])}."


def explain(b: dict, cache: dict, force: bool = False) -> dict:
    facts = facts_for(b)
    key = b["structure_number"]
    fingerprint = json.dumps(facts, sort_keys=True)
    if not force and key in cache and cache[key].get("facts") == fingerprint and cache[key].get("prompt_version") == EXPLANATION_VERSION:
        return cache[key]
    resp = chat([{"role": "system", "content": EXPLANATION_SYSTEM},
                 {"role": "user", "content": json.dumps(facts, indent=1)}],
                task=f"explain:{key}", model_role="explanation", prompt_version=EXPLANATION_VERSION,
                schema=EXPLANATION_SCHEMA, schema_name="explanation", max_tokens=600)
    summary = ((resp["parsed"] or {}).get("summary") or "").strip()
    bad = verify(summary, facts) if summary else ["no summary returned"]
    entry = {
        "text": summary if not bad else template(facts),
        "source": "llm" if not bad else "template (LLM text rejected)",
        "rejected_text": summary if bad else None, "unsupported_numbers": bad,
        "label": LABEL if not bad else "Generated from the model's breakdown (no AI)",
        "model": resp["model"], "prompt_version": EXPLANATION_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "facts": fingerprint,
    }
    cache[key] = entry
    return entry


def main(argv: list[str]) -> None:
    if not SCORES.exists():
        sys.exit("Run python3 bridge_risk/run.py first.")
    bridges = json.loads(SCORES.read_text())["bridges"]
    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    force = "--force" in argv
    args = [a for a in argv if not a.startswith("--")]
    if "--top" in argv:
        n = int(argv[argv.index("--top") + 1])
        targets = [b for b in bridges if b["rank_district"] <= n]
    elif args:
        q = args[0].upper()
        bdept, _, bin_ = q.partition("/")
        targets = [b for b in bridges if b["structure_number"] == q or (b["bdept"] == bdept and (not bin_ or b["bin"] == bin_))]
        if not targets:
            sys.exit(f"No bridge matches {args[0]}")
    else:
        print(__doc__)
        return
    for b in targets:
        try:
            e = explain(b, cache, force)
        except GrokError as err:
            sys.exit(str(err))
        print(f"\n{b['bdept']}/{b['bin']} {b['town']}: #{b['rank_district']} in {DISTRICTS.get(b['district'], b['district'])}")
        print(f"  {e['text']}")
        print(f"  [{e['label']}; {e['source']}]")
        if e["unsupported_numbers"]:
            print(f"  Rejected LLM text used numbers not in the data: {e['unsupported_numbers']}")
    CACHE.write_text(json.dumps(cache, indent=1))


if __name__ == "__main__":
    main(sys.argv[1:])
