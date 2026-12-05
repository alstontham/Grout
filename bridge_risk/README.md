# Bridge risk model (deterministic)

Ranks the 200 hackathon bridges by risk, within each MassDOT district. Same inputs and same `config.json` always give the same ranking, and every score comes with its breakdown.

```bash
python3 bridge_risk/run.py        # score and rank -> output/ranked_bridges.csv, output/risk_scores.json
python3 bridge_risk/validate.py   # sanity checks + sensitivity test -> output/validation.json
```

Python 3 standard library only: no installs. Runs in about a second.

## The logic

```
Safety gates ──yes──> Immediate tier (not scored against anything)
     │ no
     ▼
Score = 100 × Likelihood × Consequence   → ranked within district
```

**1. Safety gates.** Closed (Item 41 = K), open only on shoring (D), temporary structure (E), any component rated 2 or lower, or scour critical (Item 113 ≤ 3) with a flood since the last inspection. These go first: a near-failing bridge never gets outranked because of low traffic.

**2. Likelihood (0–1): how bad, and how fast it's getting worse.**

| Part | How | Source |
|---|---|---|
| Condition | Worst *weighted* component, not an average (a bridge fails at its weakest point). Ratings map non-linearly to severity: 7→0.1, 6→0.2, 5→0.4, 4→0.7, 3→0.9. Deck weight 0.8, structure 1.0. `N` is ignored, never treated as 0. | Items 58–62 |
| Expected decline | P(lowest rating drops a level within 2 years) × how much worse the next level is. P is counted from ~4,300 bridge-years of history. | `DERIVED_rating_history.csv` |
| Scour | +0.08 if code 4–5 (monitor); +0.20 if ≤3 (critical) | Item 113 |
| Flood since last inspection | +0.07 if over water and a NOAA flood hit its county after the last inspection date | `PUBLIC_storm_events.csv`, Item 90 |
| Load posted | +0.08 (P/R); +0.05 open pending action (B) | Item 41 |
| Fracture-critical | +0.05 | Item 92A |
| Element condition | Mean share of element quantity in poor/severe state × 0.2, capped at +0.1 (104 bridges have element data; missing adds nothing) | `DERIVED_elements.csv` |

**3. Consequence (0–1): what's lost if it closes.** Exposure = daily traffic × detour km = extra vehicle-km driven per day. On a log10 scale from 100 (0) to 1,000,000 (1), so Boston traffic doesn't swamp Western MA. Bonuses: trucks (up to +0.1), National Highway System (+0.05), strategic network (+0.05), no detour available (treated as 50 km, +0.1). Floor 0.2, so a failing bridge on a quiet road never scores zero.

**4. Ranking.** Immediate tier first, then by score. Ranked statewide *and* within district, because crews and budgets are per district.

## Outputs

- `output/ranked_bridges.csv`: the dashboard table. Ranks, tier, score, likelihood, consequence, top 3 reasons, flags.
- `output/risk_scores.json`: the audit record. Config version and hash, the full config, the transition table, and every bridge's full breakdown (`likelihood_parts`, `consequence_parts`, `facts`, `reasons`, `flags`). The dashboard's "why it ranked here" panel reads from this.
- `output/validation.json`: the checks below.

## Validation (config v0.1.0)

| Check | Result |
|---|---|
| Mean score by FHWA condition | Good 9.0 · Fair 25.4 · Poor 52.0 |
| Poor bridges in the top quarter | 24 of 30 (the other 6 are high-likelihood but low-traffic: see below) |
| Good bridges in the top quarter | 0 of 49 |
| Agreement with FHWA sufficiency rating (Spearman) | 0.62 (agrees broadly; differs because SR mixes in geometry and dates from 2018) |
| Weights randomly changed ±20%, 300 trials | Whole-list rank correlation ≥ 0.984; 8/10 (District 1) and 7/10 (District 6) of the top 10 stay in the top 10 in ≥ 90% of trials |

Demo line: *"Move any weight by 20% and the top of the list barely moves. The ranking reflects the data, not our choice of weights."*

## Findings worth knowing

- **Low-rated bridges drop *less* often** (4% within 2 years at rating 4 vs 12% at 6): they get repaired or stabilised. Raw drop probability would under-weight bad bridges, which is why the model uses expected *severity* increase.
- **A recent drop doesn't predict another one** in this data (ratings rebound or get fixed), so it's shown as a fact but doesn't raise the score.
- **Risk vs condition.** A few Poor bridges rank mid-list because they carry little traffic (e.g. Ashfield A-13-020, New Marlborough N-08-005). That's correct for *risk*, but the dashboard should also offer a "worst condition" view sorted by likelihood. Many of these are small town bridges, so they're candidates for the Small Bridge Program.
- **Several structures share a BR. DEPT. NO.** (e.g. two `B-16-129`). Always show the BIN too.
- **No bridge in this set is scour critical (≤3)**, so that gate exists for statewide scale but doesn't fire here.
- **Five MBTA bridges record 0 vehicles/day.** They get the consequence floor and a flag; they may carry rail.

## Changing weights

Edit `config.json`, bump `version`, add a `changelog` line saying who changed what and why. The hash in every output shows which weights produced it.

## Report findings (from the LLM layer)

Approved findings from inspection reports (see `llm/README.md`) feed in through `review/decisions.jsonl`:
- a critical finding sets its component's severity to at least 0.9 (like a rating of 3), and a severe one to 0.7 (like a 4);
- an approved finding marked Immediate puts the bridge in the Immediate tier;
- an ASAP finding adds +0.05.

These appear in the breakdown as `report_findings` / `report_asap`, with the report, page and approver in the reasons. Unapproved findings change nothing.

## Not yet included (next steps)

- Cost of the recommended action (`DERIVED_unit_costs.csv`) and the crew scheduler.
- Other SIMULATED data (work orders, crews). The score uses PUBLIC and DERIVED inputs plus approved report findings.
