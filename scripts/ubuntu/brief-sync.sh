#!/bin/sh
# Mirror the Mac source tree to ubuntu.local (code only; venvs, data and the
# Linux-built tools stay on the server). The analysis JAR is copied separately.
cd /Users/tao/Desktop/UMass/26T2/COMPSCI621/project && exec rsync -a --delete \
  --exclude '.venv' --exclude '.venv-backends' --exclude '.venv-reinfix' \
  --exclude '__pycache__' --exclude '.pytest_cache' --exclude '*.egg-info' \
  --exclude 'repair_agent/defects4j' --exclude 'repair_agent/auto_gpt_workspace' \
  --exclude 'ReInFix/defects4j' --exclude 'experimental_setups/experiment_*' \
  --exclude 'java-analysis/target' \
  --rsync-path='nice -n 19 rsync' plan-repair/ ubuntu.local:brief/project/plan-repair/
