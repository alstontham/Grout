# Grout — Bridge Inspection Triage Agent

**Team Grout** · Grok Bot Hackathon: Massachusetts Infrastructure · Track 2: Bridges · Dec 5, 2026

MassDOT has more bridges needing repair than money, and a backlog of inspection reports nobody has time to read. Grout ranks all 200 bridges with a transparent, deterministic risk model, uses Grok to read the inspection reports, and lets an engineer approve or reject every finding before it can change the ranking. The output is one ranked list that says **which bridge first, why, what it costs, and who can fix it when**. Every number links back to the file and page it came from.

## How it ranks (deterministic, no AI in the score)

1. **Immediate Action Required goes first.** Closed, shored or temporary bridges (NBI item 41), any component rated 2 or lower, critical scour with a flood since the last inspection, and *approved* report findings marked Immediate (Moderate severity or worse). Nothing outranks a gate.
2. **Everything else: score = 100 × Likelihood × Consequence.**
   - *Likelihood*: worst component condition, plus the chance it drops a rating level in the next 2 years (learned from 30 years of NBI rating history), plus scour, floods since inspection, load posting, fracture-critical members, element condition states, and approved report findings.
   - *Consequence*: traffic × detour length (log scale), truck share, National Highway System and STRAHNET routes.
3. **Validated**: Good/Fair/Poor bridges score in the right order; Spearman 0.62 against the FHWA sufficiency rating; moving every weight ±20% in 300 random trials keeps the whole-list rank correlation ≥ 0.98.

All weights live in [bridge_risk/config.json](bridge_risk/config.json) (versioned, with a changelog and a fingerprint shown in the UI). Details: [bridge_risk/README.md](bridge_risk/README.md).

## Auditing at every step

Grout proposes and an engineer decides. Each bridge has an **Auditing** tab:

1. **Extracted findings.** Approve or reject each Grok finding against its quote and page. Approved findings feed the risk model (`llm/review.py`, `/api/review`).
2. **Flags.** 3. **Risk score.** 4. **Cost estimate.** 5. **Crew and schedule.** Approve, edit (with a corrected value or a note) or reject (with a reason). These are recorded for accountability and don't change the model's rank. An edited score shows as the engineer's priority.
6. **Sign-off.** Allowed only once steps 1–5 are reviewed. The server enforces this too. The reviewer's name goes on the work request.

Everything is appended to `review/decisions.jsonl` (findings) and `review/steps.jsonl` (steps 2–6). Neither file is ever edited. The **Audit trail** panel shows both and can copy them as CSV, and `python3 pipeline/steps.py log` prints the trail. With `./serve.sh`, reviews go to the shared log. When the page is opened as a file or from GitHub Pages, it runs in demo mode and keeps reviews in that browser only. The queue's **Needs audit** filter lists High and Act-now bridges that aren't signed off yet.

## Where Grok is used (and checked)

| Task | Model | Guardrail |
|---|---|---|
| Read inspection reports (text and scanned PDFs) into findings | grok-4.7 | Strict JSON schema; every quote verified against the PDF text and page; bridge resolved by BR. DEPT. NO. + BIN; superseded and duplicate reports marked |
| Plain-English explanation of a bridge's rank | grok-4.3 | Every number in the text must appear in the model's facts, or it falls back to a template |
| "Ask the data" questions | grok-4.3 | Grok writes one SQL query; a read-only SQLite connection with an authorizer runs it; the query is shown |

**Human sign-off**: findings start as *pending* and don't affect the score. An engineer approves or rejects each one (name required; rejecting, or approving a flagged item, needs a note). Decisions are appended to `review/decisions.jsonl`, and the ranking is rebuilt immediately. All Grok calls are logged with model, prompt version and token cost. Details: [llm/README.md](llm/README.md).

## Run it

```bash
scripts/get_data.sh      # fetch the hackathon data pack into data/bridges (not committed)
./run.sh                 # checks -> risk model -> validation -> web/data.js (no API calls)
./serve.sh               # http://127.0.0.1:8000 with review, explain and ask
```

`web/index.html` also opens directly from disk as a read-only dashboard.

Grok features need an xAI key in the `XAI_API_KEY` environment variable of the terminal that runs `./serve.sh` (see [llm/README.md](llm/README.md); never paste the key into code or chat). To read more reports with Grok:

```bash
python3 -m venv .venv && .venv/bin/pip install pypdf pillow
.venv/bin/python llm/extract.py --all     # ~109 reports, about $2; cached by file hash
./run.sh
```

## Layout

```
bridge_risk/            deterministic risk model, config, validation
llm/                    Grok client, prompts, extraction, checks, review, explain, ask
pipeline/build_dashboard.py   joins model + findings + costs + crews -> web/data.js
pipeline/server.py      local server (127.0.0.1 only): /api/review, /api/explain, /api/ask
web/index.html          dashboard (ranked list, bridge file, findings review, methodology)
output/                 ranked_bridges.csv, risk_scores.json, findings.csv, validation.json, Grok extractions
legacy/grout_pipeline/  the earlier regex parser and 100-point score, kept for reference
```

## Limits (said out loud)

- Only reports Grok has read show findings; the header says how many (currently 3 of 109).
- Costs are planning-level (2026 MassDOT bid items × 1.30 markup) and don't affect the score.
- "Past due" inspections are judged against the data on file. MassDOT may have inspected since.
- The server is a single-user local demo: no login, bound to localhost.
- Hackathon exercise on public and simulated data. Not an official MassDOT inspection or work order.
