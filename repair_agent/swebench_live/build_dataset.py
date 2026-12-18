"""Step 3: verify each prepared candidate and write Defects4J-format metadata.

For each instance (needs envs/<iid>/env.json from prepare_env.py, and label == bug):
  - run the FAIL_TO_PASS test classes on the buggy version (+test_patch);
    trigger tests = FAIL_TO_PASS methods that really fail there (the dataset list is noisy)
  - apply the gold patch and re-run; every trigger test must pass
  - write meta/ files in exactly the formats RepairAgent reads from defects4j/

Usage:
    python swebench_live/build_dataset.py --all [--labels bug|suggested|any]
    python swebench_live/build_dataset.py --array-index N
    python swebench_live/build_dataset.py --summarize      # bugs_list.txt + dataset_report.csv
"""

import argparse
import bisect
import csv
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from swel_common import (SEPARATOR, d4j_failure_block, data_dir, git_apply, maven_base_cmd,  # noqa: E402
                         maven_env, maven_errors, source_patch, split_patch, module_args, offline_resolution_failed, project_name_for, run, run_test_classes,
                         split_test_id)

TEST_TIMEOUT = 3600


# ------------------------------------------------------------------ helpers

def labels():
    path = os.path.join(data_dir(), "bug_labels.csv")
    if not os.path.exists(path):
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        return {r["instance_id"]: r for r in csv.DictReader(f)}


def label_ok(iid, mode):
    if mode == "any":
        return True
    row = labels().get(iid, {})
    if mode == "suggested":
        return row.get("label", "").strip().lower() == "bug" or (
            not row.get("label", "").strip() and row.get("suggested", "").startswith("bug"))
    return row.get("label", "").strip().lower() == "bug"


def module_of(path):
    m = re.match(r"(.*?)/?src/(main|test)/java/", path)
    return (m.group(1) or ".") if m else None


def find_test_file(repo, cls):
    outer = cls.split("$")[0]
    rel = outer.replace(".", "/") + ".java"
    hits = [p for p in glob.glob(os.path.join(repo, "**", "src", "test", "java", rel), recursive=True)]
    hits += glob.glob(os.path.join(repo, "src", "test", "java", rel))
    hits = sorted(set(hits))
    return os.path.relpath(hits[0], repo).replace(os.sep, "/") if hits else None


def class_of_source(path):
    m = re.search(r"src/main/java/(.+)\.java$", path)
    return m.group(1).replace("/", ".") if m else path


def copy_tree(src, dst):
    shutil.rmtree(dst, ignore_errors=True)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    subprocess.run(["cp", "-a", src, dst], check=True)


# ------------------------------------------------------- buggy lines / methods

