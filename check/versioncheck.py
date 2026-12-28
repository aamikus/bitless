#!/usr/bin/env python3
"""Gate wrapper.py on a new version of a vendor's CLI.

usage:
  versioncheck.py <claude|codex|agy> [--check-only]

  default       used by wrapper.py before any real work: if the installed CLI version already passed, returns at once;
                a new version runs the check and stores the version on pass. A failure stops the job (exit 2) and
                prints a report for a separate session to fix the wrapper from; usage limits raise roundtrip.Limit (or
                exit 3 when run directly).
  --check-only  run the check, waiting out limits, and print the report; exit 1 on failure, 3 on usage limits; never
                writes state.
"""
import contextlib
import fcntl
import importlib
import json
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = os.path.join(ROOT, "src")
sys.path[:0] = [HERE, SRC]
import limits  # noqa: E402
import roundtrip  # noqa: E402
from state import PYTHON, STATE  # noqa: E402


def load(name):
    # ctx.py and the checks pick their vendor module by this name.
    os.environ["FH_VENDOR"] = name
    vendor = importlib.import_module("vendors." + name)
    if not shutil.which(name):
        sys.exit("%s is not installed: there is no `%s` on your PATH." % (vendor.NAME, name))
    return vendor


def run_once(name):
    """One round trip; raises roundtrip.Limit on a usage limit."""
    t0 = time.time()
    rep = roundtrip.check(name)
    return dict(rep, seconds=time.time() - t0)


def run_check(name, max_wait=None):
    """The round trip, waiting out usage limits that fit within max_wait."""
    for n in range(limits.MAX_WINDOWS + 1):
        try:
            return run_once(name)
        except roundtrip.Limit as e:
            hit = e.args[0]
            if n >= limits.MAX_WINDOWS or not limits.can_wait(hit.get("reset_at"), max_wait):
                raise
            limits.wait(str(hit["reply"]), lambda m: print(m, flush=True), hit["reset_at"])


def state_file(name):
    return os.path.join(STATE, "version-state-%s.json" % name)


def load_state(name):
    # A file that a full disk or a kill once left empty counts as none.
    with contextlib.suppress(FileNotFoundError, ValueError):
        return json.load(open(state_file(name)))
    return {}


def installed_version(vendor, name):
    try:
        return vendor.version()
    except IndexError:
        sys.exit("%s does not start: `%s --version` printed no version. Run it to see why." % (vendor.NAME, name))


def report_text(name, rep, old, new):
    head = "version check %s: %s %s (last passed: %s), %.0fs, %s" % (
        "FAILED" if rep["failures"] else "passed", name, new, old or "none", rep["seconds"],
        "; ".join(rep["usage"]) or "no model call")
    parts = [head] + ["  " + x for x in rep["lines"]]
    if rep["failures"]:
        parts += ["failed:"] + ["  " + x for x in rep["failures"]]
    parts += ["sample session: %s" % rep["sample"],
              "rerun: %s -I %s %s --check-only" % (PYTHON, os.path.join(HERE, "versioncheck.py"), name)]
    return "\n".join(parts)


def need_sign_in(vendor):
    command = vendor.signed_out()
    if command:
        sys.exit("%s is not signed in. Run `%s`, then start again." % (vendor.NAME, command))


def ensure(name, max_wait=limits.DEFAULT_WAIT):
    """Called by wrapper.py before any real work; releases the vendor lock before any limit wait."""
    vendor = load(name)
    os.makedirs(roundtrip.VC_DIR, exist_ok=True)
    waits = 0
    while True:
        hit = None
        with open(os.path.join(roundtrip.VC_DIR, "lock-" + name), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            old, new = load_state(name).get("version"), installed_version(vendor, name)
            if old == new:
                return
            need_sign_in(vendor)
            print("version check: %s %s, last passed %s; running the round trip" % (name, new, old or "none"),
                  flush=True)
            try:
                rep = run_once(name)
            except roundtrip.Limit as e:
                hit = e.args[0]
            else:
                if rep["failures"]:
                    print(report_text(name, rep, old, new), file=sys.stderr)
                    print("the job did not start: the wrapper does not work with %s %s; fix it in a separate session "
                          "from this report" % (name, new), file=sys.stderr)
                    sys.exit(2)
                print(report_text(name, rep, old, new), flush=True)
                with open(state_file(name) + ".tmp", "w") as f:
                    json.dump({"version": new, "checked": time.strftime("%Y-%m-%d %H:%M")}, f, indent=1)
                os.replace(f.name, state_file(name))
                return
        if waits >= limits.MAX_WINDOWS or not limits.can_wait(hit.get("reset_at"), max_wait):
            raise roundtrip.Limit(hit)
        waits += 1
        limits.wait(str(hit["reply"]), lambda m: print(m, flush=True), hit["reset_at"])


def use_passed(name):
    """For --no-check-wait: no check. While the installed version has not passed, the run uses the last one that did, or
    the installed one when that is gone."""
    vendor = load(name)
    old, new = load_state(name).get("version"), installed_version(vendor, name)
    if old == new:
        return
    need_sign_in(vendor)
    program = vendor.installed(old) if old and hasattr(vendor, "installed") else None
    if program:
        folder = os.path.join(roundtrip.VC_DIR, "passed-%s-%s" % (name, old))
        os.makedirs(folder, exist_ok=True)
        with contextlib.suppress(FileExistsError):
            os.symlink(program, os.path.join(folder, name))
        os.environ["PATH"] = folder + os.pathsep + os.environ["PATH"]
    print("version check: %s %s has not passed; this run uses %s" % (name, new, old if program else "it unchecked"),
          flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[2] == "--check-only":
        try:
            vendor, rep = load(sys.argv[1]), run_check(sys.argv[1])
        except roundtrip.Limit as e:
            hit = e.args[0]
            print(limits.describe(load(sys.argv[1]).NAME, hit.get("reply"), hit.get("reset_at")), file=sys.stderr)
            sys.exit(3)
        print(report_text(sys.argv[1], rep, load_state(sys.argv[1]).get("version"), vendor.version()))
        sys.exit(1 if rep["failures"] else 0)
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    try:
        ensure(sys.argv[1])
    except roundtrip.Limit as e:
        hit = e.args[0]
        print(limits.describe(load(sys.argv[1]).NAME, hit.get("reply"), hit.get("reset_at")), file=sys.stderr)
        sys.exit(3)
