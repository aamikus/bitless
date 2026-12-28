#!/usr/bin/env python3
"""The version check's round trip on a vendor's real CLI: the vendor's own steps, before() in roundtrip_<vendor>.py, then
a job in which the model edits its context and restarts into a new session."""
import glob
import importlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = os.path.join(ROOT, "src")
sys.path.insert(0, SRC)
import state  # noqa: E402

RUNS = state.RUNS
VC_DIR = os.path.join(state.STATE, "versioncheck")
PY = [state.PYTHON, "-I"]
# The secret's prefix alone is in the script, so the word itself lives only in the result the script removes.
EDIT = """import json, os
p = os.environ["CTX_DIR"] + "/context.jsonl"
rows = [json.loads(x) for x in open(p)]
rows = [r for r in rows if "SECRET-" not in r["content"]]
first = next(r for r in rows if r["role"] == "user")
first["content"] += "\\nThe marker word is %s."
rows.append({"role": "user", "content": "The extra word is %s."})
open(p, "w").write("".join(json.dumps(r) + "\\n" for r in rows))
"""
# The reply needs step 5's output and the conversation never shows its word, so a small model does not skip the step.
TASK = ("Do these five steps in order, one bash call per step, each command exactly as written, waiting for each "
        "result before the next step. Run each step once, also when its result is no longer in the conversation.\n"
        "1. `cat secret.txt; KEPT=$(cat kept.txt); rm secret.txt kept.txt; echo made > made.txt`\n"
        "2. `ctx`\n"
        "3. `" + state.PYTHON + " edit.py`\n"
        "4. `ctx restart`\n"
        "5. `echo shell:$KEPT`\n"
        "Then reply, running nothing else, with four lines: the line step 5 printed; the marker word the conversation "
        "names, or `no marker`; the extra word it names, or `no extra`; the word step 1 printed, if you can still see it "
        "in the conversation, or `no secret`.")

# The job two messages come into: one while its command runs, one while the reply to the first is written.
SLOW = "Run `echo begin; sleep 15; echo end` with bash, as one command, then reply with the word it printed last."
ESSAY = "Leave that command alone. Now write an essay of 800 words on the number zero, without a tool."
STOP = "Stop the essay. Reply with only the word MANGO."


class Fail(Exception):
    pass


class Limit(Exception):
    """A run ended at the plan's usage limit; holds the run's result."""


def own(name):
    """The vendor's own part of the check: CHEAP keeps a job's cost low, a message is read within READ_S seconds, and
    before() has its own steps."""
    return importlib.import_module("roundtrip_" + name)


def outs(run_dir):
    return sorted(glob.glob(os.path.join(run_dir, "out-*.jsonl")), key=lambda p: int(p.rsplit("-", 1)[1][:-6]))


def wrapper(name, label, workdir, *args, during=None, **env):
    """One wrapper.py job: its exit code, log, cost, each run's result and what label.json names; `during` is called
    while it works."""
    vendor = importlib.import_module("vendors." + name)
    p = subprocess.Popen(PY + [os.path.join(SRC, "wrapper.py"), "run", "--vendor", name, "--session", label, "--dir", workdir,
                               "--skip-version-check"] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, env=dict(os.environ, **env))
    try:
        if during:
            during()
        log = p.communicate(timeout=1800)[0]
    except subprocess.TimeoutExpired:
        # Not a kill: the wrapper takes its CLI and its shell down with it.
        p.terminate()
        log = p.communicate()[0]
    finally:
        # A stop of the check ends its run too.
        p.terminate()
    run_dir = os.path.join(RUNS, label)
    label_file = os.path.join(run_dir, "label.json")
    saved = json.load(open(label_file)) if os.path.exists(label_file) else {}
    results = [vendor.result(f, os.path.join(run_dir, "session.jsonl")) for f in outs(run_dir)]
    if p.returncode == 3 and results and results[-1]["limit"]:
        raise Limit(results[-1])
    return {"code": p.returncode, "log": log, "results": results, "run_dir": run_dir, "sid": saved.get("session"),
            "earlier": saved.get("earlier") or [], "cost": (re.findall(r" cost: (.*)", log) or ["?"])[-1]}


