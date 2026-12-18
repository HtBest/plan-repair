# Formal Spec

**Diagnose First: Evidence-Grounded Formal Specifications for LLM Program Repair**

Artifact for the COMPSCI 621 (Fall 2026) final report. The project generates formal method specifications from
project evidence (documentation, comments, tests, code) **without fault localization**, checks them by
compilation, by running them against the project's tests and by an LLM assessor, and gives the surviving clauses
to an unchanged repair agent (RepairAgent) as prompt context.

## 1. Quick check: recompute the report's tables (no API, no Java, ~1 second)

A full rerun needs paid LLM APIs and weeks of cluster time (see Section 5). The closest practical check
recomputes every table of the report from the per-bug results stored in this repository:

```bash
python scripts/reproduce_tables.py        # Python 3.8+, standard library only; run from the repository root
```

Expected output (abridged):

```
Table 1  Specification statistics, Defects4J, DeepSeek V3.2 (851 bugs)
  candidate clauses      15644
  rejected                5411 (35%)
  kept                    9694
    expose the failure     319 in 187 bugs
Table 2  ...
  Defects4J (847) DeepSeek V3.2          plausible  179 ->  298   correct  116 ->  207
  Defects4J (847) GPT-6 Luna             plausible  700 ->  741   correct  471 ->  489
      single run only (second-run 'rr2' successes not counted): +spec correct 464
  SWE-bench-Live Java (41) DeepSeek      plausible   17 ->   25   correct    8 ->   15
  SWE-bench-Live Java (41) GPT-6 Luna    plausible  n/a ->  n/a   correct   23 ->   27
Table 3  ...  (786 bugs)
  kept clause exposes the failure    n=  93  baseline  27%  +spec  46%
  not selected                       n= 264  baseline   7%  +spec   9%
Table 4  Diagnosis-first rerun, GPT-6 Luna
  bugs 20; correct 7; newly correct 6 [...]; strict (no exception) 4
```

## 2. What the artifact contains

| Path | Content |
|---|---|
| `specrepair/` | The pipeline (Python). `methods.py` Step 1 method selection; `context.py` Step 2 evidence collection; `generate.py` Step 3 generation; `check.py`, `runtime.py`, `assess.py` Step 4 deterministic checks, runtime clause check and LLM assessment with regeneration rounds; `backend.py` Step 5 backend input; `diagnose.py` the diagnosis-first generator (report Section 3.5). All prompts are in these files. |
| `java-analysis/` | WALA-based slicing and call-graph tool used by Step 1 (Maven). |
| `java-agent/` | Java agent that records runtime call edges (reflection, proxies) during the failing test (Maven, Java 8 bytecode). |
| `repair_agent/` | RepairAgent with the specification adapter (`autogpt/specrepair_adapter.py`) and our engineering changes; configurations in `repair_agent/experimental_setups/specrepair/hyperparams_<condition>.json` (`none` = baseline, `filtered_specs` = +spec, `diagnosed_specs` = diagnosis-first). |
| `scripts/` | `run-steps12.sh`, `run-steps345.sh`, `run-step6.sh` batch runners; `reproduce_tables.py` table check. |
| `tests/` | Unit and integration tests (`pytest`). |
| `PROJECT_PLAN.md` | Detailed design of every step, the specification format and the check rules. |
| `d4j_combined_results.csv` | Defects4J, DeepSeek V3.2: per-bug outcome, correctness, seconds, cost and cycles for baseline and +spec, plus pipeline cost. |
| `d4j_spec_quality.csv` | Per-bug clause counts (candidates, kept, rejected, runtime outcomes) and the post-hoc coverage group of the buggy method. |
| `d4j_spec_verdicts.csv`, `d4j_baseline_verdicts.csv`, `d4j_gpt_spec_verdicts.csv` | Correctness verdicts with the reviewer's reason for every plausible patch. |
| `d4j_deepseek_spec_vs_baseline.md` | Full DeepSeek comparison (per project, outcomes, cost breakdown) in Chinese. |
| `results/d4j_gpt.csv`, `results/swel_deepseek.csv`, `results/swel_gpt.csv` | Per-bug plausible/correct flags for the other three rows of Table 2. `spec_source` says which run the +spec result comes from (see Section 6). |
| `results/diag_rerun_gpt.csv` | Diagnosis-first rerun: verdict and failure cause for each of the 20 bugs (Table 4). |

## 3. Requirements and setup (for running the pipeline)

Tested on Ubuntu 22.04 (Unity HPC cluster and AWS c6i.8xlarge).

