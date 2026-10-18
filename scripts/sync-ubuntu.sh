#!/bin/sh
# Mirror the source tree to ubuntu.local (code only; environments, caches and
# Linux-built tools stay on the server).
cd "$(dirname "$0")/.." && exec rsync -a --delete \
  --exclude '.venv' --exclude '.venv-backends' --exclude '.venv-reinfix' \
  --exclude '__pycache__' --exclude '.pytest_cache' --exclude '*.egg-info' \
  --exclude 'repair_agent/defects4j' --exclude 'repair_agent/auto_gpt_workspace' \
  --exclude 'ReInFix/defects4j' --exclude 'experimental_setups/experiment_*' \
  --exclude 'java-analysis/target' \
  --rsync-path='nice -n 19 rsync' ./ ubuntu.local:brief/project/plan-repair/