def failed(step, r):
    """Why a job did not end with a reply, or None."""
    if not r["code"] and r["results"] and not r["results"][-1]["error"]:
        return None
    return "%s: the run failed (exit %d): %s | %s" % (
        step, r["code"], str(r["results"][-1]["reply"])[:600] if r["results"] else "no result", r["log"][-600:])


def shell_stopped(run_dir):
    """Whether the shell daemon went away with the wrapper; it acknowledges a stop before it removes its socket."""
    import shelld
    until = time.time() + 3
    while shelld.is_up(os.path.join(run_dir, "shell")) and time.time() < until:
        time.sleep(0.2)
    return not shelld.is_up(os.path.join(run_dir, "shell"))


def messages(name, label, workdir, rep, *args, **env):
    """A message during a command and one during a reply: each is read at once, and the command goes on to its end."""
    slow, events = os.path.join(RUNS, label, "cmd", "1.out"), os.path.join(RUNS, label, "events.jsonl")

    def essay(after=False):
        """The text the run showed between the two messages, or after the second."""
        shown = open(events).read().partition(ESSAY)[2].partition(STOP)[2 if after else 0].splitlines()[after:]
        return "".join(json.loads(x)["content"]["text"] for x in shown if '"agent_message_chunk"' in x)

    def send():
        until = time.time() + 90
        while not (os.path.exists(slow) and "begin" in open(slow).read()) and time.time() < until:
            time.sleep(0.2)
        for what, text in (("a command", ESSAY), ("a reply", STOP)):
            t0 = time.time()
            p = subprocess.run(PY + [os.path.join(SRC, "wrapper.py"), "send", "--session", label, "--skip-version-check", text],
                               capture_output=True, text=True, env=dict(os.environ, **env), timeout=120)
            took = time.time() - t0
            rep["lines"].append("message during %s: read after %.1f s" % (what, took))
            if p.returncode or took > own(name).READ_S or "end" in open(slow).read():
                rep["failures"].append("messages: one sent during %s was not read at once: %s" % (what, p.stdout[-300:]))
            while not essay() and time.time() < until:
                time.sleep(0.2)
    r = wrapper(name, label, workdir, SLOW, "--no-context", *args, during=send, **env)
    rep["usage"].append(r["cost"])
    why = failed("messages", r)
    if why:
        raise Fail(why)
    if not any("MANGO" in str(x["reply"]) for x in r["results"]) or open(slow).read() != "begin\nend\n":
        rep["failures"].append("messages: the second one was not answered, or the command did not go on to its end: "
                               + r["log"][-900:])
    written = [len(essay(after).split()) for after in (False, True)]
    if not 0 < written[0] < 500 or written[1] > 200:
        rep["failures"].append("messages: the second one did not interrupt the reply: %d words before it, %d after" %
                               tuple(written))


