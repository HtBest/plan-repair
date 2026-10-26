#!/usr/bin/env bash
# Step 6: each backend under the comparison configurations, with the same bugs, model and repair budget.
#   run-step6.sh BUGS_FILE BACKEND_INPUTS MODEL OUT [both|repairagent|reinfix] [sf|mf]
#
# Configurations (override with CONFIGS="..."):
#   baseline            no added context: the no-spec control group;
#   informal_plan, informal_plan_deps, generated_specs, filtered_specs.
# generated_specs / filtered_specs run only the bugs that have a formal spec; for the others the repair
# would equal the control run, so report-step6.py uses the baseline result instead (no resources spent).
# RepairAgent: run_on_ablation_defects4j.sh with experimental_setups/specrepair/hyperparams_<config>.json
#   (identical except spec_level, so the command budget is the same; baseline is spec_level "none").
# ReInFix: run_reinfix_batch.sh (sf) or run_reinfix_mf_batch.sh (mf) with --mode <config>
#   (informal_plan is ReInFix's "spec" mode); same hyperparams.json for every mode.
# Writes OUT/manifest.tsv (backend, configuration, experiment directory) for report-step6.py.
# BUGS_FILE: "Project BugNumber" per line (read by both backends).
set -uo pipefail
cd "$(dirname "$0")/.."
root=$(pwd)
bugs=$(realpath "$1") inputs=$(realpath "$2") model=$3 out=$4 which=${5:-both} variant=${6:-sf}
mkdir -p "$out"
out=$(realpath "$out")
export SPECREPAIR_BACKEND_INPUTS="$inputs" SPECREPAIR_ROOT="$root"
configs=${CONFIGS:-"baseline informal_plan informal_plan_deps generated_specs filtered_specs"}
manifest="$out/manifest.tsv"

# The bugs a configuration runs: all of them, or for a spec configuration those with a formal spec.
bugs_for() {
  case $1 in
    generated_specs|filtered_specs)
      python3 - "$bugs" "$inputs" "$1" > "$out/bugs-$1.txt" <<'EOF'
import json, sys
from pathlib import Path
bugs, inputs, config = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
for line in open(bugs):
    parts = line.split()
    if len(parts) >= 2:
        path = inputs / (parts[0] + "-" + parts[1]) / (config + ".json")
        if path.exists() and not json.loads(path.read_text()).get("fallback"):
            print(parts[0], parts[1])
EOF
      echo "$out/bugs-$1.txt";;
    *) echo "$bugs";;
  esac
}

if [[ $which == both || $which == repairagent ]]; then
  for config in $configs; do
    list=$(bugs_for "$config")
    echo "RepairAgent / $config ($(grep -c . "$list") bugs)"
    (cd repair_agent && ./run_on_ablation_defects4j.sh "$list" "experimental_setups/specrepair/hyperparams_$config.json" "$model") \
      > "$out/repairagent-$config.log" 2>&1
    experiment=$(tail -n 1 repair_agent/experimental_setups/experiments_list.txt)
    printf 'repairagent\t%s\t%s\n' "$config" "$root/repair_agent/experimental_setups/$experiment" >> "$manifest"
  done
fi

if [[ $which == both || $which == reinfix ]]; then
  script=run_reinfix_batch.sh
  [[ $variant == mf ]] && script=run_reinfix_mf_batch.sh
  for config in $configs; do
    mode=$config
    [[ $config == informal_plan ]] && mode=spec
    list=$(bugs_for "$config")
    echo "ReInFix ($variant) / $config ($(grep -c . "$list") bugs)"
    (cd ReInFix && REINFIX_MODE=$mode ./$script "$list" hyperparams.json "$model" --mode "$mode") \
      > "$out/reinfix-$config.log" 2>&1
    experiment=$(tail -n 1 ReInFix/experimental_setups/experiments_list.txt)
    printf 'reinfix\t%s\t%s\n' "$config" "$root/ReInFix/experimental_setups/$experiment" >> "$manifest"
  done
fi
echo "Manifest: $manifest"