def buggy_lines_from_patch(patch):
    """Old-side lines removed/changed by the gold patch; pure insertions -> FAULT_OF_OMISSION.

    Returns [(line_no, code_or_None)] in buggy-file line numbers.
    """
    def trivial(added):  # added imports / blank lines / comments are not a fault location
        return all(re.match(r"^\s*(import\s|//|/\*|\*|$)", a) for a in added)

    out, old_ln = [], 0
    in_hunk, prev_minus, pending = False, False, []
    for line in patch.splitlines():
        m = re.match(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@", line)
        if m:
            old_ln, in_hunk, prev_minus, pending = int(m.group(1)), True, False, []
            continue
        if not in_hunk or line.startswith(("---", "+++", "diff ", "index ")):
            continue
        if line.startswith("-"):
            out.append((old_ln, line[1:]))
            old_ln += 1
            prev_minus = True
        elif line.startswith("+"):
            if not prev_minus:
                pending.append(line[1:])
        elif line.startswith("\\"):
            continue
        else:  # context
            if pending and not trivial(pending):
                out.append((old_ln, None))
            pending, prev_minus = [], False
            old_ln += 1
    if pending and not trivial(pending):
        out.append((old_ln, None))
    seen, res = set(), []
    for ln, code in out:
        if ln not in seen:
            seen.add(ln)
            res.append((ln, code))
    return res


def method_spans(source):
    """[(start, end, 'pkg.Cls.name(T1,T2)')] for methods/constructors, using javalang."""
    import javalang
    tree = javalang.parse.parse(source)
    tokens = list(javalang.tokenizer.tokenize(source))
    pkg = tree.package.name + "." if tree.package else ""

    def end_line(decl_line, decl_col):
        depth, started = 0, False
        for t in tokens:
            if (t.position.line, t.position.column) < (decl_line, decl_col):
                continue
            if t.value == ";" and not started:
                return None  # abstract / interface method
            if t.value == "{":
                depth += 1
                started = True
            elif t.value == "}" and started:
                depth -= 1
                if depth == 0:
                    return t.position.line
        return None

    spans = []
    for path, node in tree.filter(javalang.tree.MethodDeclaration):
        spans.append((path, node, node.name))
    for path, node in tree.filter(javalang.tree.ConstructorDeclaration):
        spans.append((path, node, "<init>"))
    res = []
    for path, node, name in spans:
        if not node.position:
            continue
        owners = [p.name for p in path if isinstance(p, (javalang.tree.ClassDeclaration,
                                                          javalang.tree.EnumDeclaration,
                                                          javalang.tree.InterfaceDeclaration))]
        params = ",".join(p.type.name for p in node.parameters)
        end = end_line(node.position.line, node.position.column)
        if end:
            res.append((node.position.line, end, "{}{}.{}({})".format(pkg, "$".join(owners), name, params)))
    return res


CONTROL = {"if", "for", "while", "switch", "catch", "return", "new", "else", "try", "synchronized",
           "throw", "do", "assert", "case", "yield", "super", "this"}


def fallback_method_spans(source):
    """Method/constructor spans without javalang (for Java syntax newer than javalang knows).

    Blanks comments/strings, finds declarations `<mods/type> name(...) [throws ...] {` inside a
    type body and matches braces. Only the method name is used downstream (spec_generator).
    """
    blank = lambda m: re.sub(r"[^\n]", " ", m.group(0))  # noqa: E731  keep offsets and lines
    text = re.sub(r"/\*.*?\*/", blank, source, flags=re.S)
    text = re.sub(r'"""(.*?)"""', blank, text, flags=re.S)
    text = re.sub(r'"(\\.|[^"\\\n])*"', blank, text)
    text = re.sub(r"'(\\.|[^'\\\n])*'", blank, text)
    text = re.sub(r"//[^\n]*", blank, text)
    pkg = re.search(r"^\s*package\s+([\w.]+)\s*;", text, re.M)
    pkg = pkg.group(1) + "." if pkg else ""
    line_starts = [0] + [i + 1 for i, ch in enumerate(text) if ch == "\n"]

    def line(pos):
        return bisect.bisect_right(line_starts, pos)

    def block_end(open_pos):
        depth = 0
        for i in range(open_pos, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    return i
        return len(text) - 1

    types = []  # (body_open, body_close, name)
    for m in re.finditer(r"\b(class|interface|enum|record)\s+(\w+)[^{;]*\{", text):
        types.append((m.end() - 1, block_end(m.end() - 1), m.group(2)))

    def owners(pos):
        return [t[2] for t in sorted(t for t in types if t[0] < pos <= t[1])]  # outer ... inner

    spans = []
    decl = re.compile(r"(?<![\w.])([A-Za-z_]\w*)\s*\(([^()]*(?:\([^()]*\)[^()]*)*)\)"
                      r"\s*(throws\s+[\w.,\s<>]+)?\s*\{")
    for m in decl.finditer(text):
        name = m.group(1)
        if name in CONTROL:
            continue
        before = text[text.rfind("\n", 0, m.start()) + 1:m.start()]
        if re.search(r"\b(class|interface|enum|record)\s*$", before):
            continue  # record header, not a method
        own = owners(m.start())
        if not own:
            continue
        if re.search(r"[=(.:?!&|+\-*/,]\s*$", before) or (not re.search(r"\w", before) and name != own[-1]):
            continue  # call / lambda / expression, not a declaration
        end = block_end(m.end() - 1)
        params = ",".join(p.split()[-2] if len(p.split()) > 1 else p.strip()
                          for p in m.group(2).split(",") if p.strip())
        sig_name = "<init>" if name == own[-1] else name
        spans.append((line(m.start()), line(end), "{}{}.{}({})".format(pkg, "$".join(own), sig_name, params)))
    return spans


# ------------------------------------------------------------------ verify

def verify(row, label_mode):
    root = data_dir()
    iid = row["instance_id"]
    project, index = project_name_for(row["repo"]), int(row["pull_number"])
    result = {"instance_id": iid, "project": project, "index": index}

    env_path = os.path.join(root, "envs", iid, "env.json")
    if not os.path.exists(env_path):
        return dict(result, status="no_env")
    env = json.load(open(env_path))
    if env.get("status") != "ok":
        return dict(result, status="env_" + env.get("status", "failed"))
    if not label_ok(iid, label_mode):
        return dict(result, status="not_labelled_bug")

    pristine = env["pristine"]
    src_files = env.get("src_files") or [env["src_file"]]
    src_modules = env.get("src_modules") or [env["src_module"]]

    # The agent edits existing files line by line; it cannot create a new file.
    missing = [f for f in src_files if not os.path.exists(os.path.join(pristine, f))]
    if missing:
        return dict(result, status="patch_creates_new_file", detail=missing[:3])
    # Method spans for buggy-methods. javalang only knows Java <= 8; for newer syntax use the
    # fallback (RepairAgent's syntax gate skips Swel* files whose original does not parse).
    spans, javalang_ok = {}, 0
    for f in src_files:
        source = open(os.path.join(pristine, f), encoding="utf-8", errors="replace").read()
        try:
            spans[f] = method_spans(source)
            javalang_ok += 1
        except Exception:
            spans[f] = fallback_method_spans(source)

    f2p = {}
    for t in row["FAIL_TO_PASS"]:
        p = split_test_id(t)
        if p:
            f2p["{}::{}".format(*p)] = p
    classes = sorted({c for c, _ in f2p.values()})
    test_files = {c: find_test_file(pristine, c) for c in classes}
    classes = [c for c in classes if test_files[c]]
    if not classes:
        return dict(result, status="f2p_test_files_not_found")
    modules = sorted(set(src_modules) | {module_of(test_files[c]) for c in classes})

    work = os.path.join(root, "work", iid)
    copy_tree(pristine, work)
    logdir = os.path.join(root, "verify", iid)
    os.makedirs(logdir, exist_ok=True)

    t0 = time.time()
    rc, out, buggy = run_test_classes(env, work, modules, classes, TEST_TIMEOUT, os.path.join(logdir, "buggy.log"))
    if rc != 0 and not buggy and offline_resolution_failed(out):
        # The image's ~/.m2 lacks some plugin/dependency: fetch it once online (compute nodes have
        # internet); later runs, including RepairAgent's, are offline again.
        rc, out, buggy = run_test_classes(env, work, modules, classes, TEST_TIMEOUT,
                                          os.path.join(logdir, "buggy_online.log"), online=True)
    if rc != 0 and not buggy and "COMPILATION ERROR" not in out:
        # Offline build of the selected modules may need sibling SNAPSHOTs: install them once
        # (online: the image's ~/.m2 often lacks maven-install-plugin itself).
        inst = maven_base_cmd(env, work, online=True) + module_args(modules, env) + ["-am", "-DskipTests", "install"]
        run(inst, work, maven_env(env), TEST_TIMEOUT, os.path.join(logdir, "install.log"))
        rc, out, buggy = run_test_classes(env, work, modules, classes, TEST_TIMEOUT, os.path.join(logdir, "buggy.log"))
    buggy_secs = round(time.time() - t0)
    if not buggy:
        shutil.rmtree(work, ignore_errors=True)
        if "COMPILATION ERROR" in out:
            # New tests reference code that only exists after the fix (typical of feature requests).
            return dict(result, status="test_compile_error_on_buggy", detail=maven_errors(out, 6))
        return dict(result, status="buggy_run_failed", detail=maven_errors(out, 8) or out[-1500:])

    trigger = sorted(k for k in f2p if buggy.get(k, {}).get("status") == "FAIL")
    if not trigger:
        shutil.rmtree(work, ignore_errors=True)
        return dict(result, status="f2p_not_failing_on_buggy")

    gold = os.path.join(root, "envs", iid, "gold_patch.diff")
    if not git_apply(work, gold)[0]:
        shutil.rmtree(work, ignore_errors=True)
        return dict(result, status="gold_patch_apply_failed")
    t0 = time.time()
    rc, out, fixed = run_test_classes(env, work, modules, classes, TEST_TIMEOUT, os.path.join(logdir, "fixed.log"))
    fixed_secs = round(time.time() - t0)
    shutil.rmtree(work, ignore_errors=True)
    not_passing = [k for k in trigger if fixed.get(k, {}).get("status") != "PASS"]
    if not_passing:
        return dict(result, status="gold_does_not_pass", detail=not_passing[:5])
    # Tests in these classes that fail even with the gold patch (environment/flaky): ignored by the shim.
    ignore = sorted(k for k, v in fixed.items() if v["status"] == "FAIL")

    write_meta(row, env, project, index, spans, trigger, buggy, ignore, modules, classes)
    return dict(result, status="ok", files=len(src_files), javalang_ok_files=javalang_ok,
                trigger=len(trigger), f2p_listed=len(f2p),
                ignored=len(ignore), buggy_secs=buggy_secs, fixed_secs=fixed_secs,
                public_void_tests=count_public_void(pristine, test_files, trigger))


def count_public_void(repo, test_files, trigger):
    """extract_test_code only finds 'public void <name>'; record how many triggers it can see."""
    n = 0
    for k in trigger:
        cls, meth = k.split("::")
        rel = test_files.get(cls)
        if rel and re.search(r"public\s+void\s+" + re.escape(meth) + r"\s*\(",
                             open(os.path.join(repo, rel), encoding="utf-8", errors="replace").read()):
            n += 1
    return n


def write_meta(row, env, project, index, spans, trigger, buggy, ignore, modules, classes):
    meta = os.path.join(data_dir(), "meta")
    key = "{}-{}".format(project, index)
    for sub in ("buggy-lines", "buggy-methods", "info", "bugs",
                os.path.join("framework", "projects", project, "patches"),
                os.path.join("framework", "projects", project, "trigger_tests")):
        os.makedirs(os.path.join(meta, sub), exist_ok=True)

    src_patch = source_patch(row["patch"])[0]
    per_file = [(path, buggy_lines_from_patch(block)) for path, block in split_patch(src_patch)
                if path.endswith(".java")]
    with open(os.path.join(meta, "buggy-lines", key + ".buggy.lines"), "w", encoding="utf-8") as f:
        for path, lines in per_file:
            for ln, code in lines:
                # '#' is the field separator of this format (RepairAgent splits on it)
                text = "FAULT_OF_OMISSION" if code is None else code.replace("#", "＃")
                f.write("{}#{}#{}\n".format(path, ln, text))

    hit = []
    for path, lines in per_file:
        for ln, _ in lines:
            inside = [sp for sp in spans.get(path, []) if sp[0] <= ln <= sp[1]]
            if inside:
                sig = min(inside, key=lambda sp: sp[1] - sp[0])[2]
                if sig not in hit:
                    hit.append(sig)
    with open(os.path.join(meta, "buggy-methods", key + ".buggy.methods"), "w", encoding="utf-8") as f:
        for sig in hit:
            f.write(sig + ",1\n")

    with open(os.path.join(meta, "framework", "projects", project, "patches", "{}.src.patch".format(index)),
              "w", encoding="utf-8", newline="\n") as f:
        f.write(src_patch)
    with open(os.path.join(meta, "framework", "projects", project, "trigger_tests", str(index)),
              "w", encoding="utf-8") as f:
        for k in trigger:
            f.write(d4j_failure_block(k, buggy[k]))

    root_cause = []
    for k in trigger:
        msg = (buggy[k].get("message") or "").strip().splitlines()
        head = buggy[k].get("type", "") + (": " + msg[0][:300] if msg else "")
        root_cause.append(" - {}\n   --> {}".format(k, head))
    info = "\n".join([
        "Summary of configuration for Project: {}".format(project), SEPARATOR,
        "    Repository: {}".format(row["repo"]),
        "    SWE-bench-Live instance: {}".format(row["instance_id"]), SEPARATOR,
        "Summary for Bug: {}".format(key), SEPARATOR,
        "Revision date (fixed version):", row["created_at"], SEPARATOR,
        "Bug report url:", "https://github.com/{}/pull/{}".format(row["repo"], row["pull_number"]), SEPARATOR,
        "Root cause in triggering tests:", "\n".join(root_cause), SEPARATOR,
        "List of modified sources:", "\n".join(" - " + class_of_source(p) for p, _ in per_file), SEPARATOR, ""])
    with open(os.path.join(meta, "info", key + ".txt"), "w", encoding="utf-8") as f:
        f.write(info)

    plan = {"project": project, "index": index, "instance_id": row["instance_id"], "env": env,
            "modules": modules, "test_classes": classes, "trigger": trigger, "ignore_failing": ignore}
    with open(os.path.join(meta, "bugs", key + ".json"), "w") as f:
        json.dump(plan, f, indent=1)


def summarize():
    root = data_dir()
    results = []
    for p in sorted(glob.glob(os.path.join(root, "verify", "*.json"))):
        results.append(json.load(open(p)))
    fields = ["instance_id", "project", "index", "status", "files", "javalang_ok_files", "trigger", "f2p_listed", "ignored",
              "buggy_secs", "fixed_secs", "public_void_tests", "detail"]
    with open(os.path.join(root, "dataset_report.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in results:
            w.writerow(r)
    ok = [r for r in results if r["status"] == "ok"]
    with open(os.path.join(root, "bugs_list.txt"), "w") as f:
        for r in ok:
            f.write("{} {}\n".format(r["project"], r["index"]))
    counts = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print("status counts:", counts)
    print("usable bugs:", len(ok), "->", os.path.join(root, "bugs_list.txt"))


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--all", action="store_true")
    g.add_argument("--ids", nargs="+")
    g.add_argument("--array-index", type=int)
    g.add_argument("--summarize", action="store_true")
    ap.add_argument("--labels", choices=["bug", "suggested", "any"], default="bug",
                    help="bug: only rows labelled 'bug' in bug_labels.csv (default)")
    args = ap.parse_args()
    if args.summarize:
        return summarize()

    rows = json.load(open(os.path.join(data_dir(), "candidates.json"), encoding="utf-8"))
    if args.ids:
        rows = [r for r in rows if r["instance_id"] in set(args.ids)]
    elif args.array_index is not None:
        rows = rows[args.array_index:args.array_index + 1]
    os.makedirs(os.path.join(data_dir(), "verify"), exist_ok=True)
    for r in rows:
        res = verify(r, args.labels)
        with open(os.path.join(data_dir(), "verify", r["instance_id"] + ".json"), "w") as f:
            json.dump(res, f, indent=1)
        print("RESULT", json.dumps(res), flush=True)


if __name__ == "__main__":
    main()
