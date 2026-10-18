"""Bounded subprocesses whose descendants are stopped on timeout."""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time


def process_tree_rss(pid):
    listing=subprocess.run(['ps','-axo','pid=,ppid=,rss='],capture_output=True,text=True,timeout=2)
    rows=[tuple(map(int,line.split())) for line in listing.stdout.splitlines() if len(line.split())==3]
    selected={pid}
    while True:
        expanded=selected|{child for child,parent,rss in rows if parent in selected}
        if expanded==selected:break
        selected=expanded
    return sum(rss for child,parent,rss in rows if child in selected)


def stop_tree(process):
    # Descendants may start their own sessions (e.g. Joern), so stopping only
    # the original process group is insufficient.
    listing=subprocess.run(['ps','-axo','pid=,ppid='],capture_output=True,text=True,timeout=5)
    rows=[tuple(map(int,line.split())) for line in listing.stdout.splitlines() if len(line.split())==2]
    selected={process.pid}
    while True:
        expanded=selected|{pid for pid,parent in rows if parent in selected}
        if expanded==selected:break
        selected=expanded
    for pid in sorted(selected,reverse=True):
        try:
            if os.getpgid(pid)==pid:os.killpg(pid,signal.SIGKILL)
            else:os.kill(pid,signal.SIGKILL)
        except ProcessLookupError:pass


def run_process(argv, *, cwd, env=None, timeout=600):
    process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, start_new_session=True)
    stopped=threading.Event();peak=[0];samples=[0];started=time.monotonic()
    def monitor():
        while not stopped.is_set():
            try:peak[0]=max(peak[0],process_tree_rss(process.pid));samples[0]+=1
            except (OSError,ValueError,subprocess.TimeoutExpired):pass
            stopped.wait(.25)
    thread=threading.Thread(target=monitor,daemon=True);thread.start()
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except BaseException as exc:
        stop_tree(process)
        process.communicate()
        if isinstance(exc,subprocess.TimeoutExpired):exc.peak_tree_rss_kib_sampled=peak[0] if samples[0] else None
        raise
    finally:
        stopped.set();thread.join(timeout=3)
    result=subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
    result.peak_tree_rss_kib_sampled=peak[0] if samples[0] else None
    result.rss_sampling_seconds=.25;result.elapsed_seconds=time.monotonic()-started
    return result