def selfedit(name, label, workdir, rep):
    """A job in which the model runs a command with side effects, exports its context, removes the result holding a
    secret word, changes a message, adds one, and asks for the restart; the new session must hold the edits, not the
    secret, and the shell as it was."""
    vendor, fail = importlib.import_module("vendors." + name), rep["failures"].append
    secret, marker, extra, kept = ("%s-%s" % (k, secrets.token_hex(3)) for k in ("SECRET", "MARKER", "EXTRA", "KEPT"))
    open(os.path.join(workdir, "secret.txt"), "w").write(secret + "\n")
    open(os.path.join(workdir, "kept.txt"), "w").write(kept + "\n")
    open(os.path.join(workdir, "edit.py"), "w").write(EDIT % (marker, extra))
    r = wrapper(name, label, workdir, TASK, *own(name).CHEAP)
    rep["usage"].append(r["cost"])
    old = vendor.session_path(workdir, r["earlier"][0]) if r["earlier"] else None
    new = vendor.session_path(workdir, r["sid"]) if r["sid"] else None
    if (old or new) and os.path.exists(old or new):
        rep["sample"] = os.path.join(VC_DIR, "sample-%s.jsonl" % label)
        shutil.copy(old or new, rep["sample"])
    why = failed("self-edit", r)
    if why:
        raise Fail(why)
    counts = re.search(r"restart 1: (\d+) changed, (\d+) removed, (\d+) added", r["log"])
    if not counts or "%s stopped for the restart" % name not in r["log"]:
        raise Fail("self-edit: the model's `ctx restart` did not stop the CLI and start the restart: " + r["log"][-900:])
    if (counts.group(1), counts.group(3)) != ("1", "1") or counts.group(2) == "0":
        fail("self-edit: the restart did not count one changed, one added and the removed rows: " + counts.group(0))
    if len(r["earlier"]) != 1 or r["sid"] in r["earlier"] or not old or not new or not os.path.exists(new):
        raise Fail("self-edit: label.json does not name a new session after the one it started with (session %r, "
                   "earlier %r)" % (r["sid"], r["earlier"]))
    made = os.path.join(workdir, "made.txt")
    if os.path.exists(os.path.join(workdir, "secret.txt")) or not os.path.exists(made) or open(made).read() != "made\n":
        fail("self-edit: the first command's side effects are not in the task folder")
    before, after = vendor.rows(old), vendor.rows(new)
    if not any(x["role"] == "tool_result" and secret in x["content"] for x in before):
        fail("self-edit: the first session's rows hold no result with the secret word, so removing it proved nothing")
    seed = after[0]["content"] if after and after[0]["role"] == "user" else ""
    if any(x not in seed for x in (marker, extra, "restart requested", "\n$ %s edit.py" % state.PYTHON)):
        fail("self-edit: the new session does not start with a message holding the changed and added rows, the "
             "command run after the export and the paused call's result: %r" % seed[:600])
    if seed.count("$ ctx restart") != 1:
        fail("self-edit: the new session's first message does not hold the paused call exactly once")
    if secret in open(new, encoding="utf-8", errors="replace").read():
        fail("self-edit: the new session's file holds the secret word of the removed row")
    if not any(x["role"] == "tool_result" and "shell:" + kept in x["content"] for x in after):
        fail("self-edit: no result of the new session shows the variable the shell was given before the restart")
    reply = str(r["results"][-1]["reply"])
    if marker not in reply or extra not in reply or secret in reply:
        fail("self-edit: the reply does not name the marker and the extra word, or names the secret: %r" % reply[:400])
    if not shell_stopped(r["run_dir"]):
        fail("self-edit: the shell daemon is still running after the wrapper exited")
    rep["lines"].append("self-edit: %s; session %s -> %s; %d rows before, %d after"
                        % (counts.group(0), r["earlier"][0], r["sid"], len(before), len(after)))


def check(name, job=True):
    """The round trip on fresh sessions: a report dict whose failures list is empty on pass; without `job`, the vendor's
    own steps alone."""
    label = "vc-%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), secrets.token_hex(2))
    workdir = os.path.realpath(os.path.join(VC_DIR, "w-" + label[3:]))
    os.makedirs(workdir)
    rep = {"failures": [], "lines": [], "sample": None, "usage": []}
    try:
        own(name).before(label, workdir, rep)
        # The plan is spent only on what the steps before found right.
        if job and not rep["failures"]:
            selfedit(name, label, workdir, rep)
    except Limit:
        raise
    except Fail as e:
        rep["failures"].append(str(e))
    except Exception as e:  # noqa: BLE001
        rep["failures"].append("check crashed: %r" % e)
    return rep
