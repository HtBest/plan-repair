"""Shared helpers for the SWE-bench-Live (Java) adapter.

Everything here is new code used only by the swebench_live/ scripts and the
Defects4J-compatible shim in swebench_live/bin/. Nothing in RepairAgent imports it.

Layout of the data directory (SWEL_DATA, outside repair_agent/ so that
run_isolated_job-style copies do not duplicate gigabytes):

    $SWEL_DATA/hf/java.jsonl            raw dataset rows (Java split)
    $SWEL_DATA/candidates.json          rows that passed the automatic filters
    $SWEL_DATA/bug_labels.csv           manual bug/feature labels
    $SWEL_DATA/images/<iid>/            apptainer sandbox of the task image
    $SWEL_DATA/envs/<iid>/env.json      JDK / Maven / module info
    $SWEL_DATA/envs/<iid>/pristine/     repo at base_commit + test_patch
    $SWEL_DATA/meta/                    Defects4J-format metadata (see build_dataset.py)
    $SWEL_DATA/bugs_list.txt            "<Project> <index>" lines for the runner
"""

import glob
import json
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET

DEFAULT_DATA = "/project/pi_juanzhai_umass_edu/spec-repair-test/swel_data"
PROJECT_PREFIX = "Swel"
SEPARATOR = "-" * 80

# Plugins that must not make a candidate fix fail (formatting/licence/coverage checks)
# and that may try to reach the network.
MAVEN_SKIP_FLAGS = [
    "-Dspotless.check.skip=true", "-Dspotless.apply.skip=true", "-Dcheckstyle.skip=true",
    "-Denforcer.skip=true", "-Drat.skip=true", "-Dlicense.skip=true", "-Dmaven.javadoc.skip=true",
    "-Djacoco.skip=true", "-Dgpg.skip=true", "-Dspotbugs.skip=true", "-Dpmd.skip=true",
    "-Dcpd.skip=true", "-Dmaven.source.skip=true", "-Danimal.sniffer.skip=true",
    "-Dformatter.skip=true", "-Dsort.skip=true", "-Dimpsort.skip=true", "-Djapicmp.skip=true",
    "-Drevapi.skip=true", "-Dmodernizer.skip=true", "-Dbuildnumber.skip=true",
]


def data_dir():
    return os.environ.get("SWEL_DATA", DEFAULT_DATA)


def meta_dir():
    return os.environ.get("SWEL_META", os.path.join(data_dir(), "meta"))


def project_name_for(repo):
    """'langchain4j/langchain4j' -> 'SwelLangchain4j'.

    No '_' or '.' allowed: agent.py rewrites project names containing them.
    """
    name = repo.split("/")[-1]
    parts = re.split(r"[^A-Za-z0-9]+", name)
    return PROJECT_PREFIX + "".join(p[:1].upper() + p[1:] for p in parts if p)


def is_swel_project(name):
    return str(name).startswith(PROJECT_PREFIX)


def bug_key(project, index):
    return "{}-{}".format(project, index)


def load_bug(project, index):
    with open(os.path.join(meta_dir(), "bugs", bug_key(project, index) + ".json")) as f:
        return json.load(f)


