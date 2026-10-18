#!/usr/bin/env bash
# Preparation-only diagnosis for every development and pilot defect on
# ubuntu.local, three at a time (no model API requests). OUT must be new.
#   prep-all.sh OUT
set -uo pipefail
cd ~/brief/project/plan-repair
out=$1
[ -e "$out" ] && { echo "output exists: $out" >&2; exit 2; }
mkdir -p "$out"
.venv/bin/python -c '
import json
m=json.load(open("experiments/manifests/defects4j-v1.json"))
print("\n".join(r["bug_id"] for s in ("development","pilot") for r in m["datasets"][s]))' > "$out/bugs.txt"
one() {
  bug=$1 out=$2; p=${bug%-*}; n=${bug##*-}
  mkdir -p "$out/$bug"
  start=$(date +%s)
  .venv/bin/python -m formal_spec.cli prepare "$p" "$n" "$out/$bug/work" "$out/$bug/prep" --checkout \
    > "$out/$bug/stdout.txt" 2> "$out/$bug/stderr.txt"
  .venv/bin/python - "$out/$bug/prep/dependencies.json" "$bug" "$(( $(date +%s) - start ))" <<'PY' >> "$out/summary.jsonl"
import json,sys
row={"bug_id":sys.argv[2],"seconds":int(sys.argv[3])}
try:
    d=json.load(open(sys.argv[1]))
    row.update(status=d["status"],nodes=len(d["nodes"]),unknowns=d["unknowns"][:5])
except Exception as e:row.update(status="NO_RESULT",error=str(e))
print(json.dumps(row))
PY
}
export -f one
xargs -P 3 -I{} bash -c 'one "$@"' _ {} "$out" < "$out/bugs.txt"
echo done >> "$out/summary.jsonl.done"
