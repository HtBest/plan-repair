#!/usr/bin/env bash
set -euo pipefail
repo_root="$(cd "$(dirname "$0")/.." && pwd)"
project_root="$(cd "$repo_root/.." && pwd)"
cd "$repo_root"
mkdir -p "$project_root/tmp/pip-cache" "$project_root/tmp/install-temp" "$project_root/tmp/m2"
export TMPDIR="$project_root/tmp/install-temp"
core_python="${FORMAL_SPEC_CORE_PYTHON:-python3}"
backend_python="${FORMAL_SPEC_BACKEND_SETUP_PYTHON:-python3.11}"
"$core_python" -m venv .venv
.venv/bin/python -m pip install --cache-dir "$project_root/tmp/pip-cache" -e '.[llm,test]'
"$backend_python" -m venv .venv-backends
"$backend_python" -m venv .venv-reinfix
.venv-backends/bin/python -m pip install --cache-dir "$project_root/tmp/pip-cache" -r environment/repairagent.lock.txt
.venv-reinfix/bin/python -m pip install --cache-dir "$project_root/tmp/pip-cache" -r environment/reinfix.lock.txt
maven="${FORMAL_SPEC_MAVEN:-$project_root/tmp/tools/maven/bin/mvn}"
if [[ ! -x "$maven" ]]; then
  printf '%s\n' 'Install Maven 3.9.11 inside project/tmp/tools/maven or set FORMAL_SPEC_MAVEN.' >&2
  exit 1
fi
"$maven" -Dmaven.repo.local="$project_root/tmp/m2" -q -f java-analysis/pom.xml package
.venv/bin/python -m formal_spec.cli doctor
