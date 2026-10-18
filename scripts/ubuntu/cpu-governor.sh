#!/usr/bin/env bash
# Keep a brief-* systemd unit's CPU quota inside the host's spare capacity.
# Every INTERVAL seconds: spare = idle cores - RESERVE (never below MIN, never
# above MAX), measured from /proc/stat excluding the unit's own usage, and set
# as the unit's CPUQuota. Other workloads (data collectors, replays) always keep
# RESERVE cores of headroom.
#   cpu-governor.sh UNIT [RESERVE=6] [MIN=2] [MAX=12] [INTERVAL=30]
set -uo pipefail
unit=$1 reserve=${2:-6} min=${3:-2} max=${4:-12} interval=${5:-30}
# nproc honours the cgroup quota of this governor itself; use the host total.
cores=$(nproc --all)
usage() { systemctl --user show -p CPUUsageNSec --value "$unit" 2>/dev/null; }
read_stat() { awk '/^cpu /{t=0; for(i=2;i<=NF;i++) t+=$i; print t, $5+$6}' /proc/stat; }
current=$max
while systemctl --user is-active --quiet "$unit"; do
  read t0 i0 < <(read_stat); u0=$(usage)
  sleep "$interval"
  systemctl --user is-active --quiet "$unit" || break
  read t1 i1 < <(read_stat); u1=$(usage)
  # Busy cores of everything except this unit, from jiffies (USER_HZ=100).
  busy_total=$(awk -v a="$t0" -v b="$t1" -v c="$i0" -v d="$i1" -v n="$cores" 'BEGIN{dt=b-a; if(dt<=0){print 0; exit} printf "%.2f", n*(1-(d-c)/dt)}')
  own=$(awk -v a="${u0:-0}" -v b="${u1:-0}" -v s="$interval" 'BEGIN{printf "%.2f", (b-a)/1e9/s}')
  others=$(awk -v x="$busy_total" -v y="$own" 'BEGIN{v=x-y; if(v<0)v=0; printf "%.2f", v}')
  target=$(awk -v n="$cores" -v o="$others" -v r="$reserve" -v lo="$min" -v hi="$max" 'BEGIN{v=int(n-o-r); if(v<lo)v=lo; if(v>hi)v=hi; print v}')
  if [ "$target" != "$current" ]; then
    systemctl --user set-property --runtime "$unit" CPUQuota="$((target*100))%"
    echo "$(date -Is) others=${others} own=${own} quota ${current}->${target} cores"
    current=$target
  fi
done
