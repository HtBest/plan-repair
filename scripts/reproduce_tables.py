"""Recompute Tables 1-4 of the CS621 report from the per-bug results in this repository.

Usage:  python scripts/reproduce_tables.py      (run from the repository root; standard library only)
"""
import csv
import collections


def read(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def yes(v):
    return str(v).strip().lower() == "true"


def pct(a, n):
    return "%d%%" % round(100 * a / n) if n else "-"


# ------------------------------------------------------------------ Table 1
q = read("d4j_spec_quality.csv")
s = lambda k: sum(int(r[k] or 0) for r in q)
print("Table 1  Specification statistics, Defects4J, DeepSeek V3.2 (%d bugs)" % len(q))
print("  candidate clauses     %6d" % s("candidates"))
print("  rejected              %6d (%s)" % (s("rejected"), pct(s("rejected"), s("candidates"))))
print("  unresolved            %6d" % s("unresolved"))
print("  kept                  %6d" % s("kept"))
print("    held on every test  %6d" % s("kept_holds"))
print("    expose the failure  %6d in %d bugs" % (s("kept_exposes"), sum(yes(r["any_exposes"]) for r in q)))
print("  fallback (no spec)    %6d" % sum(r["source"] == "fallback" for r in q))
print("  buggy method (post hoc):", dict(collections.Counter(r["truth"] for r in q)))

# ------------------------------------------------------------------ Table 2
print("\nTable 2  Plausible / correct fixes, RepairAgent, no fault localization")
fmt = "  %-38s plausible %4s -> %4s   correct %4s -> %4s"
d = [r for r in read("d4j_combined_results.csv") if r["base_outcome"]]   # 7 Collections bugs have no baseline run
print(fmt % ("Defects4J (%d) DeepSeek V3.2" % len(d),
             sum(r["base_outcome"] == "FIXED" for r in d), sum(r["spec_outcome"] == "FIXED" for r in d),
             sum(yes(r["base_correct"]) for r in d), sum(yes(r["spec_correct"]) for r in d)))
both = sum(yes(r["base_correct"]) and yes(r["spec_correct"]) for r in d)
print("      correct in both %d, only +spec %d, only baseline %d" % (
    both, sum(yes(r["spec_correct"]) for r in d) - both, sum(yes(r["base_correct"]) for r in d) - both))
for name, path in (("Defects4J (%d) GPT-6 Luna", "results/d4j_gpt.csv"),
                   ("SWE-bench-Live Java (%d) DeepSeek", "results/swel_deepseek.csv")):
    g = read(path)
    print(fmt % (name % len(g), sum(yes(r["base_plausible"]) for r in g), sum(yes(r["spec_plausible"]) for r in g),
                 sum(yes(r["base_correct"]) for r in g), sum(yes(r["spec_correct"]) for r in g)))
    print("      +spec result taken from:", dict(collections.Counter(r["spec_source"] for r in g)))
    if "d4j_gpt" in path:
        print("      single run only (second-run 'rr2' successes not counted): +spec correct %d" %
              sum(yes(r["spec_correct"]) and r["spec_source"] != "rr2" for r in g))
w = read("results/swel_gpt.csv")
print(fmt % ("SWE-bench-Live Java (%d) GPT-6 Luna" % len(w), "n/a", "n/a",
             sum(yes(r["base_correct"]) for r in w), sum(yes(r["spec_correct"]) for r in w)))
print("      (plausible counts 33 -> 38 come from the run summaries; not stored per bug)")

# ------------------------------------------------------------------ Table 3
print("\nTable 3  Correct-fix rate by coverage of the buggy method (DeepSeek, bugs with spec and baseline)")
with_base = {r["bug"] for r in read("d4j_combined_results.csv") if r["base_outcome"]}
sq = [r for r in q if r["source"] == "spec" and r["bug"] in with_base]
groups = [("kept clause exposes the failure", lambda r: r["truth"] == "exposes"),
          ("kept clause on it, none exposing", lambda r: r["truth"] == "kept"),
          ("selected, no kept clause", lambda r: r["truth"] == "selected_no_clause"),
          ("not selected", lambda r: r["truth"] == "not_selected")]
print("  total bugs %d" % len(sq))
for label, f in groups:
    g = [r for r in sq if f(r)]
    b, c = sum(yes(r["base_correct"]) for r in g), sum(yes(r["correct"]) for r in g)
    print("  %-34s n=%4d  baseline %4s  +spec %4s" % (label, len(g), pct(b, len(g)), pct(c, len(g))))

# ------------------------------------------------------------------ Table 4
print("\nTable 4  Diagnosis-first rerun, GPT-6 Luna")
r4 = read("results/diag_rerun_gpt.csv")
new = [r["bug"] for r in r4 if r["verdict"] == "correct" and r["previous_spec_verdict"] != "correct"]
print("  bugs %d; correct %d; newly correct %d %s; strict (no exception) %d" % (
    len(r4), sum(r["verdict"] == "correct" for r in r4), len(new), new,
    sum(1 for r in r4 if r["bug"] in new and not yes(r["correct_by_exception"]))))
print("  failure causes:", dict(collections.Counter(r["failure_cause"] for r in r4 if r["verdict"] != "correct")))