def load_rows(path=None):
    path = path or os.path.join(data_dir(), "hf", "java.jsonl")
    with open(path, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def split_test_id(test_id):
    """'a.b.C::m', 'a.b.C#m' -> ('a.b.C', 'm'); None if not of that form."""
    parts = re.split(r"::|#", test_id, maxsplit=1)
    if len(parts) != 2:
        return None
    cls, meth = parts[0].strip(), parts[1].strip()
    if not re.fullmatch(r"[\w.$]+", cls) or "." not in cls:
        return None
    return cls, meth


def git_apply(repo, patch_file, reverse=False):
    """`git apply` on a plain directory.

    Our copies have no .git but live inside the spec-repair-test repository; without a ceiling,
    git discovers that outer repository and silently skips every path outside it (rc=0).
    """
    env = dict(os.environ)
    env["GIT_CEILING_DIRECTORIES"] = os.path.dirname(os.path.abspath(repo))
    cmd = ["git", "-c", "safe.directory=*", "apply", "--whitespace=nowarn"] + (["-R"] if reverse else []) + [patch_file]
    p = subprocess.run(cmd, cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return p.returncode == 0, p.stderr


def patch_files(patch):
    return re.findall(r"^diff --git a/(\S+) b/", patch, re.M)


# Files that do not affect behaviour; Defects4J's src.patch likewise contains source changes only.
DOC_FILE = re.compile(r"(\.(md|txt|adoc|rst)$|(^|/)(release-notes|docs?|src/site)/|(^|/)\.gitignore$"
                      r"|(^|/)(CHANGELOG|CREDITS|VERSION|NOTICE|AUTHORS)[^/]*$)", re.I)


def split_patch(patch):
    """Split a multi-file diff -> list of (path, block_text)."""
    blocks = re.split(r"(?m)^(?=diff --git )", patch)
    out = []
    for b in blocks:
        m = re.match(r"diff --git a/(\S+) b/", b)
        if m:
            out.append((m.group(1), b))
    return out


def source_patch(patch):
    """(code_patch, java_files, other_code_files, dropped_doc_files) for a gold patch."""
    keep, java, other, docs = [], [], [], []
    for path, block in split_patch(patch):
        if DOC_FILE.search(path):
            docs.append(path)
            continue
        keep.append(block)
        (java if path.endswith(".java") else other).append(path)
    return "".join(keep), java, other, docs


# ---------------------------------------------------------------- Maven


def maven_root(env):
    """Directory (relative to the repo) holding the root pom.xml; '.' for most repos."""
    return env.get("maven_root") or "."


def maven_base_cmd(env, repo_dir, online=False):
    """Command prefix that runs Maven (offline by default) with the JDK and repository from the image."""
    root = maven_root(env)
    cmd = None
    for d in (repo_dir, os.path.join(repo_dir, root)):
        mvnw = os.path.join(d, "mvnw")
        if os.path.exists(mvnw):
            cmd = [mvnw] if os.access(mvnw, os.X_OK) else ["sh", mvnw]
            break
    cmd = cmd or [env["mvn"]]
    if root != ".":
        cmd += ["-f", os.path.join(repo_dir, root, "pom.xml")]
    cmd += ([] if online else ["-o"]) + ["-B", "-Dmaven.repo.local=" + env["m2_repository"]]
    if env.get("settings_xml"):
        cmd += ["-s", env["settings_xml"]]
    return cmd + MAVEN_SKIP_FLAGS


def offline_resolution_failed(out):
    return "in offline mode" in out or "offline mode and the artifact" in out


def maven_env(env):
    e = dict(os.environ)
    e["JAVA_HOME"] = env["java_home"]
    e["PATH"] = os.path.join(env["java_home"], "bin") + os.pathsep + e.get("PATH", "")
    e["MAVEN_USER_HOME"] = env["m2_home"]
    e.pop("MAVEN_OPTS", None)
    return e


def module_args(modules, env=None):
    """-pl for the given repo-relative modules; none when the root module is involved."""
    if isinstance(modules, str):
        modules = [modules]
    root = maven_root(env or {})
    mods = set()
    for m in modules:
        if not m:
            continue
        rel = os.path.relpath(m, root) if root != "." else m
        mods.add(rel.replace(os.sep, "/"))
    if not mods or "." in mods:
        return []
    return ["-pl", ",".join(sorted(mods))]


def build_failed_for_environment(out):
    """Extra Maven flags when a build failed for a reason of this offline environment, not of the code: a sibling module's
    SNAPSHOT that is not in the local repository (build it from source: -am), or an exec check of a tool the image had
    but this host lacks (e.g. `thrift --version`). [] otherwise."""
    if offline_resolution_failed(out):
        return ["-am"]
    if "exec-maven-plugin" in out and "Command execution failed" in out:
        return ["-Dexec.skip=true"]
    return []


def run_maven(env, repo_dir, modules, goals, online=False, timeout=None, log=None):
    """Maven on `modules`; retried with the flags of build_failed_for_environment (up to twice) when it applies."""
    extra = []
    while True:
        args = module_args(modules, env)
        cmd = maven_base_cmd(env, repo_dir, online) + args + (extra if args else [f for f in extra if f != "-am"]) + goals
        rc, out = run(cmd, repo_dir, maven_env(env), timeout, log)
        more = [f for f in build_failed_for_environment(out) if f not in extra] if rc else []
        if not more or len(extra) >= 2:
            return rc, out
        extra += more


def run_compile(env, repo_dir, modules, timeout=None, log=None):
    return run_maven(env, repo_dir, modules, ["-q", "test-compile"], timeout=timeout, log=log)


def run_test_classes(env, repo_dir, modules, classes, timeout=None, log=None, online=False):
    """Run whole test classes (methods may depend on each other, e.g. @Order) and parse reports."""
    for m in modules:
        clear_reports(repo_dir, m)
    rc, out = run_maven(env, repo_dir, modules, [
        "test", "-Dtest=" + ",".join(sorted(set(classes))),
        "-Dsurefire.failIfNoSpecifiedTests=false", "-DfailIfNoTests=false", "-DtrimStackTrace=false",
    ], online=online, timeout=timeout, log=log)
    results = {}
    for m in modules:
        results.update(read_surefire(repo_dir, m))
    return rc, out, results


def run(cmd, cwd, env=None, timeout=None, log=None):
    """Run a command list; returns (returncode, combined output)."""
    try:
        # stdin=DEVNULL: Maven/forked JVMs must not read the runner's stdin (the bug list of the
        # `while read` loop in run_on_swebench_live.sh), which silently dropped later bugs.
        p = subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=timeout,
                           encoding="utf-8", errors="replace")
        out, rc = p.stdout, p.returncode
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        out += "\nTIMEOUT after {}s".format(timeout)
        rc = 124
    if log:
        with open(log, "w", encoding="utf-8") as f:
            f.write(" ".join(cmd) + "\n\n" + out)
    return rc, out


def surefire_dirs(repo_dir, module):
    base = repo_dir if module in ("", ".") else os.path.join(repo_dir, module)  # module is repo-relative
    return [os.path.join(base, "target", "surefire-reports")]


def clear_reports(repo_dir, module):
    for d in surefire_dirs(repo_dir, module):
        shutil.rmtree(d, ignore_errors=True)


def read_surefire(repo_dir, module, classes=None):
    """Parse TEST-*.xml -> {'cls::meth': {'status': PASS|FAIL|SKIP, 'type', 'message', 'trace'}}."""
    results = {}
    for d in surefire_dirs(repo_dir, module):
        for f in glob.glob(os.path.join(d, "TEST-*.xml")):
            try:
                root = ET.parse(f).getroot()
            except ET.ParseError:
                continue
            for tc in root.iter("testcase"):
                cls = tc.get("classname") or root.get("name") or ""
                name = tc.get("name") or ""
                # JUnit5 parameterized/dynamic names like 'm(String)[1]' -> 'm'
                meth = re.split(r"[\s(\[]", name, maxsplit=1)[0]
                if classes and cls not in classes:
                    continue
                key = "{}::{}".format(cls, meth)
                bad = tc.find("failure")
                if bad is None:
                    bad = tc.find("error")
                if bad is not None:
                    status = "FAIL"
                elif tc.find("skipped") is not None:
                    status = "SKIP"
                else:
                    status = "PASS"
                prev = results.get(key)
                if prev and prev["status"] == "FAIL":
                    continue  # keep the first failure of a parameterized method
                results[key] = {
                    "status": status,
                    "type": bad.get("type", "") if bad is not None else "",
                    "message": bad.get("message", "") if bad is not None else "",
                    "trace": (bad.text or "") if bad is not None else "",
                }
    return results


def d4j_failure_block(test_key, res):
    """One entry in Defects4J's failing_tests / trigger_tests format."""
    trace = res.get("trace", "").strip("\n")
    if not trace:
        head = res.get("type", "")
        if res.get("message"):
            head += ": " + res["message"]
        trace = head
    return "--- {}\n{}\n".format(test_key, trace)


def maven_errors(out, limit=60):
    lines = [l for l in out.splitlines() if l.startswith("[ERROR]")]
    return "\n".join(lines[:limit])
