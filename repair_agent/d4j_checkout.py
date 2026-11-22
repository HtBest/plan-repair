"""Defects4J checkouts that stay fast for SVN projects on a shared filesystem.

RepairAgent checks the buggy version out again after every test run to undo its
changes. For an SVN project such as Chart one `defects4j checkout` onto the shared
filesystem takes one to two hours, so a run never gets past a few cycles.

- A checkout over an existing workspace resets it to the D4J_<Project>_<N>_BUGGY_VERSION
  tag that Defects4J commits, which touches only the changed files.
- With SPECREPAIR_CHECKOUT_CACHE set (best on node-local disk), a fresh checkout is
  made there once and copied to the workspace.
- Otherwise it is a plain `defects4j checkout`.
"""

import fcntl
import os
import shutil
import subprocess


def _defects4j_checkout(project, index, dest):
    result = subprocess.run(
        ["defects4j", "checkout", "-p", project, "-v", "{}b".format(index), "-w", dest],
        capture_output=True,
        encoding="utf8",
    )
    if result.returncode == 0 and os.path.isfile(os.path.join(dest, ".defects4j.config")):
        return ""
    return result.stderr or "missing {}".format(os.path.join(dest, ".defects4j.config"))


def _reset(project, index, dest):
    """Reset an existing workspace to the buggy version; False if that is not possible."""
    if not os.path.isfile(os.path.join(dest, ".defects4j.config")):
        return False
    tag = "D4J_{}_{}_BUGGY_VERSION".format(project, index)
    # A fresh checkout has no untracked or ignored files, except .svn/ for SVN projects
    for cmd in (["git", "reset", "--hard", "-q", tag], ["git", "clean", "-fdxq", "-e", ".svn"]):
        if subprocess.run(cmd, cwd=dest, capture_output=True).returncode != 0:
            return False
    return True


def checkout(project, index, dest):
    """Make dest the buggy version of project-index. Returns "" or the error."""
    if _reset(project, index, dest):
        return ""
    if os.path.exists(dest):
        shutil.rmtree(dest)
    cache = os.environ.get("SPECREPAIR_CHECKOUT_CACHE")
    if not cache:
        return _defects4j_checkout(project, index, dest)

    os.makedirs(cache, exist_ok=True)
    pristine = os.path.join(cache, "{}_{}_buggy".format(project.lower(), index))
    with open(pristine + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not os.path.isfile(os.path.join(pristine, ".defects4j.config")):
            shutil.rmtree(pristine, ignore_errors=True)
            error = _defects4j_checkout(project, index, pristine)
            if error:
                shutil.rmtree(pristine, ignore_errors=True)
                return error
    shutil.copytree(pristine, dest, symlinks=True)
    return ""
