#!/usr/bin/env bash
# Usage: ./run.sh <path-to-Grokathon/data/bridges>
set -euo pipefail
DATA="${1:-../Grokathon/data/bridges}"
cd "$(dirname "$0")"
mkdir -p build web
python3 pipeline/parse_reports.py "$DATA" build/reports.json
python3 pipeline/parse_public_and_scans.py "$DATA" .
python3 pipeline/build.py "$DATA" .
echo "Open web/index.html"
