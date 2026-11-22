"""A time limit for `defects4j compile && defects4j test`.

A candidate patch can make a test loop forever; without a limit the agent then waits until the
job's wall-clock limit kills it, and the bug is recorded as unfinished. With the limit the run is
stopped (the whole process group: the shell, ant and the forked test JVMs), the change is undone
like any other failed run, and the agent is told why, so it can continue.
"""
import os
import signal
import subprocess

TEST_TIMEOUT = int(os.environ.get("RA_TEST_TIMEOUT", "1200"))       # seconds


def timeout_message() -> str:
    return ("The test run did not finish within " + str(TEST_TIMEOUT) + " seconds and was stopped: the change probably makes "
            "a test loop forever or run far too long. The change was undone; try a different fix.")


def run_tests_command(cmd: str, cwd: str):
    """Like subprocess.run([cmd], shell=True, capture_output=True, encoding="utf8", cwd=cwd); None if it timed out."""
    proc = subprocess.Popen([cmd], shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            encoding="utf8", start_new_session=True)
    try:
        out, err = proc.communicate(timeout=TEST_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        return None
    return subprocess.CompletedProcess([cmd], proc.returncode, out, err)
