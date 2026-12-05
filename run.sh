#!/usr/bin/env bash
# Rebuild everything the dashboard shows. No API calls: uses cached Grok extractions.
# Usage: ./run.sh            (data pack in data/bridges; get it with scripts/get_data.sh)
set -euo pipefail
cd "$(dirname "$0")"
[ -f data/bridges/DERIVED_bridges.csv ] || { echo "No data pack. Run: scripts/get_data.sh"; exit 1; }
python3 llm/checks.py            # verify Grok findings, apply review decisions
python3 bridge_risk/run.py       # risk model: gates, likelihood x consequence, approved findings
python3 bridge_risk/validate.py  # sanity checks + sensitivity test
python3 pipeline/build_dashboard.py
echo "Open web/index.html (read-only), or run ./serve.sh to review findings and ask questions."
