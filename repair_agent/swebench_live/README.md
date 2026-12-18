# SWE-bench-Live (Java) for RepairAgent

Runs RepairAgent on SWE-bench-Live/MultiLang Java bugs created after DeepSeek-V3.2's release
(2025-12-01), without Docker and **without changing any existing RepairAgent file**.

How: `swebench_live/bin/defects4j` is a Defects4J-compatible command. For projects named `Swel*`
it implements `checkout / compile / test / info` with the task's own JDK and Maven repository
(extracted from the SWE-bench-Live image with apptainer); for every other project it execs the
real Defects4J unchanged. Metadata is written in the same formats RepairAgent reads from
`defects4j/` (buggy-lines, buggy-methods, patches, trigger_tests).

Data lives outside the code: `SWEL_DATA=/project/pi_juanzhai_umass_edu/spec-repair-test/swel_data`.

## Steps (run from `repair_agent/`, with `venv/bin/python`)

1. `python swebench_live/fetch_dataset.py` — download + automatic filters
   (created_at >= 2025-12-01, Maven, gold patch changes only .java files after dropping docs, parsable FAIL_TO_PASS).
2. Label: edit `$SWEL_DATA/bug_labels.csv`, column `label` = `bug` / `feature` / `exclude`
   (`suggested` is only a keyword hint).
3. `sbatch --array=0-$((N-1))%8 swebench_live/slurm/prepare_build.sbatch` — per candidate:
   extract image, relink JDK, copy repo + test_patch, run FAIL_TO_PASS classes before/after the
   gold patch, keep only tests that really fail before and pass after, write metadata.
   Then `python swebench_live/build_dataset.py --summarize` → `bugs_list.txt`, `dataset_report.csv`.
4. Run: see `swebench_live/slurm/run_repairagent.sbatch.example`
   (`./run_isolated_swebench_live.sh [--ablation] $SWEL_DATA/bugs_list.txt <hyperparams> <model>`).
5. `python swebench_live/eval_plausible.py runs/job_*/experimental_setups/*` — re-check plausible
   patches against the full test suites of the affected modules (vs. the gold patch).
6. `bash swebench_live/check_passthrough.sh Lang 1` — proves the shim is identical to Defects4J
   for non-Swel projects.

## Known limitations
- javalang only parses Java <= 8. For Swel* projects only, RepairAgent's syntax gate
  (autogpt/commands/defects4j.py, execute_write_range) is skipped when the ORIGINAL file does not
  parse either; Defects4J projects never take that branch. buggy-methods for such files come from
  a javalang-free fallback (build_dataset.fallback_method_spans).
- The same fallback backs `get_classes_and_methods` and `search_code_base` for Swel* projects
  (`_swel_fallback_tree` in autogpt/commands/defects4j.py); for any other project the original
  javalang error is re-raised, exactly as before.
- These are the only edits to existing RepairAgent files (backups in spec-repair-test/tmp/
  defects4j.py.bak_before_syntax_gate and defects4j.py.bak_before_search_fallback).
- `extract_test_code` only finds `public void <name>` tests; `dataset_report.csv` column
  `public_void_tests` records how many trigger tests it can see (JUnit 5 often omits `public`).
- During repair only the FAIL_TO_PASS test classes run (like Defects4J's relevant tests); step 5 is
  the full-suite check.
