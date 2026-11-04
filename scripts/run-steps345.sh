#!/usr/bin/env bash
# Steps 3-5 for bugs whose Steps 1-2 are done: generate, check and filter, build the backend inputs.
#   run-steps345.sh STEPS12_DIR OUT BUGS_FILE [PARALLEL=6]
# SPECREPAIR_ROUNDS (default 3): Step 4 generation-check rounds; 1 = filter Step 3's specs only.
# Writes OUT/step3, OUT/step4 and OUT/backend-inputs (set SPECREPAIR_BACKEND_INPUTS to the latter).
# BUGS_FILE: one bug per line, "Lang-35" or "Lang 35".
set -uo pipefail
cd "$(dirname "$0")/.."
steps12=$1 out=$2 parallel=${4:-6}
mapfile -t bugs < <(sed -E 's/^[[:space:]]+|[[:space:]]+$//g; /^$/d; s/[[:space:]]+/-/' "$3")
mkdir -p "$out"
.venv/bin/python -m specrepair.generate "$steps12" "${bugs[@]}" --output "$out/step3" --parallel "$parallel" >> "$out/step3-progress.jsonl"
.venv/bin/python -m specrepair.assess "$steps12" "$out/step3" "${bugs[@]}" --output "$out/step4" --parallel "$parallel" --rounds "${SPECREPAIR_ROUNDS:-3}" >> "$out/step4-progress.jsonl"
.venv/bin/python -m specrepair.backend "$steps12" "$out/step3" "$out/step4" "${bugs[@]}" --output "$out/backend-inputs" >> "$out/step5-progress.jsonl"
