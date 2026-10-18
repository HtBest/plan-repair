# ubuntu.local experiment helpers

Scripts used to run preparation, contract diagnostics and experiments on the
shared `ubuntu.local` host. They are installed to `~/brief/` there; the
project mirror lives at `~/brief/project/` (never under `/tmp`, a tmpfs).

- `brief-sync.sh` (Mac side): mirror source code to the server.
- `guarded.sh`: run any command under a systemd user unit with a CPU quota,
  memory ceiling, no swap and idle IO priority; `--service NAME LOG CMD` runs
  detached and starts `cpu-governor.sh`, which keeps a 6-core reserve for
  the host's data collectors and other workloads.
- `prep-all.sh` / `prep-diag.sh`: preparation only (no model requests).
- `spec-diagnostic.py`: formal-contract acceptance diagnostic through the
  shared CleanAI campaign ledger.
- `clean-run.sh TAG`: fresh preparation plus diagnostic on one code version.
- `runtime-real.py`, `openjml-recheck.py`: re-check stored contracts.

Runtime environment (`~/brief/env.sh`): JDK 11 for Defects4J/analysis, JDK
17 for Joern, `TMPDIR` on disk, API key from `~/brief/secrets.sh` (not in Git).
