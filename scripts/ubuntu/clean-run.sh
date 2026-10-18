#!/usr/bin/env bash
# Clean acceptance run on one frozen code version: fresh preparation of all
# development+pilot defects, then the formal contract diagnostic on it.
#   clean-run.sh TAG    -> tmp/diag/prep-TAG, tmp/diag/spec-TAG
set -uo pipefail
tag=$1
cd ~/brief/project/plan-repair
~/brief/prep-all.sh "$HOME/brief/project/tmp/diag/prep-$tag" || exit 1
.venv/bin/python ~/brief/spec-diagnostic.py "../tmp/diag/prep-$tag" "../tmp/diag/spec-$tag" \
  experiments/configs/ubuntu-llm-only-pilot.json --workers 4 --steps 40 --attempts 2
