"""Where bitless keeps its own files: the runs, what it read from the vendors and what its version checks found."""
import contextlib
import fcntl
import os
import shutil
import sys
import time

STATE = os.path.realpath(os.environ.get("FH_STATE") or os.path.expanduser("~/.local/state/bitless"))
RUNS = os.path.join(STATE, "runs")
# Runs bitless's own scripts. On macOS any other can be on PATH, and have started this one.
PYTHON = "/usr/bin/python3" if sys.platform == "darwin" else sys.executable
# A run that nothing has touched for this long is deleted: Claude Code does not keep its sessions longer either.
KEEP_S = 30 * 86400


def private():
    """Make the folder, for this user alone: it holds whole conversations."""
    os.makedirs(STATE, exist_ok=True)
    os.chmod(STATE, 0o700)


def touched(run, since):
    """Whether a file of the run was written after `since`."""
    for folder, _, files in os.walk(run):
        for name in files:
            with contextlib.suppress(OSError):
                if os.lstat(os.path.join(folder, name)).st_mtime > since:
                    return True
    return False


def tidy():
    """Delete the old runs, once a day."""
    stamp, now = os.path.join(STATE, "tidied"), time.time()
    if os.path.exists(stamp) and now - os.path.getmtime(stamp) < 86400:
        return
    open(stamp, "w").close()
    for name in os.listdir(RUNS):
        run = os.path.join(RUNS, name)
        if touched(run, now - KEEP_S):
            continue
        with contextlib.suppress(OSError), open(os.path.join(run, "lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # One that started meanwhile has written its number there.
            if not touched(run, now - KEEP_S):
                shutil.rmtree(run)
