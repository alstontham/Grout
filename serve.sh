#!/usr/bin/env bash
# Dashboard with review, explain and ask: http://127.0.0.1:8000
# Grok features need XAI_API_KEY in this terminal (see llm/README.md). Review works without it.
set -euo pipefail
cd "$(dirname "$0")"
exec python3 pipeline/server.py "${1:-8000}"
