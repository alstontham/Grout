#!/usr/bin/env bash
# Copy the hackathon data pack into data/bridges (not committed: 76 MB incl. PDFs).
# Usage: scripts/get_data.sh [path-to-Grokathon-clone]   (clones it next to this repo if not given)
set -euo pipefail
cd "$(dirname "$0")/.."
SRC="${1:-../Grokathon}"
if [ ! -d "$SRC/data/bridges" ]; then
  git clone --depth 1 https://github.com/Enlaye/Grokathon "$SRC"
fi
mkdir -p data/bridges
rsync -a --exclude stretch "$SRC/data/bridges/" data/bridges/
echo "Data pack copied to data/bridges ($(du -sh data/bridges | cut -f1))."
