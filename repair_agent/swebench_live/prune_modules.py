#!/usr/bin/env python3
"""Drop modules that do not compile at the buggy version from a SWE-bench-Live bug's module list.

  prune_modules.py BUG [BUG ...]     (e.g. SwelShardingsphere-39237; needs SWEL_DATA / SWEL_META)

Copies the bug's pristine checkout to a temporary directory and runs the shim's test-compile (with its retries for
environment failures). While it fails in some module, that module is removed from `modules` in meta/bugs/BUG.json
(the original list is kept as `modules_original`, the removed ones in `modules_dropped`), at most three times. A
module the failing tests live in is never dropped. Uses no fix information: only the buggy version and the failing tests.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from swel_common import maven_errors, meta_dir, run_compile  # noqa: E402

FAILED = re.compile(r"\[ERROR\] Failed to execute goal .* on project ([\w.-]+):")


def artifact_of(module_dir):
    try:
        root = ET.parse(os.path.join(module_dir, "pom.xml")).getroot()
    except (ET.ParseError, OSError):
        return None
    ns = root.tag.split("}")[0] + "}" if root.tag.startswith("{") else ""
    node = root.find(ns + "artifactId")
    return node.text.strip() if node is not None and node.text else None


def trigger_modules(wd, bug):
    found = set()
    for t in bug["trigger"]:
        rel = os.path.join("src", "test", "java", *t.split("::")[0].split("$")[0].split(".")) + ".java"
        for m in bug["modules"]:
            if os.path.isfile(os.path.join(wd, m, rel)):
                found.add(m)
    return found


def prune(bug_id):
    path = os.path.join(meta_dir(), "bugs", bug_id + ".json")
    bug = json.load(open(path))
    work = tempfile.mkdtemp(prefix="prune-")
    wd = os.path.join(work, "repo")
    try:
        subprocess.run(["cp", "-R", "--preserve=timestamps,links", bug["env"]["pristine"], wd], check=True)
        keep = trigger_modules(wd, bug)
        dropped = []
        for _ in range(4):
            rc, out = run_compile(bug["env"], wd, bug["modules"])
            if rc == 0:
                break
            failing = set(FAILED.findall(out))
            drop = [m for m in bug["modules"] if m not in keep and artifact_of(os.path.join(wd, m)) in failing]
            if not drop or len(dropped) >= 3:
                # Last resort: only the failing tests' modules (what their upstream modules need may be absent offline).
                only = [m for m in bug["modules"] if m in keep]
                if only and only != bug["modules"] and run_compile(bug["env"], wd, only)[0] == 0:
                    dropped += [m for m in bug["modules"] if m not in keep]
                    bug["modules"] = only
                    break
                print(bug_id, "still fails:", (maven_errors(out) or out[-1500:])[:1500])
                return False
            dropped += drop
            bug["modules"] = [m for m in bug["modules"] if m not in drop]
        else:
            return False
        if dropped:
            original = json.load(open(path))
            bug.setdefault("modules_original", original["modules"])
            bug["modules_dropped"] = sorted(set(bug.get("modules_dropped", [])) | set(dropped))
            json.dump(bug, open(path, "w"), indent=1)
        print(bug_id, "compiles", "after dropping " + ", ".join(dropped) if dropped else "as is")
        return True
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    ok = [prune(b) for b in sys.argv[1:]]
    sys.exit(0 if all(ok) else 1)
