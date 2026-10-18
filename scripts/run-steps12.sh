#!/usr/bin/env bash
# Steps 1-2 for a list of Defects4J bugs, N in parallel (no model requests).
#   run-steps12.sh OUT BUGS_FILE [PARALLEL=3]
set -uo pipefail
cd "$(dirname "$0")/.."
out=$1 bugs=$2 parallel=${3:-3}
mkdir -p "$out"
xargs -P "$parallel" -I{} sh -c '.venv/bin/python -m specrepair.cli prepare "$1" --output "$2" >> "$2/progress.jsonl" 2>> "$2/errors.log"' _ {} "$out" < "$bugs"
