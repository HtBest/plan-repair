#!/usr/bin/env bash
# Run a command under a capped systemd user unit so experiment load can never
# starve the data collectors or other work on this host: at most 12 of 32 CPUs,
# low CPU/IO weight and priority, no swap, and a hard memory ceiling.
#   guarded.sh CMD...                      foreground (attached scope)
#   guarded.sh --service NAME LOG CMD...   detached service; survives SSH logout.
#     A companion governor (NAME-gov) lowers the quota to the host's spare
#     cores minus a 6-core reserve whenever other workloads are busy.
set -euo pipefail
. "$HOME/brief/env.sh"
limits=(-p CPUQuota="${BRIEF_CPU_QUOTA:-1200%}" -p CPUWeight=20 -p IOWeight=20
        -p MemoryHigh="${BRIEF_MEMORY_HIGH:-22G}" -p MemoryMax="${BRIEF_MEMORY_MAX:-26G}" -p MemorySwapMax=0)
if [[ "${1:-}" == --service ]]; then
  name=$2 log=$3; shift 3
  systemd-run --user --quiet --unit="$name" --same-dir --collect "${limits[@]}" \
    -E PATH="$PATH" -E JAVA_HOME="$JAVA_HOME" -E TZ="$TZ" -E TMPDIR="$TMPDIR" \
    -E FORMAL_SPEC_JOERN_JAVA_HOME="$FORMAL_SPEC_JOERN_JAVA_HOME" -E CLEANAI_API_KEY="$CLEANAI_API_KEY" \
    -p StandardOutput=append:"$log" -p StandardError=append:"$log" \
    nice -n 15 ionice -c3 "$@"
  exec systemd-run --user --quiet --unit="$name-gov" --collect -p CPUQuota=10% \
    -p StandardOutput=append:"$log.governor" -p StandardError=append:"$log.governor" \
    nice -n 10 "$HOME/brief/cpu-governor.sh" "$name" "${BRIEF_CPU_RESERVE:-6}" 2 "${BRIEF_CPU_MAX:-12}" 30
fi
exec systemd-run --user --scope --quiet --unit="brief-$(date +%Y%m%d-%H%M%S)-$$" "${limits[@]}" \
  nice -n 15 ionice -c3 "$@"
