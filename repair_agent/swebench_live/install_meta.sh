#!/bin/bash
# Copy Swel* metadata next to the Defects4J metadata of a RUN COPY of repair_agent (new files only).
#   swebench_live/install_meta.sh <run_copy_dir>
set -euo pipefail
DEST="$1"
META="${SWEL_META:-${SWEL_DATA:-/project/pi_juanzhai_umass_edu/spec-repair-test/swel_data}/meta}"
cd "$DEST"
mkdir -p defects4j/buggy-lines defects4j/buggy-methods defects4j/framework/projects
cp "$META"/buggy-lines/Swel*.buggy.lines defects4j/buggy-lines/
cp "$META"/buggy-methods/Swel*.buggy.methods defects4j/buggy-methods/
for d in "$META"/framework/projects/Swel*; do
    cp -r "$d" defects4j/framework/projects/
done
