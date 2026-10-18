#!/usr/bin/env bash
# Preparation-only diagnosis for named defects on ubuntu.local (no model API
# requests). OUT must be a new directory; nothing is ever deleted.
#   prep-diag.sh OUT BUG...
set -uo pipefail
cd ~/brief/project/plan-repair
out=$1; shift
[ -e "$out" ] && { echo "output exists: $out" >&2; exit 2; }
for bug in "$@"; do
  p=${bug%-*}; n=${bug##*-}
  mkdir -p "$out/$bug"
  .venv/bin/python -m formal_spec.cli prepare "$p" "$n" "$out/$bug/work" "$out/$bug/prep" --checkout \
    > "$out/$bug/stdout.txt" 2> "$out/$bug/stderr.txt"
  .venv/bin/python - "$out/$bug/prep/dependencies.json" "$bug" <<'PY'
import json,sys
try: d=json.load(open(sys.argv[1]))
except Exception as e: print(sys.argv[2],"NO_RESULT",e); raise SystemExit
print(sys.argv[2],d["status"],len(d["nodes"]),len(d["edges"]),[u[:160] for u in d["unknowns"]][:3])
PY
done