- Python 3.10+, Java 11 (plus Java 8 for older Defects4J projects), Maven, Perl with `DBI` and `String::Interpolate`, Git, Subversion.
- [Defects4J](https://github.com/rjust/defects4j) v2.x (854 active bugs), installed under `../tmp/defects4j`.
- JaCoCo agent and CLI jars in `../tmp/tools/jacoco-agent.jar` and `../tmp/tools/jacoco-cli.jar`.
- Tool paths can be overridden with `SPECREPAIR_DEFECTS4J`, `SPECREPAIR_JACOCO_AGENT`, `SPECREPAIR_JACOCO_CLI`, `SPECREPAIR_ANALYSIS_JAR`.

```bash
git clone https://github.com/HtBest/plan-repair.git && cd plan-repair && git checkout swel-port
python3 -m venv .venv && .venv/bin/pip install -e ".[test]"
mvn -q -f java-analysis/pom.xml package          # -> java-analysis/target/java-analysis-0.1.0.jar
mvn -q -f java-agent/pom.xml package             # -> java-agent/target/call-recorder-0.1.0.jar
(cd ../tmp && git clone https://github.com/rjust/defects4j.git && cd defects4j && ./init.sh)
cd repair_agent && python3 -m venv venv && venv/bin/pip install -r requirements.txt && cd ..
.venv/bin/python -m pytest tests -m "not integration"     # quick self-test
```

**Models and keys.** The specification steps call an OpenAI-compatible chat API:
`SPECREPAIR_MODEL` (model name), `SPECREPAIR_BASE_URL` (endpoint) and `SPECREPAIR_API_KEY_ENV` (the *name* of the
environment variable holding the key). RepairAgent takes the model name on its command line and reads its key
and endpoint from the environment (`OPENAI_API_KEY`, `OPENAI_API_BASE_URL`). The report used DeepSeek V3.2
(`deepseek.v3.2`, via AWS Bedrock) and GPT-6 Luna (`gpt-6-luna`), the same model for the pipeline and repair in
each configuration. No keys are included in this repository.

## 4. Running the pipeline

Bug lists contain one bug per line (`Lang-35` or `Lang 35`).

```bash
# Steps 1-2: select methods and collect evidence (no model calls)
scripts/run-steps12.sh OUT/steps12 bugs.txt 3

# Steps 3-5: generate, check and filter (3 rounds), build backend inputs
SPECREPAIR_ROUNDS=3 scripts/run-steps345.sh OUT/steps12 OUT bugs.txt 6

# Repair: baseline and +spec with the same budget (40 cycles), no fault localization
CONFIGS="baseline filtered_specs" scripts/run-step6.sh bugs-d4j.txt OUT/backend-inputs deepseek.v3.2 OUT/step6 repairagent

# Diagnosis-first generator (report Section 3.5) instead of Steps 3-4
python -m specrepair.diagnose OUT/steps12 Chart-5 --workspaces OUT/ws --output OUT/diagnosed
python -m specrepair.backend OUT/steps12 OUT/none OUT/none Chart-5 --output OUT/backend-inputs --diagnosed OUT/diagnosed
(cd repair_agent && ./run_isolated_job.sh --ablation bugs.txt experimental_setups/specrepair/hyperparams_diagnosed_specs.json gpt-6-luna)
```

**Outputs.** Steps 1-2: `OUT/steps12/<bug>/methods.json`, `context.json`. Step 3: `OUT/step3/<bug>/` candidate
specs and evidence links. Step 4: `OUT/step4/<bug>/filtered-specs.yaml`, `assessment-log.json` (every clause's
checks, runtime outcome and verdict), `summary.json`. Step 5: `OUT/backend-inputs/<bug>/<config>.json`.
RepairAgent: `repair_agent/experimental_setups/experiment_N/` with `plausible_patches/`, `logs/` and
`bug_run_metrics.csv` (outcome, cycles, tokens, cost).

**Settings.** RepairAgent budget 40 cycles; at most 12 specified methods per bug; 3 generation-check rounds;
diagnosis-first: at most 5 method contracts. The diagnosis agent's project copy removes `.git`, release notes,
upgrade notes and Defects4J metadata.

**Correctness.** A patch is *plausible* if it passes all tests and *correct* if it is semantically equivalent to
the developer fix. Verdicts were made by LLM-assisted review in two rounds (the second round re-examines
incorrect verdicts with the full method context); the diagnosis-first rerun was judged by hand. The reason for
each verdict is in the verdict CSVs.

## 5. Reproduction constraints

- **Cost and time.** One Defects4J pass costs about $0.25 per bug with DeepSeek V3.2 (pipeline included) and
  roughly an hour of wall-clock time per bug; we used several hundred parallel cluster jobs. GPT-6 Luna is more
  expensive. A full rerun of all four configurations is therefore impractical for reviewers.
- **Nondeterminism.** LLM outputs vary between runs; a rerun will not give identical counts. We ran each
  configuration once per bug, except as noted in Section 6.
- **Closest practical verification.** `scripts/reproduce_tables.py` (Section 1) recomputes all reported numbers
  from the stored per-bug results, and Section 4 runs the full pipeline on any single bug.

## 6. Notes needed to read the numbers

- 7 Collections bugs have no baseline result; Defects4J comparisons use the other 847 bugs.
- Bugs for which the pipeline produced no specification take the baseline result in the +spec column
  (`nospec->baseline`).
- `spec_source` in `results/d4j_gpt.csv`: `orig` first run; `rr`, `rr2` reruns used for some bugs. Counting only
  single runs gives 464 correct for +spec against 471 for the baseline (report Section 4.3).
- `spec_source = stagnation->baseline` in `results/swel_deepseek.csv`: for 3 bugs whose +spec run stagnated,
  the baseline result was used; `orig` marks 5 bugs taken from an earlier +spec run.
- SWE-bench-Live GPT-6 Luna: only correctness is stored per bug; the plausible counts (33 / 38) come from the run
  summaries.
- The DeepSeek baseline was run with the original RepairAgent code; the +spec runs used this repository's
  RepairAgent, which also contains engineering fixes (command-history normalization, API retries, per-project
  test timeouts).
