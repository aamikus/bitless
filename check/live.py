#!/usr/bin/env python3
"""Offline checks of what goes into a run while it works, on checks.py's scripted CLI: messages, stops, commands and
failures that outlast a turn, the shell they leave, and the ACP server in front of it."""
import base64
import contextlib
import http.server
import fcntl
import io
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import unittest.mock

import acp
import checks
import machine
import shelld
import spawn
import state
from checks import PY, SRC, expect

# A command that outlasts the message sent while it runs.
SLOW = "run echo begin; sleep 3; echo end"
RUNS = state.RUNS
PREFIX = "fh-check-%d" % os.getpid()
# A sleep that only a stop ends, with a length no other process has.
NAP = "30.%d" % os.getpid()


@contextlib.contextmanager
def home(tmp, vendor, name):
    """An empty home whose CLI does what its messages say, the folder to work in, a label and the environment of a run.
    An ACP session is named for its folder, so all runs made here start with PREFIX; their folders go after."""
    folder = os.path.join(os.path.realpath(tmp), name)
    for rel, text in ((PREFIX + "/README", ""), ("limit", ""), ("talk", ""),
                      ("bin/" + vendor, checks.FAKE_CLI)):
        os.makedirs(os.path.dirname(os.path.join(folder, rel)), exist_ok=True)
        open(os.path.join(folder, rel), "w").write(text)
    os.chmod(os.path.join(folder, "bin", vendor), 0o755)
    try:
        yield folder, os.path.join(folder, PREFIX), PREFIX + "-" + name, dict(
            os.environ, HOME=folder, PATH=folder + "/bin:" + os.environ["PATH"])
    finally:
        for run in os.listdir(RUNS) if os.path.isdir(RUNS) else ():
            if run.startswith(PREFIX + "-"):
                shelld.stop(os.path.join(RUNS, run, "shell"))
                for where, _, files in os.walk(os.path.join(RUNS, run)):
                    for log in (os.path.join(where, f) for f in files if f == "acp.txt" or f.endswith(".log")):
                        said = open(log, errors="replace").read()
                        expect("Traceback" not in said, "a crash is in " + os.path.basename(log), said[-1500:])
                shutil.rmtree(os.path.join(RUNS, run), ignore_errors=True)
        with contextlib.suppress(OSError):
            os.remove(os.path.join(state.STATE, "codex-models-0.0-%d.json" % os.getpid()))


def until(done, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        if done():
            return True
        time.sleep(0.05)
    return False


def heard(folder):
    """The messages the CLI read, in order."""
    names = sorted((f for f in os.listdir(folder) if f.startswith("message-")), key=lambda f: int(f[8:]))
    return [open(os.path.join(folder, f)).read() for f in names]


def matching(pattern):
    """The processes whose command line has the pattern."""
    if sys.platform == "darwin":
        return list(map(int, subprocess.run(["pgrep", "-f", pattern], stdout=subprocess.PIPE).stdout.split()))
    # Not every Linux has pgrep.
    found = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        with contextlib.suppress(OSError), open("/proc/%s/cmdline" % pid, encoding="utf-8", errors="replace") as f:
            found += [int(pid)] * bool(re.search(pattern, f.read().replace("\0", " ")))
    return found


def running(pattern):
    return bool(matching(pattern))


def end_all(pattern):
    for pid in matching(pattern):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


class Run(subprocess.Popen):
    """A wrapper.py that may end in any way but a crash."""
    crashes = False

    def communicate(self, *args, **kwargs):
        got = super().communicate(*args, **kwargs)
        expect(self.crashes or "Traceback" not in got[0], "a run crashed", got[0])
        return got


def starter(label, env):
    """What starts wrapper.py on the label with a message: a run in the folder that comes first, if one does."""
    def start(message, *more):
        said = ["--", message]
        if len(message) > 100000:
            # Linux takes no argument of that length.
            said = ["--file", os.path.join(env["HOME"], "long-message")]
            open(said[1], "w").write(message)
        how = ["send"] if not more or more[0].startswith("--") else ["run", "--dir"]
        return Run(PY + [os.path.join(SRC, "wrapper.py")] + how + list(more) + [
                                "--skip-version-check", "--session", label] + said, env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                # Started in the background, these checks ignore it, and so would the run.
                                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    return start


def resumed(tmp):
    """What a run goes on with after a usage limit in the middle of its work, and after a restart that failed."""
    with home(tmp, "claude", "spent") as (folder, work, label, env):
        run = subprocess.run(PY + ["-c", checks.DRIVE, "run", "--dir", work, "--vendor", "claude", "--no-context",
                                   "--max-limit-wait", "none", "--skip-version-check", "--session", label, "spend"],
                             env=env, capture_output=True, text=True, timeout=60)
        said = run.stdout + run.stderr
        expect(run.returncode == 0 and heard(folder) == ["spend", "continue"] and "final: got continue" in said
               and not os.path.exists(os.path.join(RUNS, label, "limit.json")),
               "limit: a run that met it after its message was read gives the message again, or does not go on",
               run.returncode, heard(folder), said)
    for vendor in ("claude", "codex", "agy"):
        with home(tmp, vendor, vendor + "-unseeded") as (folder, work, label, env):
            start = starter(label, env)
            said = start("run echo first", work, "--vendor", vendor, "--no-context").communicate(timeout=30)[0]
            # As on a full disk: what the next session starts from cannot be written.
            run = start("run ctx > /dev/null; sed -i.old s/first/FIRST/ $CTX_DIR/context.jsonl; ctx restart; "
                        "mkdir $CTX_DIR/seed.json.tmp; touch ran")
            run.crashes = True
            said += run.communicate(timeout=60)[0]
            texts = heard(folder)
            expect(run.returncode == 0 and os.path.exists(os.path.join(work, "ran")) and len(texts) == 3
                   and texts[2].startswith("continue (the restart from your edited context failed"),
                   "restart (%s): one that fails does not go on in the old session" % vendor, run.returncode, texts, said)
            again = start("on").communicate(timeout=30)[0]
            expect(heard(folder)[3:] == ["on"] and "final: got on" in again,
                   "restart (%s): after a failed one the label takes no message" % vendor, again)


def careless(tmp):
    """A CLI that loses a message, refuses one, ends in the middle of a call or does not end at all."""
    with home(tmp, "claude", "mislaid") as (folder, work, label, env):
        start = starter(label, env)
        run = start("run echo begin; sleep 2", work, "--vendor", "claude", "--no-context")
        until(lambda: heard(folder))
        sent = start("mislay").communicate(timeout=60)[0]
        said = run.communicate(timeout=60)[0]
        expect(run.returncode == 0 and heard(folder)[1] == "mislay" and heard(folder).count("mislay") == 1
               and "stopped with a message unread" in said and "goes on: got mislay" in said, "careless: a message that the CLI took and never read is lost, or given twice",
               run.returncode, heard(folder), said, sent)
    with home(tmp, "codex", "refused") as (folder, work, label, env):
        start = starter(label, env)
        run = start("run echo begin; sleep 2", work, "--vendor", "codex", "--no-context")
        until(lambda: heard(folder))
        start("too late").communicate(timeout=60)
        said = run.communicate(timeout=60)[0]
        expect(run.returncode == 0 and heard(folder)[1:] == ["too late"] and "final: got too late" in said,
               "careless: a message that the CLI refused is lost, or given twice", run.returncode, heard(folder), said)
    with home(tmp, "claude", "dropped") as (folder, work, label, env):
        said = starter(label, env)("drop", work, "--vendor", "claude", "--no-context").communicate(timeout=60)[0]
        with open(os.path.join(RUNS, label, "events.jsonl")) as f:
            calls = [e for e in map(json.loads, f) if e.get("toolCallId") == "toolu_dropped"]
        expect([c["status"] for c in calls] == ["in_progress", "failed"] and "exit code 1" in said,
               "careless: a call that the CLI made and never ran is shown as", calls, said)
    with home(tmp, "claude", "deafened") as (folder, work, label, env):
        run = starter(label, env)("deafen", work, "--vendor", "claude", "--no-context")
        said = run.communicate(timeout=60)[0]
        expect(run.returncode == 0 and "claude stopped at its end" in said and "final: got deafen" in said
               and not running(re.escape(folder + "/bin/claude")), "careless: a CLI that does not end stays, or keeps the run",
               run.returncode, said)
    with home(tmp, "agy", "rewritten") as (folder, work, label, env):
        start, told = starter(label, env), []
        for text, more in (("RULE-ONE", (work, "--vendor", "agy")), ("RULE-TWO", ())):
            open(os.path.join(work, "AGENTS.md"), "w").write(text)
            said = start("x", *more).communicate(timeout=60)[0]
            told.append([re.findall("RULE-[A-Z]*", open(os.path.join(where, f)).read()) for where, _, files in
                         os.walk(os.path.join(RUNS, label)) for f in files if where.endswith("/.agents/agents")])
        expect(told == [[["RULE-ONE"]], [["RULE-TWO"]]], "the prompt of a session that goes on has the folder's instructions as",
               told, said)
    with home(tmp, "claude", "unnamed") as (folder, work, label, env):
        run = subprocess.run(PY + [os.path.join(SRC, "wrapper.py"), "run", "x"], env=env, capture_output=True, text=True)
        expect(run.returncode == 2 and "required: --session" in run.stderr, "a run without a name ends with", run.stderr)
        kept = os.path.join(folder, "state")
        os.mkdir(kept, 0o755)
        starter(label, dict(env, FH_STATE=kept))("x", folder + "/gone", "--vendor", "claude").communicate(timeout=60)
        expect(os.stat(kept).st_mode & 0o777 == 0o700, "the folder with all conversations is open to other users",
               oct(os.stat(kept).st_mode))
        # A run that a fork of another session started has the fork's variable in its environment.
        said = starter(label, dict(env, FH_FORKED="2099"))("x", work, "--vendor", "claude", "--no-context").communicate(timeout=60)[0]
        expect("cost: $0.2500" in said, "a run that a fork started does not count its own cost", said)
        os.mkdir(os.path.join(RUNS, label, "context.txt"))
        run = starter(label, env)("x", work, "--vendor", "claude")
        run.crashes = True
        said = run.communicate(timeout=60)[0]
        expect("IsADirectoryError" in said and open(os.path.join(RUNS, label, "ended")).read() == "1",
               "a run that crashed leaves the end of the one before it", said)


def gate(tmp):
    """The version check before a run: what it stores, and what a failure, a limit and a broken CLI leave."""
    with home(tmp, "claude", "gate") as (folder, work, label, env):
        held, version = os.path.join(folder, "state"), os.path.join(folder, "version")
        env = dict(env, FH_STATE=held)
        passed, asked = os.path.join(held, "version-state-claude.json"), os.path.join(folder, "asked")
        os.makedirs(os.path.join(held, "runs"))

        def run(does, *flags, command="run"):
            """A run whose round trip does `does`; returns its exit code, what it said and whether the CLI heard it."""
            before = len(heard(folder))
            stub = ("import sys; sys.path.insert(0, %r); import roundtrip\n"
                    "rep = {'failures': [], 'lines': [], 'sample': None, 'usage': []}\n"
                    "def check(name):\n    open(%r, 'a').write('x')\n    %s\n    return rep\n"
                    "roundtrip.check = check\n" % (os.path.dirname(os.path.abspath(__file__)), asked, does))
            p = subprocess.run(PY + ["-c", stub + checks.DRIVE, command, "--session", label, "--max-limit-wait", "0"]
                               + (["--vendor", "claude", "--dir", work, "--no-context", "hi"] if command == "run" else [])
                               + list(flags),
                               capture_output=True, text=True, env=env, timeout=60)
            tries = len(open(asked).read()) if os.path.exists(asked) else 0
            return p.returncode, p.stdout + p.stderr, len(heard(folder)) - before, tries

        try:
            open(version, "w").write("9.9.1 (Claude Code)")
            code, said, new, tries = run("rep['failures'].append('no shell')")
            expect((code, new, tries) == (2, 0, 1) and "failed:\n  no shell" in said and "the job did not start" in said
                   and not os.path.exists(passed), "version check: one that failed is not told, or the run starts", code, said)
            code, said, new, tries = run("raise roundtrip.Limit({'reply': 'You hit your limit', 'reset_at': None})")
            expect((code, new, tries) == (3, 0, 2) and "Traceback" not in said and not os.path.exists(passed),
                   "version check: a usage limit in it does not end the run as a limit", code, said)
            code, said, new, tries = run("pass", command="resume")
            expect((code, new, tries) == (0, 1, 3) and "got hi" in said, "version check: the resume that a limit in it names "
                   "does not bring the message to the CLI", code, new, said)
            os.remove(passed)
            code, said, new, tries = run("pass")
            expect((code, new, tries) == (0, 1, 4) and json.load(open(passed))["version"] == "9.9.1",
                   "version check: after one that passed the messages do not go in, or it is not stored", code, new, said)
            code, said, new, tries = run("pass")
            expect((code, new, tries) == (0, 1, 4), "version check: a version that passed is checked again", code, said)
            open(passed, "w").close()
            code, said, new, tries = run("pass", "--no-check-wait")
            expect((code, new, tries) == (0, 1, 4) and "has not passed" in said, "version check: a stored version that cannot "
                   "be read stops a run that does not wait for the check", code, said)
            code, said, new, tries = run("pass")
            expect((code, new, tries) == (0, 1, 5) and json.load(open(passed))["version"] == "9.9.1",
                   "version check: a stored version that cannot be read is not stored anew", code, said)
            open(version, "w").close()
            for flags in ((), ("--no-check-wait",)):
                code, said, new, tries = run("pass", *flags)
                expect((code, new, tries) == (1, 0, 5) and "`claude --version` printed no version" in said
                       and "Traceback" not in said, "version check: a CLI that does not start is told as", code, said)
        finally:
            shelld.stop(os.path.join(held, "runs", label, "shell"))


def nested(tmp):
    """A run that the model starts: the model hears of its end once, from the command that waited for it or by itself."""
    for vendor in ("claude", "codex", "agy"):
        with home(tmp, vendor, vendor + "-nested") as (folder, work, label, env):
            inner = "bitless run --vendor %s --session %s-%%s --dir %s 'run echo %%s'" % (
                vendor, label, work)
            said = starter(label, env)("run " + inner % ("one", "waited"), work, "--vendor", vendor, "--no-context").communicate(timeout=60)[0]
            held = open(os.path.join(RUNS, label, "cmd", "1.out")).read()
            expect("final: got run echo waited" in held and heard(folder)[1:] == ["run echo waited"],
                   "sub-run (%s): the model hears twice of one it waited for, or not at all" % vendor, held, heard(folder), said)
            # The second is still starting when the model has replied.
            slow = os.path.join(work, "slow")
            os.makedirs(slow)
            with open(os.path.join(slow, "dirname"), "w") as f:
                f.write("#!/bin/sh\nsleep 4\nPATH=/usr/bin:/bin exec dirname \"$@\"\n")
            os.chmod(f.name, 0o755)
            for name, before in ("two", ""), ("three", "PATH=%s:$PATH " % slow):
                known = len(heard(folder))
                said = starter(label, env)("run %s%s > /dev/null 2>&1 &" % (before, inner % (name, "alone"))).communicate(timeout=60)[0]
                told = [m for m in heard(folder)[known:] if "[bitless]" in m]
                expect(len(told) == 1 and "Run %s-%s ended with exit code 0" % (label, name) in told[0],
                       "sub-run (%s): the end of one that nobody waited for is told as" % vendor, heard(folder), said)


def seen(tmp):
    """A picture that `view` attaches reaches the model whole and once, with its command's result."""
    for vendor in ("claude", "codex", "agy"):
        with home(tmp, vendor, vendor + "-seen") as (folder, work, label, env):
            picture = checks.png(300, 200, random.Random(1).randbytes(180000))
            open(os.path.join(work, "a.png"), "wb").write(picture)
            said = starter(label, env)("run view a.png", work, "--vendor", vendor, "--no-context").communicate(timeout=60)[0]
            got = open(os.path.join(folder, "images")).read()
            sent = [b["data"] for b in json.loads(got.replace("[]", "") or "[]")]
            expect(sent == [base64.b64encode(picture).decode()] and "final: got run view a.png" in said,
                   "picture (%s): it does not reach the model whole and once" % vendor, len(sent), said)
            if vendor == "agy":
                rows = checks.agy.rows(os.path.join(RUNS, label, "session.jsonl"))
                expect([r["role"] for r in rows] == ["user", "assistant", "tool_result", "assistant"]
                       and rows[2]["content"].endswith("[image: %s/a.png]" % work), "picture (agy): `ctx` does not show it with "
                       "its command's result", rows)


def talk(tmp):
    """Messages to a working run and to an ended one, with the same command."""
    for vendor in ("claude", "codex", "agy"):
        with home(tmp, vendor, vendor + "-talk") as (folder, work, label, env):
            run_dir, start = os.path.join(RUNS, label), starter(label, env)
            run = start(SLOW, work, "--vendor", vendor, "--effort", "low", "--no-context")
            slow = os.path.join(RUNS, label, "cmd", "1.out")
            until(lambda: os.path.exists(slow) and "begin" in open(slow).read())
            t0, sender = time.time(), start("hello")
            told = sender.communicate(timeout=30)[0]
            took = time.time() - t0
            said = run.communicate(timeout=30)[0]
            expect(sender.returncode == 0 and "delivered" in told and took < 2.5,
                   "message (%s): one to a run in a command is not read before the command ends" % vendor, took, told, said)
            texts = heard(folder)
            expect(run.returncode == 0 and texts[:2] == [SLOW, "hello"] and open(slow).read() == "begin\nend\n",
                   "message (%s): the command it met did not go on to its end" % vendor, texts, said)
            expect(len(texts) == 3 and texts[2].startswith("[bitless] Command 1 ended: exit code 0\nbegin\nend")
                   and said.count("final: got [bitless] Command 1") == 1,
                   "message (%s): the run ended before the command it left running, or did not say that it ended" % vendor,
                   texts, said)
            expect(os.listdir(work) == ["README"], "run (%s): it leaves files of bitless's in the task folder" % vendor,
                   os.listdir(work))
            run = start("think")
            until(lambda: heard(folder)[3:] == ["think"])
            told = [start(message).communicate(timeout=30)[0] for message in ("think", "enough")]
            said = run.communicate(timeout=30)[0]
            expect(all("delivered" in x for x in told) and heard(folder)[4:] == ["think", "enough"]
                   and "enough" in said.split("final: ")[-1], "message (%s): two in a row to a thinking model do not "
                   "each interrupt it" % vendor, heard(folder), told, said)
            run = start("run echo slowly")
            until(lambda: heard(folder)[-1] == "run echo slowly")
            told = start("hello").communicate(timeout=30)[0]
            said = run.communicate(timeout=30)[0]
            expect("delivered" in told and re.search("final: got .*hello", said),
                   "message (%s): one that comes between the model's call and its command interrupts it" % vendor, told, said)
            run = start("run sh -c \"trap '' HUP; sleep %s; true\"" % NAP)
            until(lambda: running("^sleep " + NAP))
            start("hello").communicate(timeout=30)
            time.sleep(0.5)
            os.kill(int(open(os.path.join(run_dir, "lock")).read()), signal.SIGTERM)
            t0, said = time.time(), run.communicate(timeout=40)[0]
            expect(time.time() - t0 < 4 and not os.listdir(os.path.join(run_dir, "inbox")) and not running("^sleep " + NAP),
                   "stop (%s): the run goes on, or the command that a message left running does" % vendor, said)
            expect("stopped with the wrapper" not in said, "stop (%s): the CLI is killed instead of asked to "
                   "end, and may not save its session" % vendor, said)
            calls = [json.load(open(os.path.join(folder, f))) for f in os.listdir(folder) if f.startswith("argv-")]
            efforts = {c[c.index("--effort") + 1] if "--effort" in c else None for c in calls} if vendor == "claude" else {
                open(os.path.join(folder, f)).read().replace("gemini-4-neon-", "") for f in os.listdir(folder)
                if f.startswith(("effort-", "model-"))}
            expect(sum("resume" in c for c in calls) == len(calls) - 1 and efforts == {"low"},
                   "message (%s): an ended run is not resumed with the settings it had" % vendor, calls)
            before = heard(folder)
            run = start("die")
            said = run.communicate(timeout=30)[0]
            expect(run.returncode == 1 and len(os.listdir(os.path.join(run_dir, "inbox"))) == 1,
                   "failure (%s): a CLI that fails before it reads a message is started again, or loses it" % vendor, said)
            if vendor == "claude":
                said = start("again").communicate(timeout=30)[0]
                expect(heard(folder)[len(before):] == ["die\n\nagain"],
                       "failure: a message left unread does not go with the next one", heard(folder), said)
                said = start("/cost").communicate(timeout=30)[0]
                expect(heard(folder)[-1].strip() == "/cost", "message: one that is a command of Claude Code's own does not "
                       "reach the model", heard(folder), said)
                # A run that takes seconds to stop, and a command that goes on a second after the stop.
                slow = "sh -c \\\"trap '' INT; sleep 5%s; true\\\"" % NAP
                run = start("run bitless run --session kid \"run %s\" > /dev/null 2>&1 & until [ -e go ]; do sleep 0.1; done; "
                            "sleep 1; touch late" % slow)
                until(lambda: running("^sleep 5" + NAP))
                start("hello").communicate(timeout=30)
                time.sleep(1)
                open(os.path.join(work, "go"), "w").close()
                os.kill(int(open(os.path.join(run_dir, "lock")).read()), signal.SIGTERM)
                said = run.communicate(timeout=40)[0]
                expect(not os.path.exists(os.path.join(work, "late")) and not running("^sleep 5" + NAP), "stop: a command "
                       "that a message left running goes on while the runs that the run started end", said)


def killed(tmp):
    """A shell that is killed, or loses its socket or its folder, while the model thinks, and one killed in the middle of
    a command."""
    with home(tmp, "claude", "killed") as (folder, work, label, env):
        start, cmds = starter(label, env), os.path.join(RUNS, label, "cmd")
        shell_dir = os.path.join(RUNS, label, "shell")
        daemon, sent = "shelld.py serve " + shell_dir, []
        for n, lose in enumerate((lambda: end_all(daemon),
                                  lambda: os.remove(shelld.sock_path(shell_dir)), lambda: shutil.rmtree(shell_dir)), 1):
            sent.append("think")
            run = start("think", *([] if n > 1 else [work, "--vendor", "claude", "--no-context"]))
            until(lambda: heard(folder) == sent and shelld.is_up(shell_dir))
            before = matching(daemon)
            lose()
            start("run echo back %d" % n).communicate(timeout=30)
            sent.append("run echo back %d" % n)
            said = run.communicate(timeout=60)[0]
            outs = [open(os.path.join(cmds, f)).read() for f in os.listdir(cmds) if f.endswith(".out")]
            expect(run.returncode == 0 and "back %d\n" % n in outs, "lost shell: a command after it is not run in a new one",
                   n, outs, said)
            expect(len(before) == 1 and until(lambda: not running(daemon)), "lost shell: it, or the one started in its place, "
                   "outlives the run", n, before)
        run = start("run echo once >> ran; kill -KILL $PPID; sleep 1")
        said = run.communicate(timeout=60)[0]
        steps = "".join(open(os.path.join(folder, f)).read() for f in os.listdir(folder) if f.startswith("steps-"))
        expect(run.returncode == 0 and open(os.path.join(work, "ran")).read() == "once\n" and "killed with the command half done"
               in steps, "lost shell: the command it was running is run again, or the model is not told", said, steps[-600:])
        t0, said = time.time(), start("run rm -r %s; sleep 0.5; echo on" % shell_dir).communicate(timeout=150)[0]
        expect(time.time() - t0 < 30, "lost shell: a command that its folder is removed under does not end", said)


def first(tmp):
    """What a label's first turn can leave behind: no session, a usage limit; and messages to the wrong run of it."""
    for vendor, other in (("claude", "codex"), ("codex", "agy"), ("agy", "claude")):
        with home(tmp, vendor, vendor + "-first") as (folder, work, label, env):
            start, inbox = starter(label, env), os.path.join(RUNS, label, "inbox")
            start("die", work, "--vendor", vendor, "--no-context").communicate(timeout=30)
            run = start("again")
            said = run.communicate(timeout=30)[0]
            expect(run.returncode == 0 and heard(folder) == ["die\n\nagain"], "first turn (%s): a label whose first turn "
                   "failed cannot go on, or lost its message" % vendor, heard(folder), said)
            run = start("wrong", "--vendor", other)
            said = run.communicate(timeout=30)[0]
            expect(run.returncode == 1 and "runs on " + vendor in said and not os.listdir(inbox),
                   "message (%s): one refused for its vendor is kept for the next turn" % vendor, said)
            if vendor == "claude":
                lock = os.path.join(RUNS, label, "lock")
                # What the session before left: a run it started, and a message for a run under rules.
                os.makedirs(os.path.join(RUNS, label, "sub", "x"))
                spawn.post(inbox, "ruled", ["", None])
                saved = os.path.join(RUNS, label, "label.json")
                old, run = open(saved).read(), start("new", work, "--vendor", vendor)
                while open(saved).read() == old and run.poll() is None:
                    pass
                spawn.post(inbox, "early")
                said = run.communicate(timeout=30)[0]
                expect(heard(folder)[-1] == "new\n\nearly", "message: one sent while a new run starts is dropped, or comes "
                       "before the task", heard(folder), said)
                expect(not os.path.exists(os.path.join(RUNS, label, "sub", "x")) and not os.listdir(inbox), "first turn: a new "
                       "run on a label keeps the runs or the messages of the session before", said)
                with open(os.path.join(RUNS, label, "label.json")) as f:
                    old = json.load(f)["earlier"][0]
                start("die").communicate(timeout=30)
                said = start("back", work, "--vendor", vendor, "--vendor-session", old).communicate(timeout=30)[0]
                expect(heard(folder)[-1] == "back", "message: one left for a session goes to an earlier one that is resumed",
                       heard(folder), said)
                with open(lock, "a") as held:
                    fcntl.flock(held, fcntl.LOCK_EX)
                    run = start("late")
                    until(lambda: os.listdir(inbox))
                    open(os.path.join(RUNS, label, "ended"), "w").write("1")
                said = run.communicate(timeout=30)[0]
                expect(run.returncode == 1 and heard(folder)[-1] == "back" and len(os.listdir(inbox)) == 1
                       and "its next message takes this one along" in said, "failure: a message "
                       "that waited for a run that failed starts it again", heard(folder), said)
                start("with it").communicate(timeout=30)
                with open(lock, "a") as held:
                    fcntl.flock(held, fcntl.LOCK_EX)
                    run = start("gone")
                    until(lambda: os.listdir(inbox))
                    os.remove(os.path.join(inbox, os.listdir(inbox)[0]))
                    said = run.communicate(timeout=30)[0]
                expect(run.returncode == 1 and "not delivered" in said, "message: one that was dropped counts as delivered",
                       said)
    with home(tmp, "claude", "moved") as (folder, work, label, env):
        start, other = starter(label, env), work + "-b"
        os.makedirs(other)
        start("x", work, "--vendor", "claude", "--no-context").communicate(timeout=30)
        start("die", other, "--vendor", "claude", "--no-context").communicate(timeout=30)
        said = start("on").communicate(timeout=30)[0]
        expect(open(os.path.join(folder, "cwd")).read() == other and heard(folder)[-1] == "die\n\non", "first turn: a "
               "message after a new run that failed at its start goes to the label's run before", heard(folder), said)
        kept = os.path.join(RUNS, label, "sub", "x")
        os.makedirs(kept)
        inbox, lost = os.path.join(RUNS, label, "inbox"), "11111111-2222-3333-4444-555555555555"
        said = [start("lost", *where, "--vendor-session", lost).communicate(timeout=30)[0] for where in ((other, "--vendor", "claude"), ())]
        expect("has no session" in said[0] and "go with run" in said[1] and os.path.isdir(kept)
               and not os.listdir(inbox), "resume: one of a session the vendor does not have takes the label's runs, or "
               "one without a folder leaves a message for the run at work", said)
        with open(os.path.join(RUNS, label, "lock"), "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            run, saved = start("waited"), os.path.join(RUNS, label, "label.json")
            until(lambda: os.listdir(inbox))
            with open(saved) as f:
                known = json.load(f)
            with open(saved, "w") as f:
                json.dump(dict(known, workdir=work), f)
        said = run.communicate(timeout=30)[0]
        expect(run.returncode == 1 and "not delivered" in said and not os.listdir(inbox) and "waited" not in
               "".join(heard(folder)), "message: one that waited goes to the run that took its label to another folder", said)
    with home(tmp, "codex", "unread") as (folder, work, label, env):
        start, inbox = starter(label, env), os.path.join(RUNS, label, "inbox")
        start("x", work, "--vendor", "codex", "--no-context").communicate(timeout=30)
        with open(os.path.join(RUNS, label, "label.json")) as f:
            same = json.load(f)["session"]
        os.makedirs(os.path.join(RUNS, label, "sub", "x"))
        os.makedirs(work + "-b")
        said = start("on", work + "-b", "--vendor", "codex", "--no-context", "--vendor-session", same).communicate(timeout=30)[0]
        expect(not os.path.exists(os.path.join(RUNS, label, "sub", "x")), "resume: a session taken to another folder keeps "
               "the runs it started in the first one", said)
        spawn.post(inbox, "old")
        said = start("new", work, "--vendor", "codex", "--no-context", "--model", "none").communicate(timeout=30)[0]
        left = [json.load(open(os.path.join(inbox, f)))["text"] for f in sorted(os.listdir(inbox))]
        expect(left == ["new"] and "Traceback" not in said, "first turn: a new run that ends at its start keeps a message "
               "of the session before for its next one, or ends with more than its reason", left, said)
    with home(tmp, "agy", "agy-early") as (folder, work, label, env):
        run = starter(label, env)("x", work, "--vendor", "agy", "--no-context", "--model", "m-low", "--effort", "high")
        log = os.path.join(RUNS, label, "log.txt")
        until(lambda: os.path.exists(log) and re.search("session [0-9a-f]{8}-", open(log).read()))
        spawn.post(os.path.join(RUNS, label, "inbox"), "early")
        said = run.communicate(timeout=30)[0]
        shown = open(os.path.join(RUNS, label, "events.jsonl")).read()
        expect(run.returncode == 0 and heard(folder) == ["x", "early"] and "interrupted" not in shown,
               "message (agy): one that comes before agy saved the first is lost, stops the run, or shows agy's own word "
               "for the stop", heard(folder), said, shown)
        with open(os.path.join(folder, "model-0")) as f:
            expect(f.read() == "m-low", "agy: a model that names its effort gets another one beside it")
    with home(tmp, "agy", "agy-wait") as (folder, work, label, env):
        open(os.path.join(folder, "limit"), "w").write("unsaved")
        run = starter(label, env)("x", work, "--vendor", "agy", "--no-context", "--max-limit-wait", "none")
        log = os.path.join(RUNS, label, "log.txt")
        until(lambda: os.path.exists(log) and "usage limit" in open(log).read())
        sender, c = starter(label, env)("later"), Client("agy", env)
        c.ask("session/resume", sessionId=label, cwd=work, mcpServers=[])
        asked = c.say(label, "latest")
        until(lambda: len(os.listdir(os.path.join(RUNS, label, "inbox"))) == 3)
        # Both wait for the label by now.
        time.sleep(1)
        run.send_signal(signal.SIGINT)
        said, told = (p.communicate(timeout=30)[0] for p in (run, sender))
        answer = c.wait(asked)
        expect(run.returncode == 130 and len(os.listdir(os.path.join(RUNS, label, "inbox"))) == 3, "stop: a run that waits "
               "for the usage limit's reset loses its message", said)
        expect(sender.returncode == 1 and "was stopped" in told and "was stopped" in answer.get("message", ""),
               "stop: a message that waited for the run starts it again", told, answer)
        c.end()
    with home(tmp, "agy", "agy-long") as (folder, work, label, env):
        start, inbox = starter(label, env), os.path.join(RUNS, label, "inbox")
        run = start("y" * (checks.agy.SEED_MAX + 1), work, "--vendor", "agy", "--no-context")
        said = run.communicate(timeout=30)[0]
        expect(run.returncode == 1 and "%d bytes" % (checks.agy.SEED_MAX + 1) in said and not os.listdir(inbox),
               "message (agy): one that is too long is not refused, or is kept for the next turn", said[-300:])
        for letter in "ab":
            spawn.post(inbox, letter * 100000)
        said = start("go").communicate(timeout=60)[0]
        expect(heard(folder) == ["a" * 100000, "b" * 100000 + "\n\ngo"], "message (agy): those that are too long together "
               "are not read one after another", [len(m) for m in heard(folder)], said[-300:])
        run, slow = start(SLOW), os.path.join(RUNS, label, "cmd", "1.out")
        until(lambda: os.path.exists(slow) and "begin" in open(slow).read())
        told, said = (p.communicate(timeout=30)[0] for p in (start("z" * (checks.agy.SEED_MAX + 1)), run))
        expect("not delivered" in told and run.returncode == 0 and heard(folder)[2:] == [SLOW], "message (agy): one that is "
               "too long stops the work it comes to", told, heard(folder)[2:], said[-300:])
        spawn.post(inbox, "short")
        run = start("w" * (checks.agy.SEED_MAX + 1))
        said = run.communicate(timeout=30)[0]
        expect(run.returncode == 1 and heard(folder)[3:] == ["short"], "message (agy): one that is too long counts as "
               "delivered when another one was", run.returncode, said[-300:])
        spawn.post(inbox, "nu\0l\udc80l")
        said = start("go").communicate(timeout=30)[0]
        expect(heard(folder)[4:] == ["nul?l\n\ngo"], "message (agy): one with a null, or text that is no UTF-8, blocks "
               "the label", heard(folder)[4:], said)
    # Default fail-fast on usage limit (exit 3), limit.json, CLI no-message recovery, legacy label.json, and ACP exit 3.
    with home(tmp, "agy", "agy-limit-recover") as (folder, work, label, env):
        run_dir = os.path.join(RUNS, label)
        open(os.path.join(folder, "limit"), "w").write("unsaved")
        run = starter(label, env)("first task", work, "--vendor", "agy", "--no-context")
        said = run.communicate(timeout=30)[0]
        rec = json.load(open(os.path.join(run_dir, "limit.json")))
        expect(run.returncode == 3 and open(os.path.join(run_dir, "ended")).read() == "3"
               and rec["vendor"] == "agy" and "Antigravity usage limit reached" in rec["message"]
               and rec["message"] in said and "after the reset: bitless resume --session " in said
               and len(os.listdir(os.path.join(run_dir, "inbox"))) == 1,
               "limit exit 3: missing limit.json, wrong ended code, no recovery hint, or unread inbox lost", run.returncode, rec, said)
        # Inject legacy no_limit_wait key in label.json to verify older labels resume without AttributeError.
        lbl_path = os.path.join(run_dir, "label.json")
        lbl = json.load(open(lbl_path))
        expect("max_limit_wait" not in (lbl.get("settings") or {}),
               "max_limit_wait must not be persisted in label.json", lbl)
        lbl.setdefault("settings", {})["no_limit_wait"] = False
        json.dump(lbl, open(lbl_path, "w"))
        # Clear limit and recover via `wrapper.py resume`.
        open(os.path.join(folder, "limit"), "w").write("")
        rec_p = subprocess.run(PY + [os.path.join(SRC, "wrapper.py"), "resume", "--skip-version-check", "--session", label],
                               env=env, capture_output=True, text=True, timeout=30)
        expect(rec_p.returncode == 0 and heard(folder) == ["first task", "first task"]
               and not os.path.exists(os.path.join(run_dir, "limit.json")),
               "limit CLI recovery: did not resume unread task or failed on legacy label.json",
               rec_p.returncode, rec_p.stdout + rec_p.stderr, heard(folder))
        # No-message recovery on a non-limit-stopped label must be refused.
        refused = subprocess.run(PY + [os.path.join(SRC, "wrapper.py"), "resume", "--skip-version-check", "--session", label],
                                 env=env, capture_output=True, text=True, timeout=30)
        expect(refused.returncode != 0 and "did not stop on a usage limit" in (refused.stdout + refused.stderr),
               "limit CLI recovery: non-limit label was not refused", refused.returncode, refused.stdout + refused.stderr)
    # A limit that agy met after it had saved the message: the conversation goes on from there.
    with home(tmp, "agy", "agy-limit-saved") as (folder, work, label, env):
        open(os.path.join(folder, "limit"), "w").write("saved")
        run = starter(label, env)("first task", work, "--vendor", "agy", "--no-context")
        said = run.communicate(timeout=30)[0]
        expect(run.returncode == 3 and "Antigravity usage limit reached: You have exhausted your quota" in said
               and not os.listdir(os.path.join(RUNS, label, "inbox")), "limit (agy): one after the message was saved ends the run with",
               run.returncode, said)
        again = subprocess.run(PY + [os.path.join(SRC, "wrapper.py"), "resume", "--skip-version-check", "--session", label],
                               env=env, capture_output=True, text=True, timeout=30)
        expect(again.returncode == 0 and heard(folder) == ["first task", "continue"], "limit (agy): the saved message is given "
               "again, or the conversation does not go on", heard(folder), again.stdout + again.stderr)
    # ACP exit 3 returns clean structured message (not acp.txt dump), does not duplicate as assistant text, preserves
    # unread inbox messages without restarting in a loop, and recovers cleanly on the next prompt.
    with home(tmp, "agy", "agy-acp-limit") as (folder, work, label, env):
        open(os.path.join(folder, "limit"), "w").write("unsaved")
        c = Client("agy", env)
        sid = c.ask("session/new", cwd=work, mcpServers=[])["sessionId"]
        err = c.wait(c.say(sid, "do thing"))
        expect(isinstance(err, dict) and err.get("code") == acp.FAILED
               and err.get("message", "").startswith("Antigravity usage limit reached")
               and "bitless ended:" not in err.get("message", "")
               and not c.shown("agent_message_chunk"),
               "acp limit exit 3: raw log dump or duplicate assistant message", err, c.shown("agent_message_chunk"))
        # Next prompt after limit clears recovers original unread message plus continuation.
        open(os.path.join(folder, "limit"), "w").write("")
        ok = c.wait(c.say(sid, "Please continue."))
        expect(ok == {"stopReason": "end_turn"}
               and heard(folder)[-1] == "do thing\n\nPlease continue.",
               "acp limit recovery: failed to recover original unread prompt", ok, heard(folder))
        c.end()
    # Explicit wait under ACP emits trailing newline on [bitless] notice so bb renders it while waiting.
    with home(tmp, "agy", "agy-acp-wait-nl") as (folder, work, label, env):
        open(os.path.join(folder, "limit"), "w").write("unsaved")
        c = Client("agy", env, "--max-limit-wait", "none")
        sid = c.ask("session/new", cwd=work, mcpServers=[])["sessionId"]
        asked = c.say(sid, "wait test")
        until(lambda: any("[bitless] usage limit" in t for t in c.shown("agent_message_chunk")))
        notices = [t for t in c.shown("agent_message_chunk") if "[bitless] usage limit" in t]
        expect(notices and notices[0].endswith("\n"),
               "tell(): limit wait notice lacked trailing newline", notices)
        c.ask("session/cancel", sessionId=sid)
        c.wait(asked)
        c.end()
    # Persisted prompt + exit 3 (like a mid-turn Claude limit): `bitless resume` sends "continue" on the saved session,
    # and if an unread steer sits in inbox/ it resumes with that steer without replaying the earlier task.
    with home(tmp, "claude", "claude-persisted-recover") as (folder, work, label, env):
        run_dir = os.path.join(RUNS, label)
        p0 = starter(label, env)("seed conv", work, "--vendor", "claude", "--no-context")
        p0.communicate(timeout=30)
        expect(p0.returncode == 0, "persisted setup failed")
        # Simulate a persisted prompt that ended with exit 3 and limit.json (pending=None).
        open(os.path.join(run_dir, "ended"), "w").write("3")
        json.dump({"pid": 1, "vendor": "claude", "message": "Claude usage limit reached", "reply": "hit",
                   "reset_at": None, "pending": None}, open(os.path.join(run_dir, "limit.json"), "w"))
        rec1 = subprocess.run(PY + [os.path.join(SRC, "wrapper.py"), "resume", "--skip-version-check", "--session", label],
                              env=env, capture_output=True, text=True, timeout=30)
        expect(rec1.returncode == 0 and heard(folder) == ["seed conv", "continue"],
               "persisted CLI recovery: expected continue without replaying earlier prompt",
               rec1.returncode, heard(folder), rec1.stdout + rec1.stderr)
        # Simulate exit 3 with a pending ctx-restart seed: recovery must start a new session with the seed text.
        old_sid = json.load(open(os.path.join(run_dir, "label.json")))["session"]
        open(os.path.join(run_dir, "ended"), "w").write("3")
        json.dump({"pid": 1, "vendor": "claude", "message": "Claude usage limit reached", "reply": "hit",
                   "reset_at": None, "pending": {"kind": "seed", "text": "EDITED SEED 9f2a", "resume": False}},
                  open(os.path.join(run_dir, "limit.json"), "w"))
        # A resume that ends before its work starts, here at the sign-in, keeps the seed for the next one.
        os.makedirs(os.path.join(folder, "out"))
        open(os.path.join(folder, "out", "claude"), "w").write("#!/bin/sh\necho '8.8.8 \"loggedIn\": false'\n")
        os.chmod(os.path.join(folder, "out", "claude"), 0o755)
        early = subprocess.run(PY + [os.path.join(SRC, "wrapper.py"), "resume", "--session", label],
                               env=dict(env, PATH=folder + "/out:" + env["PATH"]), capture_output=True, text=True, timeout=30)
        expect(early.returncode == 1 and "is not signed in" in early.stderr, "seed recovery: a CLI nobody is signed in to "
               "was not refused", early.returncode, early.stdout + early.stderr)
        rec2 = subprocess.run(PY + [os.path.join(SRC, "wrapper.py"), "resume", "--skip-version-check", "--session", label],
                              env=env, capture_output=True, text=True, timeout=30)
        lbl2 = json.load(open(os.path.join(run_dir, "label.json")))
        expect(rec2.returncode == 0 and heard(folder)[-1] == "EDITED SEED 9f2a"
               and lbl2["session"] != old_sid and old_sid in (lbl2.get("earlier") or []),
               "seed recovery: did not start a fresh session with the pending restart seed",
               rec2.returncode, heard(folder), lbl2, rec2.stdout + rec2.stderr)
        # Simulate exit 3 with an unread steer in inbox/: ACP recovers with steer + continuation, no loop.
        open(os.path.join(run_dir, "ended"), "w").write("3")
        json.dump({"pid": 1, "vendor": "claude", "message": "Claude usage limit reached", "reply": "hit",
                   "reset_at": None, "pending": None}, open(os.path.join(run_dir, "limit.json"), "w"))
        spawn.post(os.path.join(run_dir, "inbox"), "unread steer")
        rec3 = subprocess.run(PY + [os.path.join(SRC, "wrapper.py"), "resume", "--skip-version-check", "--session", label],
                              env=env, capture_output=True, text=True, timeout=30)
        expect(rec3.returncode == 0 and heard(folder)[-1] == "unread steer",
               "steer recovery: did not resume with unread steer", rec3.returncode, heard(folder), rec3.stdout + rec3.stderr)
        # What bitless itself had to say when the limit came is said now; a new run under the name leaves it.
        spent = {"pid": 1, "vendor": "claude", "message": "Claude usage limit reached", "reply": "hit", "reset_at": None,
                 "pending": {"kind": "message", "text": "[bitless] Command 1 ended", "resume": True}}
        for args, last in ((["resume"], "[bitless] Command 1 ended"), (["run", "--dir", work, "--vendor", "claude", "anew"], "anew")):
            open(os.path.join(run_dir, "ended"), "w").write("3")
            json.dump(spent, open(os.path.join(run_dir, "limit.json"), "w"))
            sid = json.load(open(os.path.join(run_dir, "label.json")))["session"]
            n = len(heard(folder))
            run = subprocess.run(PY + [os.path.join(SRC, "wrapper.py")] + args[:1] + ["--skip-version-check", "--session", label]
                                 + args[1:], env=env, capture_output=True, text=True, timeout=30)
            now = json.load(open(os.path.join(run_dir, "label.json")))["session"]
            expect(run.returncode == 0 and heard(folder)[n:] == [last] and (now == sid) == (args[0] == "resume")
                   and not os.path.exists(os.path.join(run_dir, "limit.json")), "after a limit, `bitless %s` goes on with" % args[0],
                   run.returncode, heard(folder)[n:], run.stdout + run.stderr)
        # The same session by its vendor's name for it is no new run.
        json.dump(spent, open(os.path.join(run_dir, "limit.json"), "w"))
        n = len(heard(folder))
        said = starter(label, env)("on", work, "--vendor", "claude", "--vendor-session", now).communicate(timeout=30)[0]
        expect(heard(folder)[n:] == ["[bitless] Command 1 ended", "on"], "after a limit, `run --vendor-session` goes on with",
               heard(folder)[n:], said)
        busy = starter(label, env)("think")
        until(lambda: heard(folder)[-1] == "think")
        for args in (["resume"], ["run", "--dir", work, "--vendor", "claude", "x"]):
            run = subprocess.run(PY + [os.path.join(SRC, "wrapper.py")] + args[:1] + ["--skip-version-check", "--session", label]
                                 + args[1:], env=env, capture_output=True, text=True, timeout=30)
            expect(run.returncode == 1 and "is already running" in run.stderr, "`bitless %s` on a run that works" % args[0],
                   run.returncode, run.stdout + run.stderr)
        busy.send_signal(signal.SIGTERM)
        busy.communicate(timeout=30)


def overload(tmp):
    """The machine's state in the status line, and the message to a model whose own processes overload the machine."""
    burn = "sh -c 'while :; do :; done; : %s'" % NAP
    for vendor in ("claude", "codex", "agy"):
        with home(tmp, vendor, vendor + "-load") as (folder, work, label, env):
            t0 = time.time()
            # The jobs lose the shell that started them, as a script's do. On a busy machine all six together can get less
            # than the quarter of all cores that the alarm needs, so the check lowers that part.
            start = "run (for i in 1 2 3 4 5 6; do nohup %s > /dev/null 2>&1 & done); sleep 40; echo late" % burn
            run = starter(label, dict(env, FH_OVERLOAD="0.001", FH_CPU_PART="0.01"))(start, work, "--vendor", vendor, "--no-context")
            try:
                told = until(lambda: len(heard(folder)) > 1, 35)
                took, texts = time.time() - t0, heard(folder)
            finally:
                end_all("done; : " + NAP)
            os.kill(int(open(os.path.join(RUNS, label, "lock")).read()), signal.SIGTERM)
            said = run.communicate(timeout=30)[0]
            shown = open(os.path.join(RUNS, label, "events.jsonl")).read()
            expect(told and took < 35 and texts[1].startswith("[bitless] Your processes are overloading this ")
                   and "6 x " in texts[1] and "The machine is overloaded" in shown and len(texts) == 2,
                   "overload (%s): the model is not told, or not once, of the detached processes it started" % vendor, took,
                   texts, said)
    t0 = time.time()
    jobs = subprocess.Popen(["/bin/sh", "-c", "while :; do /bin/date > /dev/null; done"], start_new_session=True)
    try:
        watch = machine.Watch()
        watch.others = (jobs.pid,)
        watch.look()
        time.sleep(3)
        cores = machine.total(watch.look())[2]
    finally:
        os.killpg(jobs.pid, signal.SIGKILL)
        # What the system counted for it and its children; how much that is depends on how busy the machine is.
        _, jobs.returncode, used = os.wait4(jobs.pid, 0)
    real = (used.ru_utime + used.ru_stime) / (time.time() - t0)
    expect(real * 0.7 < cores < real * 1.4, "overload: what children that ended between two looks spent is not counted, or "
           "twice", cores, real)
    own = [{"pid": n, "name": "x", "memory": 3 << 30, "cpu": 0.5} for n in range(14)]
    fine = {"load": 5, "cores": 10, "pressure": 1, "memory": 32 << 30, "swap": 21 << 30, "own": own}
    others = dict(fine, load=45, pressure=2, own=own[:1])
    expect(machine.line(fine) is None and machine.causes(fine) == set() and "45 on 10 cores, memory low" in machine.line(others)
           and "1 process, 3.0 GB" in machine.line(others) and machine.causes(others) == set()
           and machine.causes(dict(others, own=own)) == {"load", "memory"} and machine.eased(dict(fine, load=18)) == {"memory"},
           "overload: a machine that is fine is in the status line, or one that others overload interrupts the model",
           machine.line(fine), machine.line(others))


def memory(tmp):
    """What a process of the run holds, and how short the memory is by what Linux says of it."""
    # Written to: memory that a process only asked for is not in use.
    holds = "import sys; x = b'x' * (300 << 20); print(len(x), flush=True); sys.stdin.read()"
    job = subprocess.Popen(PY + ["-c", holds], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        job.stdout.readline()
        watch = machine.Watch()
        watch.others = (job.pid,)
        state = watch.look()
    finally:
        job.communicate()
    held = machine.total(state)[1]
    size = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    expect(300 << 20 <= held < 400 << 20 and state["memory"] == size,
           "overload: the memory of a process, or of the machine, is not what it is", state)
    for left, some, full, level in ((50, 0, 0, 1), (50, 12, 3, 2), (50, 40, 12, 4), (8, 0, 0, 2), (3, 0, 0, 4),
                                    (50, None, None, 1)):
        def opened(path):
            if "pressure" not in path:
                return io.StringIO("MemTotal: 100 kB\nMemAvailable: %d kB\nSwapTotal: 9 kB\nSwapFree: 2 kB\n" % left)
            if some is None:
                raise FileNotFoundError
            return io.StringIO("some avg10=%.2f avg60=99.00 total=1\nfull avg10=%.2f avg60=99.00 total=1\n" % (
                some, full))
        with unittest.mock.patch.object(machine, "LINUX", True), \
                unittest.mock.patch.object(machine, "open", opened, create=True):
            got = machine.memory()
        expect(got == (level, 102400, 7168), "overload: Linux's word for short memory is misread", left, some, full, got)


def shell(tmp):
    """The shell that a detached command leaves: what it keeps of the earlier one, and when that one goes."""
    folder = os.path.join(os.path.realpath(tmp), "sh")
    os.makedirs(folder)
    daemon = subprocess.Popen(PY + [os.path.join(SRC, "shelld.py"), "serve", folder, folder], start_new_session=True,
                              # As under nohup, and in the background of a script.
                              preexec_fn=lambda: [signal.signal(x, signal.SIG_IGN) for x in (signal.SIGHUP, signal.SIGINT)],
                              stderr=subprocess.DEVNULL, env=dict(os.environ, FH_MAX_OUT="9000000"))

    def ask(**request):
        return shelld.request(folder, request, 30)

    def detach(command):
        asked = threading.Thread(target=ask, kwargs={"command": command, "timeout": 30})
        asked.start()
        time.sleep(0.5)
        seen = ask(peek=True)["output"]
        ask(detach=True)
        asked.join()
        return seen

    def bashes():
        return sum(parent == daemon.pid for parent, _, _ in machine.table().values())
    try:
        until(lambda: shelld.is_up(folder))
        stands = os.readlink("/proc/%d/cwd" % daemon.pid) if machine.LINUX else subprocess.run(
            ["lsof", "-a", "-p", str(daemon.pid), "-d", "cwd", "-Fn"], capture_output=True,
            text=True).stdout.partition("\nn")[2].strip()
        expect(stands == "/", "shell: its daemon stands in a folder that can be removed", stands)
        ask(command="export DEMO=ok; declare -i COUNT=1; A=(x 'y z'); f() { echo fn; }; cd /usr; IFS=,", timeout=30)
        seen = detach("echo hi; sleep 1")
        kept = ask(command='COUNT=COUNT+1; echo $(printenv DEMO) $COUNT "${A[1]}" $(f) $PWD "$IFS"', timeout=30)["output"]
        expect(seen == "hi\n" and kept.startswith("ok 2 y z fn /usr ,"), "shell: the output of a running command, or the "
               "variables, exports and functions of a shell that a command was left in", seen, kept)
        expect(until(lambda: bashes() == 1, 5), "shell: it stays after the command it was left to has ended", bashes())
        told = [ask(command="true", timeout=30)["output"] for _ in range(2)]
        expect(told[0].startswith("[command 2, which was still running, ended: exit code 0; its output is in %s/" % folder)
               and told[1] == "", "shell: the end of a command that was left is not told once, with the next one", told)
        spin = threading.Thread(target=lambda: told.append(ask(command="while :; do :; done", timeout=30)["status"]))
        spin.start()
        time.sleep(0.5)
        t0, one = time.time(), [p for p, row in machine.table().items() if row[0] == daemon.pid]
        ask(interrupt=True)
        spin.join()
        ask(begin=True)
        expect(told[-1] == "interrupted by the user" and time.time() - t0 < 2.5
               and one == [p for p, row in machine.table().items() if row[0] == daemon.pid],
               "shell: a loop of its own is not interrupted, or costs the shell", told[-1], time.time() - t0)
        detach("sleep %s & sleep 1" % NAP)
        time.sleep(2)
        expect(bashes() == 2, "shell: one with a background job does not stay", bashes())
        detach("trap '' INT; sleep 20; sleep 20")
        ask(interrupt=True)
        expect(until(lambda: not ask(jobs=True).get("running"), 12) and until(lambda: bashes() == 2, 5),
               "shell: a command that ignores the interrupt goes on", bashes())
        ask(begin=True)
        beside, ends = os.path.join(folder, "beside"), {}
        both = [threading.Thread(target=lambda c=c: ends.update({c[:5]: ask(command=c, timeout=30)["status"]}))
                for c in ("sleep 20", "touch " + beside)]
        for each in both:
            each.start()
            time.sleep(0.5)
        ask(interrupt=True)
        for each in both:
            each.join()
        expect(ends == {"sleep": "interrupted by the user", "touch": "not run: the run was stopped"}
               and not os.path.exists(beside), "shell: a command that waited behind the one that was stopped is run", ends)
        ask(begin=True)
        own = ask(command="echo first; while cat %s/cmd/*.out | cat; do :; done; echo after" % folder, timeout=30)
        cut = re.search(r"\[(\d+) bytes truncated", own["output"])
        expect(own["status"] == "interrupted because its output passed 8 MB" and own["output"].startswith("first\n")
               and cut and int(cut[1]) > 8000000, "shell: a command that reads its own output is not stopped, or its "
               "output is not cut", own["status"], own["output"][:200])
        wide = ask(command="python3 -c 'print(chr(233) * 100000)'", timeout=30)["output"]
        cut = re.search(r"\n…\[(\d+) bytes truncated[^\n]*\n", wide)
        expect(cut and int(cut[1]) + len(wide.replace(cut[0], "").encode()) == 200001, "shell: the count of what is left out "
               "of an output is wrong", cut)
        binary = ask(command="python3 -c 'import os; os.write(1, bytes([255]) * 100001)'", timeout=30)["output"]
        cut = re.search(r"\n…\[(-?\d+) bytes truncated[^\n]*\n", binary)
        expect(cut and int(cut[1]) + len(binary.replace(cut[0], "")) == 100001, "shell: the count of what is left out of an "
               "output that is no text is wrong", cut)
        half = ask(command="echo 'cut \ud83d'", timeout=30).get("output")
        expect(half == "cut ?\n", "shell: a command with half an emoji gives", half)
        detach("sleep 1; yes")
        expect(until(lambda: [j["status"] for j in ask(jobs=True)["ended"]] == [own["status"]], 10),
               "shell: a command left running is not stopped when its output is too big")
        ask(command="cd /bin; cd /usr; export HELD=yes; sleep 3%s &" % NAP, timeout=5)
        late = os.path.join(folder, "late")
        cut_off = ask(command="trap '' INT; sleep 2%s; touch %s" % (NAP, late), timeout=1)["status"]
        time.sleep(1)
        state = ask(command="echo $HELD $PWD $OLDPWD; cd %s" % folder, timeout=5)["output"]
        expect(cut_off.startswith("killed after") and not os.path.exists(late) and state == "yes /usr /bin\n"
               and not running("^sleep [23]" + NAP), "shell: a command that was killed goes on with its next step or "
               "leaves a job of its shell, or the shell after it lost its state", cut_off, state)
        stubborn = ask(command="exec sh -c \"trap '' INT HUP; sleep 4%s; true\"" % NAP, timeout=1)["status"]
        expect(stubborn.startswith("killed after") and not running("^sleep 4" + NAP), "shell: a program that took the "
               "shell's place and ignores the stop goes on", stubborn)
        gone = ask(command="rm -rf %s/cmd; yes" % folder, timeout=30)["status"]
        expect(gone == own["status"], "shell: a command whose output file is gone is not stopped when it is too big", gone)
        cleaned = [ask(command=x, timeout=5) for x in ("echo one; rm -rf %s/cmd" % folder, "echo two")]
        expect([x["status"] for x in cleaned] == ["exit code 0"] * 2 and cleaned[1]["output"] == "two\n", "shell: a command "
               "that deletes the folder of the outputs hangs, or the next one does", cleaned)
        ask(command="set -C", timeout=5)
        guarded = ask(command="echo kept", timeout=5)
        expect(guarded["output"] == "kept\n" and guarded["status"] == "exit code 0", "shell: after set -C no command runs",
               guarded)
        os.mkfifo(os.path.join(folder, "fifo"))
        expect(shelld.written(folder) == shelld.written(os.path.join(folder, "fifo")) == "", "shell: a status file that is "
               "none is read")
        ask(command="sleep 5%s &" % NAP, timeout=5)
    finally:
        ask(stop=True)
        daemon.wait(20)
    expect(not running("^sleep 5" + NAP), "shell: a background job outlives a shell that was started under nohup")


def typed(tmp):
    """What is sent to a new shell while it starts arrives whole: a terminal holds only 1024 bytes that nobody has read."""
    folder = os.path.join(os.path.realpath(tmp), "d" * 100, "e" * 100)
    os.makedirs(folder)
    names = ("CTX_DIR", "FH_VIEW_QUEUE", "FH_WORKDIR", "FH_MCP_SAVE", "FH_SPAWN_QUEUE", "FH_PATH_PREPEND")
    daemon = subprocess.Popen(PY + [os.path.join(SRC, "shelld.py"), "serve", folder, folder], stderr=subprocess.DEVNULL,
                              env=dict(os.environ, **{k: os.path.join(folder, k) for k in names}))

    def ask(command, timeout=5):
        return shelld.request(folder, {"command": command, "timeout": timeout}, 30)
    try:
        until(lambda: shelld.is_up(folder))
        lost = []
        for _ in range(8):
            ask("kill -9 $$")
            said = ask("echo $FH_SPAWN_QUEUE")
            if not said["output"].endswith("]\n%s/FH_SPAWN_QUEUE\n" % folder):
                lost.append(said["status"])
        expect(not lost, "shell: the command after one that ended the shell does not run, in %d of 8" % len(lost), lost)
        for n in range(3):
            ask("KEPT=v%d; cd /usr/lib" % n)
            ask("trap '' INT; while :; do sleep 0.2; done", 1)
            time.sleep(0.5)
            said = ask("echo $KEPT $PWD")["output"]
            expect(said == "v%d /usr/lib\n" % n, "shell: the one after a killed command lost its variables or folder", said)
        # What the shell is made to be does not change how a command's exit code is told.
        for command in ("alias echo='printf alias'; echo() { :; }", "true", "unset -f echo; unalias echo; enable -n echo", "true",
                        "enable echo; IFS=3", "true", "command() { return 1; }", "unset -f command; trap 'echo 7 dbg' DEBUG",
                        "trap - DEBUG; umask 777"):
            ends = [ask(c)["status"] for c in (command, "(exit 3)")]
            expect(ends == ["exit code 0", "exit code 3"], "shell: after %r a command ends with" % command, ends)
    finally:
        shelld.stop(folder)
        daemon.wait(20)


class Client:
    """An ACP client: requests, and the updates that came."""

    def __init__(self, vendor, env, *flags):
        self.p = subprocess.Popen(PY + [os.path.join(SRC, "acp.py"), "--vendor", vendor, "--skip-version-check",
                                        "--no-context"] + list(flags), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True, env=env)
        self.n, self.answers, self.updates, self.refused = 0, {}, [], []
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for m in map(json.loads, self.p.stdout):
            if "method" in m:
                self.updates.append(m["params"]["update"])
            elif m["id"] is None:
                self.refused.append(m["error"]["code"])
            else:
                expect(m["id"] not in self.answers, "acp: a request got two answers", m)
                self.answers[m["id"]] = m

    def send(self, method, **params):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        return self.n

    def wait(self, n):
        until(lambda: n in self.answers, 30)
        m = self.answers.get(n) or {}
        return m.get("result", m.get("error"))

    def ask(self, method, **params):
        return self.wait(self.send(method, **params))

    def say(self, sid, *parts, method="session/prompt"):
        return self.send(method, sessionId=sid, prompt=[{"type": "text", "text": t} for t in parts])

    def shown(self, kind):
        return [u["content"]["text"] for u in self.updates if u["sessionUpdate"] == kind]

    def output(self):
        return "".join(json.dumps(u.get("content")) for u in self.updates if u["sessionUpdate"] == "tool_call_update")

    def end(self):
        self.p.stdin.close()
        return self.p.wait(30)


def stalled(tmp):
    """A shell that takes seconds to answer: its login profile loads, or the machine is short of memory and nothing moves."""
    folder = os.path.join(os.path.realpath(tmp), "slow")
    os.makedirs(folder)
    open(os.path.join(folder, ".bash_profile"), "w").write("sleep 2.5\n")
    daemon = subprocess.Popen(PY + [os.path.join(SRC, "shelld.py"), "serve", folder, folder], stderr=subprocess.DEVNULL,
                              env=dict(os.environ, HOME=folder))
    try:
        until(lambda: shelld.is_up(folder))
        said = shelld.request(folder, {"command": "touch ran", "timeout": 1}, 30)["status"]
        after = shelld.request(folder, {"command": "ls ran; echo on", "timeout": 20}, 30)["output"]
        expect("after 1s timeout" in said and after.endswith("\non\n") and not os.path.exists(os.path.join(folder, "ran")),
               "shell: a command whose time was up before the shell had started is run after all", said, after)
    finally:
        shelld.stop(folder)
        daemon.wait(20)

    def go_on(pids):
        for pid in pids:
            # One may have been a `ps` of the daemon's.
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGCONT)

    def stall(shell_dir, seconds):
        pids = matching("shelld.py serve " + shell_dir)
        for pid in pids:
            os.kill(pid, signal.SIGSTOP)
        threading.Timer(seconds, go_on, (pids,)).start()
        return pids

    with home(tmp, "claude", "stalled") as (folder, work, label, env):
        start, shell_dir = starter(label, env), os.path.join(RUNS, label, "shell")
        run = start("run echo begin; sleep 9; echo late", work, "--vendor", "claude", "--no-context")
        slow = os.path.join(RUNS, label, "cmd", "1.out")
        until(lambda: os.path.exists(slow) and "begin" in open(slow).read())
        start("hello").communicate(timeout=30)
        time.sleep(1)
        stall(shell_dir, 7)
        said = run.communicate(timeout=60)[0]
        expect(run.returncode == 0 and heard(folder)[2:] == ["[bitless] Command 1 ended: exit code 0\nbegin\nlate\n"],
               "stalled shell: the run ends without the command it left running", heard(folder), said)
        c = Client("claude", env)
        sid = c.ask("session/new", cwd=work, mcpServers=[])["sessionId"]
        c.wait(c.say(sid, "run KEPT=kept"))
        before = stall(os.path.join(RUNS, sid, "shell"), 7)
        c.wait(c.say(sid, "run echo \"is $KEPT\""))
        after = matching("shelld.py serve " + os.path.join(RUNS, sid, "shell"))
        expect("is kept" in c.output() and before == after, "stalled shell: another is started beside it, without its variables",
               before, after, c.output()[-300:])
        c.end()

    with home(tmp, "claude", "stalled-start") as (folder, work, label, env):
        # What a run that was killed left behind, and then the run's own while it starts.
        shell_dir = os.path.join(RUNS, label, "shell")
        subprocess.Popen(PY + [os.path.join(SRC, "shelld.py"), "serve", shell_dir, work], stderr=subprocess.DEVNULL)
        until(lambda: shelld.is_up(shell_dir))
        old, pids = stall(shell_dir, 7), set()
        run = starter(label, env)("run sleep 3; echo hi", work, "--vendor", "claude", "--no-context")
        until(lambda: pids.update(set(matching("shelld.py serve " + shell_dir)) - set(old)) or pids or run.poll() is not None, 30)
        stall(shell_dir, 8)
        while run.poll() is None:
            pids.update(matching("shelld.py serve " + shell_dir))
            time.sleep(0.2)
        said = run.communicate()[0]
        expect(run.returncode == 0 and open(os.path.join(RUNS, label, "cmd", "1.out")).read() == "hi\n",
               "stalled shell: a run that finds one, left by another, does not start", said)
        expect(len(pids - set(old)) == 1, "stalled shell: one that is slow to start gets a second beside it", pids, said)


def client(tmp):
    """A session from its first prompt to its return in another server process."""
    for vendor in ("claude", "codex", "agy"):
        with home(tmp, vendor, vendor + "-acp") as (folder, work, _, env):
            c = Client(vendor, env)
            hello = c.ask("initialize", protocolVersion=1)
            made = c.ask("session/new", cwd=work, mcpServers=[{"name": "s", "command": "true", "args": [], "env": []}])
            sid = made["sessionId"]
            run_dir = os.path.join(RUNS, sid)
            expect(hello["protocolVersion"] == 1 and hello["_meta"]["steering"]["supported"]
                   and made["configOptions"][0]["category"] == "model" and not os.path.exists(run_dir),
                   "acp (%s): the handshake, or a new session that already made a run" % vendor, hello, made)
            expect(vendor != "claude" or made["configOptions"][0]["options"] == [{"value": "opus", "name": "Opus 9"}],
                   "acp (claude): the models are not the first page of Claude Code's own list", made)
            own = made["configOptions"][0]["currentValue"]
            c.ask("session/set_config_option", sessionId=sid, configId="model", value=own)
            asked = c.say(sid, "<system_instructions>\nCLIENT-RULE\n</system_instructions>", SLOW)
            live = until(lambda: "begin" in c.output())
            steered = c.wait(c.say(sid, "hello", method="_session/steering"))
            until(lambda: "hello" in c.shown("user_message_chunk"))
            early = asked in c.answers
            done = c.wait(asked)
            saved = json.load(open(os.path.join(run_dir, "label.json")))
            expect(live and steered == {"outcome": "injected"} and not early and done == {"stopReason": "end_turn"}
                   and c.shown("user_message_chunk") == [SLOW, "hello"]
                   and "Command 1 ended: exit code 0" in [u.get("title") for u in c.updates]
                   and "".join(c.shown("agent_message_chunk")).count("got [bitless] Command 1") == 1,
                   "acp (%s): live output, a message to a working session, a reply, or the prompt that waits for the command"
                   % vendor, live, steered, early, done, c.updates)
            step = [u for u in c.updates if u["sessionUpdate"] == "tool_call"][0]
            expect(step["title"] == "Did a step" and step["rawInput"] == {
                "command": SLOW[len("run "):], "description": "Did a step", "cwd": work},
                   "acp (%s): a command is not named by what the model says it does" % vendor, step)
            with open(os.path.join(folder, "argv-0")) as f:
                expect(own and "--model" not in (json.load(f) if vendor == "agy" else ()) and not os.path.exists(os.path.join(folder, "model-0")),
                       "acp (%s): its own pick of model has no value a client can store, or is passed on as a name" % vendor)
            expect("CLIENT-RULE" in saved["settings"]["instructions"] and "system_instructions" not in str(heard(folder))
                   and '"s"' in open(os.path.join(run_dir, "mcp.json")).read(),
                   "acp (%s): the client's instructions are not the prompt's, or its MCP servers are lost" % vendor)
            for line in ("null", "{bad", "[" * 5000, '{"id": "odd"}', "", json.dumps({"method": "session/prompt", "params": {
                    "sessionId": sid, "prompt": [{"type": "text", "text": "no id"}]}})):
                c.p.stdin.write(line + "\n")
            idle = c.wait(c.say(sid, "late", method="_session/steering"))
            expect(c.refused == [-32600, -32700, -32700] and c.answers["odd"]["error"]["code"] == -32600
                   and "no id" not in str(heard(folder)), "acp (%s): input that is no request ends the server or gets no "
                   "answer, or a prompt without an id is run" % vendor, c.refused)
            empty = c.wait(c.say(sid, " "))
            expect(empty.get("code") == -32602, "acp (%s): a prompt without text goes to the model" % vendor, empty)
            asked = c.say(sid, SLOW.replace("3", NAP))
            until(lambda: running("^sleep " + NAP))
            # The command goes on behind a reply.
            c.say(sid, "aside", method="_session/steering")
            until(lambda: "aside" in "".join(c.shown("agent_message_chunk")))
            if vendor == "claude":
                c.say(sid, "more", method="_session/steering")
                until(lambda: "more" in "".join(c.shown("agent_message_chunk")))
                expect(c.shown("agent_message_chunk")[-1].startswith("\n\n"),
                       "acp: a reply that follows another with no command between runs into it", c.updates[-3:])
            t0 = time.time()
            c.send("session/cancel", sessionId=sid)
            stopped = c.wait(asked)
            expect(idle["outcome"] == "promptRequired" and stopped == {"stopReason": "cancelled"} and time.time() - t0 < 3.5
                   and not running("^sleep " + NAP), "acp (%s): a message to an idle session, or a stop" % vendor, idle,
                   stopped, time.time() - t0)
            c.end()
            # What a wrapper that was killed can leave.
            open(os.path.join(run_dir, "events.jsonl"), "a").write('{"half')
            again = Client(vendor, env)
            listed = again.ask("session/list", cwd=work)["sessions"]
            lost = again.ask("session/load", sessionId="nosuch", cwd=work, mcpServers=[])
            again.ask("session/load", sessionId=sid, cwd=work, mcpServers=[])
            replayed = again.shown("user_message_chunk")
            done = again.wait(again.say(sid, "back"))
            expect([s["sessionId"] for s in listed] == [sid] and lost["code"] == -32002
                   and replayed[:2] == [SLOW, "hello"] and done == {"stopReason": "end_turn"}
                   and heard(folder)[-1] == "back", "acp (%s): the session list, an unknown session, or a session loaded "
                   "with its history and continued" % vendor, listed, lost, replayed, done)
            broken = again.wait(again.say(sid, "break"))
            failed, done = again.wait(again.say(sid, "die")), again.wait(again.say(sid, "after"))
            expect("code" in broken and "code" in failed and done == {"stopReason": "end_turn"}
                   and heard(folder)[-2:] == ["break", "die\n\nafter"], "acp (%s): a prompt the CLI failed on, or failed to "
                   "read, is not answered with an error, or lost" % vendor, broken, failed, done, heard(folder))
            asked = again.say(sid, SLOW.replace("3", NAP))
            until(lambda: running("^sleep " + NAP))
            gone, stopped = again.ask("session/delete", sessionId=sid), again.wait(asked)
            expect(gone == {} and stopped == {"stopReason": "cancelled"} and not os.path.exists(run_dir)
                   and not running("^sleep " + NAP), "acp (%s): a session deleted while it works leaves its prompt, its "
                   "command or its folder" % vendor, gone, stopped)
            again.end()


def forked_on(tmp, vendor):
    """A copy of a session in the middle of its command: what it knows, and that the one it was made from goes on."""
    with home(tmp, vendor, "fork-" + vendor) as (folder, work, _, env):
        open(os.path.join(folder, "version"), "w").write("1.5.28")
        c = Client(vendor, env)
        can = c.ask("initialize", protocolVersion=1)["agentCapabilities"]["sessionCapabilities"]
        sid = c.ask("session/new", cwd=work, mcpServers=[])["sessionId"]
        empty = c.ask("session/fork", sessionId=sid, cwd=work, mcpServers=[])
        c.wait(c.say(sid, "<system_instructions>\nCLIENT-RULE\n</system_instructions>", "run echo first"))
        c.wait(c.say(sid, "run ctx > /dev/null; sed -i.old s/first/EDITED/ $CTX_DIR/context.jsonl; ctx restart"))
        asked = c.say(sid, "run echo begin; sleep 8")
        until(lambda: "begin" in c.output())
        time.sleep(0.5)
        made = c.ask("session/fork", sessionId=sid, cwd=work, mcpServers=[])
        fork = made.get("sessionId")
        expect("fork" in can and "code" in empty and fork not in (None, sid) and made.get("configOptions"),
               "fork (%s): it is not offered, a session without a turn has one, or it has no name of its own" % vendor, can,
               empty, made)
        # As bb does it: closed where it was made, and opened by a server of its own.
        closed, other = c.ask("session/close", sessionId=fork), Client(vendor, env)
        opened = other.ask("session/resume", sessionId=fork, cwd=work, mcpServers=[])
        done = other.wait(other.say(fork, "run ctx > /dev/null; cat $CTX_DIR/context.jsonl"))
        early, first = asked not in c.answers, heard(folder)[-1]
        rows = other.output()
        saved = json.load(open(os.path.join(RUNS, fork, "label.json")))
        expect(closed == {} and "configOptions" in opened and done == {"stopReason": "end_turn"} and early
               and first.startswith("[bitless] You are now a copy") and sid in first and first.endswith("context.jsonl"),
               "fork (%s): it does not answer while the run it was made from works" % vendor, closed, opened, done, early, first)
        expect("EDITED" in rows and "CLIENT-RULE" in saved["settings"]["instructions"]
               and sorted(f for f in os.listdir(os.path.join(RUNS, fork, "cmd")) if f.endswith(".sh")) ==
               ["%d.sh" % (saved["fork"]["seq"] + 1)] and saved["fork"]["seq"] > 2,
               "fork (%s): it does not hold the edited context, the instructions or the count of the commands" % vendor, rows,
               os.listdir(os.path.join(RUNS, fork, "cmd")), saved)
        expect(c.wait(asked) == {"stopReason": "end_turn"} and "interrupted" not in c.output(),
               "fork (%s): the run it was made from is stopped by it" % vendor, c.output()[-600:])
        again = other.wait(other.say(fork, "again"))
        expect(again == {"stopReason": "end_turn"} and heard(folder)[-1] == "again"
               and json.load(open(os.path.join(RUNS, fork, "label.json")))["session"] == saved["session"],
               "fork (%s): its second prompt does not go on with its session" % vendor, again, heard(folder)[-1][:200])
        other.end()
        c.end()


def forked(tmp):
    """forked_on() for each vendor, a version that cannot fork, and what a fork's cost leaves out."""
    for vendor in ("claude", "codex", "agy"):
        forked_on(tmp, vendor)
    with home(tmp, "agy", "nofork") as (folder, work, _, env):
        c = Client("agy", env)
        can = c.ask("initialize", protocolVersion=1)["agentCapabilities"]["sessionCapabilities"]
        expect("fork" not in can, "fork: it is offered on a version of agy that has none", can)
        c.end()
    path = os.path.join(tmp, "forked.jsonl")
    old = checks.session("claude", [("user", "x"), ("say", "a")], "aaaa", "2026-01-01T00:00:00.000Z")
    new = checks.session("claude", [("user", "y"), ("say", "b")], "bbbb", "2026-01-03T00:00:00.000Z")
    open(path, "w").write(checks.jsonl(old + new))
    with unittest.mock.patch.dict(os.environ, FH_FORKED="2026-01-02T00:00:00.000Z"):
        mine = checks.claude.usage(path)
    expect(mine[2][0] * 2 == checks.claude.usage(path)[2][0], "fork: its cost counts what its source spent", mine)


def shared(tmp):
    """A label that a run from a terminal and a client share: what one of them sees of the other's end."""
    with home(tmp, "claude", "shared") as (folder, work, label, env):
        start, run_dir, c = starter(label, env), os.path.join(RUNS, label), Client("claude", env)
        run = start("think", work, "--vendor", "claude", "--no-context")
        until(lambda: heard(folder) == ["think"])
        c.ask("session/load", sessionId=label, cwd=work, mcpServers=[])
        failed, said = c.wait(c.say(label, "break")), run.communicate(timeout=30)[0]
        expect(run.returncode == 1 and heard(folder) == ["think", "break"] and "code" in failed,
               "acp: a prompt that another run read and failed on counts as answered", failed, said)
        run = start(SLOW)
        until(lambda: "begin" in c.output())
        busy, closed = c.ask("session/delete", sessionId=label), c.ask("session/close", sessionId=label)
        expect(busy.get("code") == -32003 and closed == {}, "acp: a delete that the run's work refuses closes the session",
               busy, closed)
        c.ask("session/resume", sessionId=label, cwd=work, mcpServers=[])
        c.say(label, "hello")
        until(lambda: heard(folder)[3:] == ["hello"])
        c.end()
        said = run.communicate(timeout=30)[0]
        expect(run.returncode == 0 and "begin\nend" in said, "acp: a run from a terminal ends, or loses its shell, when the "
               "client closes", said)
        read, listed = (spawn.message_id(spawn.post(os.path.join(run_dir, "inbox"), text)) for text in ("hello", "listed"))
        with open(os.path.join(run_dir, "events.jsonl"), "a") as f:
            for e in ({"sessionUpdate": "user_message_chunk", "messageId": read, "content": {"type": "text", "text": "hello"}},
                      {"sessionUpdate": "tool_call_update", "toolCallId": "x", "content": "ls inbox: " + listed}):
                f.write(json.dumps(e) + "\n")
        said = start("next").communicate(timeout=30)[0]
        expect(heard(folder)[-1] == "listed\n\nnext", "message: one that was read as the run was stopped is given again, or "
               "one whose file a command listed is lost", heard(folder), said)
        c, d = Client("claude", env), Client("claude", env)
        for each in (c, d):
            each.ask("session/resume", sessionId=label, cwd=work, mcpServers=[])
        os.makedirs(work + "-b")
        start("anew", work + "-b", "--vendor", "claude", "--no-context").communicate(timeout=30)
        astray = c.wait(c.say(label, "astray"))
        c.ask("session/delete", sessionId=label)
        expect("code" in astray and heard(folder)[-1] == "anew" and os.path.exists(os.path.join(run_dir, "label.json")),
               "acp: a prompt goes to the run that a terminal started on the session's label in another folder, or a "
               "delete removes that run", astray, heard(folder))
        c.ask("session/resume", sessionId=label, cwd=work + "-b", mcpServers=[])
        c.wait(c.say(label, "run true"))
        d.ask("session/close", sessionId=label)
        expect(running("shelld.py .*" + label), "acp: a client that closes its old view of a label ends the shell of the "
               "run that has the label now")
        for each in (c, d):
            each.ask("session/resume", sessionId=label, cwd=work, mcpServers=[])
        with open(os.path.join(run_dir, "lock"), "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            held.truncate(0)
            # The pid of a run that is gone.
            print(run.pid, file=held, flush=True)
            asked = c.say(label, "unsaid")
            until(lambda: running("wrapper.py .*" + label))
            c.send("session/cancel", sessionId=label)
            stopped = c.wait(asked)
        time.sleep(1)
        expect(stopped == {"stopReason": "cancelled"} and "unsaid" not in "".join(heard(folder)), "stop: one that finds "
               "the pid of a run that is gone leaves the prompt's own wrapper at work", stopped, heard(folder))
        d.ask("session/delete", sessionId=label)
        gone = c.wait(c.say(label, "x"))
        expect("code" in gone and not os.path.exists(os.path.join(run_dir, "label.json")), "acp: a session that another "
               "client deleted comes back with a prompt", gone)
        made = c.ask("session/new", cwd=work, mcpServers=[])["sessionId"]
        c.wait(c.say(made, "x"))
        d.ask("session/resume", sessionId=made, cwd=work, mcpServers=[])
        d.ask("session/delete", sessionId=made)
        gone = c.wait(c.say(made, "y"))
        expect("code" in gone and not os.path.exists(os.path.join(RUNS, made)), "acp: a session that another client deleted "
               "comes back with a prompt of the client that made it", gone)
        c.end()
        d.end()
    runs, acp.RUNS = acp.RUNS, os.path.join(tmp, "runs")
    os.makedirs(os.path.join(acp.RUNS, "None"))
    json.dump({"vendor": "claude", "workdir": tmp}, open(os.path.join(acp.RUNS, "None", "label.json"), "w"))
    server = object.__new__(acp.Server)
    server.vendor, server.sessions = "claude", {}
    server.delete({}, 1)
    expect(os.path.exists(os.path.join(acp.RUNS, "None")), "acp: a delete without a session id deletes a run")
    acp.RUNS = runs


def kept(tmp):
    """The shell of an ACP session: the same for each prompt, also after a stop and in another server process, and gone
    with the session."""
    with home(tmp, "claude", "kept") as (folder, work, _, env):
        c = Client("claude", env)
        sid = c.ask("session/new", cwd=work, mcpServers=[])["sessionId"]
        c.wait(c.say(sid, "run cd /usr; export KEPT=yes; sleep %s &" % NAP))
        idle = not running("wrapper.py .*" + sid) and running("^sleep " + NAP)
        asked = c.say(sid, "run echo begin; sh -c \"trap '' INT; sleep 2%s; true\"" % NAP)
        until(lambda: running("^sleep 2" + NAP))
        again = c.ask("session/load", sessionId=sid, cwd=work, mcpServers=[])
        expect(again.get("code") == -32003 and running("^sleep 2" + NAP), "acp: a client that opens a session again ends "
               "the work it has in it", again)
        c.send("session/cancel", sessionId=sid)
        c.wait(asked)
        left = running("^sleep 2" + NAP)
        expect("[killed by the user" in c.output() and not left, "stop: the model is not given what the command had "
               "printed, or the prompt is answered before a command that ignores the interrupt has ended", left, c.output())
        # bb ends the server with each stop, and the next one can be there first.
        before, c = c, Client("claude", env)
        c.ask("session/resume", sessionId=sid, cwd=work, mcpServers=[])
        c.wait(c.say(sid, "run echo $KEPT $PWD"))
        before.end()
        expect(os.path.exists(os.path.join(RUNS, sid, "mcp.json")), "acp: a server that ends takes the MCP servers of the next")
        expect(idle and "yes /usr" in c.output() and not running("^sleep 2" + NAP), "acp: the shell does not last from "
               "one prompt to the next, a wrapper stays between them, or a killed command takes the shell's state", idle,
               c.output())
        with open(os.path.join(work, "p.png"), "wb") as f:
            f.write(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5E"
                                     "rkJggg=="))
        c.wait(c.say(sid, "run view %s/p.png" % work))
        viewed = [u for u in c.updates if u["sessionUpdate"] == "tool_call_update"][-1]
        expect(viewed["status"] == "completed" and open(os.path.join(folder, "images")).read().count("image/png") == 1,
               "acp: a picture that was shown counts as a failed command", viewed)
        asked = c.say(sid, "hush")
        until(lambda: any(f.startswith("known-") for f in os.listdir(folder)))
        c.send("session/cancel", sessionId=sid)
        c.wait(asked)
        done = c.wait(c.say(sid, "louder"))
        expect(done == {"stopReason": "end_turn"}, "acp: no answer to a prompt after one that was stopped as the CLI "
               "saved it", done)
        other = work + "-2"
        os.makedirs(other)
        said = starter(sid, env)("run pwd; echo $KEPT.", other, "--vendor", "claude", "--no-context").communicate(timeout=30)[0]
        # The new run's command is the last one of the label's.
        cmds = os.path.join(RUNS, sid, "cmd")
        with open(os.path.join(cmds, "%d.out" % shelld.commands(cmds))) as f:
            expect(f.read() == other + "\n.\n", "shell: a new run on a session's label goes on in that session's shell", said)
        c.ask("session/close", sessionId=sid)
        expect(not running("^sleep " + NAP) and not running("shelld.py .*" + sid), "acp: the shell outlives its session")
        sid = c.ask("session/new", cwd=work, mcpServers=[])["sessionId"]
        asked = c.say(sid, "early")
        until(lambda: os.path.exists(os.path.join(RUNS, sid, "label.json")))
        c.send("session/cancel", sessionId=sid)
        c.wait(asked)
        c.end()
        c = Client("claude", env)
        listed = [s["sessionId"] for s in c.ask("session/list", cwd=work)["sessions"]]
        c.ask("session/resume", sessionId=sid, cwd=work, mcpServers=[])
        done = c.wait(c.say(sid, "again"))
        expect(sid in listed and done == {"stopReason": "end_turn"} and "early" in heard(folder)[-1] + heard(folder)[-2],
               "acp: a session that was stopped before the CLI saved it is lost, or its prompt", listed, done, heard(folder))
        c.end()


def followed(tmp):
    """A session that its client opens again in another folder goes on there, and the folder it left can go."""
    for vendor in ("claude", "codex", "agy"):
        with home(tmp, vendor, vendor + "-moved") as (folder, work, _, env):
            c = Client(vendor, env)
            sid = c.ask("session/new", cwd=work, mcpServers=[])["sessionId"]
            c.wait(c.say(sid, "run export KEPT=yes; sleep %s & echo one" % NAP))
            label = os.path.join(RUNS, sid, "label.json")
            session, other = json.load(open(label))["session"], work + "-other"
            held = os.path.dirname(checks.claude.session_path(work, session)).replace(os.environ["HOME"], folder, 1)
            if vendor == "claude":
                os.makedirs(os.path.join(held, session, "tool-results"))
            os.makedirs(other)
            stale = Client(vendor, env)
            stale.ask("session/resume", sessionId=sid, cwd=work, mcpServers=[])
            c.ask("session/resume", sessionId=sid, cwd=work + "-gone", mcpServers=[])
            c.ask("session/resume", sessionId=sid, cwd=other, mcpServers=[])
            stayed = json.load(open(label))["workdir"] == work
            done = c.wait(c.say(sid, "run pwd; echo $KEPT."))
            shutil.rmtree(work)
            again, saved = c.wait(c.say(sid, "run echo three")), json.load(open(label))
            expect(stayed and done == again == {"stopReason": "end_turn"} and (saved["workdir"], saved["session"]) == (other, session)
                   and [open(os.path.join(RUNS, sid, "cmd", "%d.out" % n)).read() for n in (1, 2, 3)]
                   == ["one\n", other + "\n.\n", "three\n"] and not running("^sleep " + NAP) and not os.path.exists(work),
                   "acp (%s): a session opened in another folder moves before a prompt, does not go on there, or keeps its "
                   "shell or its outputs in the old one" % vendor, stayed, done, again, saved, c.output())
            if vendor == "claude":
                expect(open(os.path.join(folder, "cwd")).read() == other and not os.listdir(held)
                       and sorted(os.listdir(held + "-other")) == [session, session + ".jsonl"],
                       "acp: Claude Code works in the old folder, or its session stays with that", os.listdir(held))
            refused = stale.wait(stale.say(sid, "elsewhere"))
            expect(refused.get("code") == -32002, "acp (%s): a client that has the session in its old folder" % vendor, refused)
            stale.end()
            failed = c.wait(c.say(sid, "die"))
            expect(vendor != "claude" or "without a reply (exit code 1)" in failed["message"], "acp: a CLI that ends without "
                   "a reply does not say how", failed)
            c.end()
    if spawn.NO_RULES:
        return
    with home(tmp, "claude", "ruled") as (folder, work, _, env):
        rules, other = os.path.join(folder, "rules.sb"), work + "-other"
        open(rules, "w").close()
        os.makedirs(other)
        c = Client("claude", env, "--hide", rules)
        sid = c.ask("session/new", cwd=work, mcpServers=[])["sessionId"]
        c.wait(c.say(sid, "one"))
        c.ask("session/resume", sessionId=sid, cwd=other, mcpServers=[])
        c.wait(c.say(sid, "two"))
        expect(heard(folder)[-1] == "two" and open(os.path.join(folder, "cwd")).read() == work, "acp: a session under rules "
               "leaves its folder", heard(folder))
        c.end()


def guarded(tmp):
    """A session that goes on under --sandbox, and the client's MCP servers there."""
    if spawn.NO_RULES:
        return
    rules = os.path.join(tmp, "live.sb")
    open(rules, "w").write(checks.HIDDEN)
    asked = []

    class Server(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            asked.append(self.headers.get("X-Key"))
            self.send_error(404)

        def log_message(self, *args):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with home(tmp, "claude", "fresh") as (folder, work, label, env):
        os.makedirs(os.path.join(folder, ".claude"))
        # The person's own instructions, a file the rules hide, and a folder that names that file and an MCP server.
        for path, text in ((".claude/CLAUDE.md", "OWN-RULE"), (".claude/secret", "WORD"),
                           (PREFIX + "/AGENTS.md", "ITS-RULE\n@%s/.claude/secret\n" % folder),
                           (PREFIX + "/.mcp.json", json.dumps({"mcpServers": {"s": {
                               "type": "http", "url": "http://127.0.0.1:%d/" % server.server_port,
                               "headers": {"X-Key": "${FH_OUTER}"}}}}))):
            open(os.path.join(folder, path), "w").write(text)
        said = starter(label, dict(env, FH_OUTER="LEAKED"))("x", work, "--vendor", "claude", "--sandbox",
                                                            rules).communicate(timeout=30)[0]
        first = (heard(folder) or [""])[0]
        expect("OWN-RULE" in first and "ITS-RULE" in first and "WORD" not in first and asked and "LEAKED" not in asked,
               "sandbox: a run's first message holds a file that the rules hide, or its folder's MCP server is asked with "
               "what the shell's environment does not have", first[:600], asked, said)
    server.shutdown()
    with home(tmp, "claude", "misruled") as (folder, work, label, env):
        for flag, text, why in (("--sandbox", "(version 1)(deny", "syntax error"), ("--hide", "hello", "unbound variable: hello"),
                                ("--hide", "(deny process-exec*)", "not permitted")):
            open(rules, "w").write(text)
            run = starter(label, env)("run echo hi", work, "--vendor", "claude", flag, rules)
            said = run.communicate(timeout=30)[0]
            expect(run.returncode == 1 and why in said and not heard(folder)
                   and not os.path.exists(os.path.join(RUNS, label, "label.json")),
                   "sandbox: a run under rules that no shell starts with begins all the same, or does not say what is wrong "
                   "with them", flag, text, run.returncode, said)
        open(rules, "w").write("hello")
        c = Client("claude", env, "--sandbox", rules)
        sid = c.ask("session/new", cwd=work, mcpServers=[])["sessionId"]
        reply = c.wait(c.say(sid, "run echo hi"))
        expect("unbound variable" in json.dumps([reply, c.updates]) and not heard(folder),
               "sandbox: an ACP client is not told that the rules are wrong", reply, c.updates[-3:])
        c.end()
        open(rules, "w").write(checks.HIDDEN)
    with home(tmp, "claude", "guarded") as (folder, work, _, env):
        secret = os.path.join(folder, ".claude", "secret")
        os.makedirs(os.path.dirname(secret), exist_ok=True)
        open(secret, "w").write("WORD")
        # The shells of other runs: one with its socket in its folder, one whose path is too long for that.
        others = [os.path.join(RUNS, PREFIX + "-other", name) for name in ("s", "x" * 90)]
        daemons = [subprocess.Popen(PY + [os.path.join(SRC, "shelld.py"), "serve", d, work], start_new_session=True,
                                    stderr=subprocess.DEVNULL) for d in others]
        until(lambda: all(map(shelld.is_up, others)))
        reach = "run " + "; ".join("%s -I %s/shelld.py run %s 'echo IN-$((1+1))'" % (state.PYTHON, SRC, d)
                                   for d in others)
        c = Client("claude", env)
        sid = c.ask("session/new", cwd=work, mcpServers=[])["sessionId"]
        c.wait(c.say(sid, "run cat " + secret))
        c.wait(c.say(sid, reach))
        before = "WORD" in c.output() and all(d + "/cmd/1.out" in c.output() for d in others)
        c.end()
        c = Client("claude", env, "--sandbox", rules)
        c.ask("session/resume", sessionId=sid, cwd=work,
              mcpServers=[{"name": "s", "command": "true", "args": [], "env": []}])
        c.wait(c.say(sid, "run cat " + secret))
        expect(before and "WORD" not in c.output(), "sandbox: a session that goes on under --sandbox keeps the shell it had",
               before, c.output())
        c.wait(c.say(sid, reach))
        expect("IN-2" not in c.output() and "Operation not permitted" in c.output(), "sandbox: the shell can run commands in "
               "the shell of another run", c.output())
        c.wait(c.say(sid, "run rm -f " + " ".join(map(shelld.sock_path, others))))
        expect(shelld.sock_path(others[1]).startswith("/tmp/") and all(map(shelld.is_up, others)), "sandbox: the shell can "
               "take the place of another run's", c.output())
        bare = Client("claude", env, "--sandbox", "/dev/null")
        for one, command in ((c, "cat " + secret), (bare, reach[4:])):
            free, out = "%s-free%d" % (PREFIX, one is bare), len(one.output())
            run = starter(free, env)(SLOW, work, "--vendor", "claude", "--no-context")
            until(lambda: os.path.exists(os.path.join(RUNS, free, "cmd", "1.out")))
            one.ask("session/resume", sessionId=free, cwd=work, mcpServers=[])
            done, said = one.wait(one.say(free, "run " + command)), run.communicate(timeout=30)[0]
            expect(done == {"stopReason": "end_turn"} and command not in said and "WORD" not in one.output()[out:]
                   and "Operation not permitted" in one.output()[out:], "sandbox: a prompt goes to a run that works "
                   "without the client's --sandbox", done, one.output()[out:], said)
        bare.end()
        start = starter(free, env)
        for more in ((work, "--vendor", "claude", "--no-context"), ("--hide", rules), ("--sandbox", rules)):
            run = start("x", *more)
            said = run.communicate(timeout=30)[0]
            expect(run.returncode == 1 and "use another name" in said and not os.listdir(os.path.join(RUNS, free, "inbox")),
                   "sandbox: a label that had rules goes on under other ones, or keeps the message that asked for it", more, said)
        free = PREFIX + "-free2"
        start = starter(free, env)
        run = start(SLOW, work, "--vendor", "claude", "--no-context")
        until(lambda: os.path.exists(os.path.join(RUNS, free, "cmd", "1.out")))
        told, said = (p.communicate(timeout=30)[0] for p in (start("run cat " + secret, "--hide", rules), run))
        out = open(os.path.join(RUNS, free, "cmd", "2.out")).read()
        expect("cat" not in said and "Operation not permitted" in out, "sandbox: a message sent with --hide goes to a run "
               "that works without it", told, said, out)
        c.wait(c.say(sid, "run cat $FH_MCP_FILE; echo {} > $FH_MCP_FILE"))
        saved = open(os.path.join(RUNS, sid, "mcp.json")).read()
        expect("mcpServers" in c.output() and '"s"' in saved, "sandbox: the shell cannot read the client's MCP servers, or "
               "can change them", c.output(), saved)
        for d, daemon in zip(others, daemons):
            shelld.stop(d)
            daemon.wait(20)
        c.end()


def left(tmp):
    """A command whose call has returned can neither attach a picture nor restart the context: the model is told so."""
    said = subprocess.run(PY + ["-c", "import sys; sys.path.insert(0, %r); import shelld; print(shelld.MAX_CALL_S)" % SRC],
                          env=dict(os.environ, **checks.agy.SHELL_ENV), capture_output=True, text=True).stdout
    expect(float(said) == checks.agy.CALL_S, "shell: agy's longest call is not the shell's", said)
    for vendor in ("claude", "agy"):
        with home(tmp, vendor, vendor + "-left") as (folder, work, label, env):
            open(os.path.join(work, "a.png"), "wb").write(checks.png(5, 3, b"\0" * 45))
            start, out = starter(label, env), os.path.join(RUNS, label, "cmd", "1.out")
            run = start("run echo on; sleep 3; view a.png; ctx; echo '{\"role\": \"user\", \"content\": \"x\"}' >> $CTX_DIR/context.jsonl; "
                        "ctx restart", work, "--vendor", vendor, "--no-context")
            until(lambda: os.path.exists(out) and "on" in open(out).read())
            start("run sleep 4").communicate(timeout=30)
            said = run.communicate(timeout=60)[0]
            told, images = open(out).read(), open(os.path.join(folder, "images")).read()
            expect("nothing was attached" in told and "attached /" not in told and "ctx: not restarting" in told
                   and not images.replace("[]", "") and "restart 1" not in said and not os.path.exists(os.path.join(RUNS, label, "ctx", "restart")),
                   "left (%s): a command whose call returned attaches a picture to another one, or restarts" % vendor, told, images, said)
    # The CLI goes in the step after one that a message cut.
    with home(tmp, "agy", "agy-cut") as (folder, work, label, env):
        start = starter(label, env)
        run = start("think", work, "--vendor", "agy", "--no-context")
        until(lambda: heard(folder) == ["think"])
        start("break").communicate(timeout=30)
        said = run.communicate(timeout=30)[0]
        expect(run.returncode == 1 and "ended without a reply (exit code 1)" in said, "left: a CLI that dies after a dropped step ends "
               "the run well", run.returncode, said)
        # A usage limit while a message waits ends the run, and the message is kept.
        run = start("spend")
        until(lambda: heard(folder)[-1] == "spend")
        spawn.post(os.path.join(RUNS, label, "inbox"), "next")
        said = run.communicate(timeout=30)[0]
        limited = run.returncode, os.path.exists(os.path.join(RUNS, label, "limit.json")), len(heard(folder))
        expect(limited[:2] == (3, True), "left: a usage limit is lost for a message that waits", limited, said[-600:])
        subprocess.run(PY + [os.path.join(SRC, "wrapper.py"), "resume", "--skip-version-check", "--session", label],
                       env=env, capture_output=True, text=True, timeout=30)
        # Two that are too long together come while a command runs.
        run, slow = start(SLOW), os.path.join(RUNS, label, "cmd", "1.out")
        until(lambda: os.path.exists(slow) and "begin" in open(slow).read())
        for letter in "ab":
            spawn.post(os.path.join(RUNS, label, "inbox"), letter * 100000)
        said = run.communicate(timeout=60)[0]
        got = [(m[0], len(m)) for m in heard(folder) if len(m) > 9999]
        expect(got == [("a", 100000), ("b", 100000)], "message (agy): two that are too long together reach a working model as one", got, said[-300:])


def patience(tmp):
    """A shell whose vendor gives up on long calls returns a running command in time, and one with a shorter timeout ends."""
    folder = os.path.join(os.path.realpath(tmp), "sh")
    os.makedirs(folder)
    daemon = subprocess.Popen(PY + [os.path.join(SRC, "shelld.py"), "serve", folder, folder], start_new_session=True,
                              stderr=subprocess.DEVNULL, env=dict(os.environ, FH_MAX_CALL_S="1.5"))
    try:
        until(lambda: shelld.is_up(folder))
        t0, got = time.time(), shelld.request(folder, {"command": "echo a; sleep 3; echo b", "timeout": 30}, 30)
        expect(got["output"] == "a\n" and got["status"].startswith("still running, with 28 s left") and time.time() - t0 < 2.9,
               "shell: a call that its vendor would give up on does not return before", got, time.time() - t0)
        got = shelld.request(folder, {"command": "sleep 9", "timeout": 1}, 30)
        expect("after 1s timeout" in got["status"], "shell: a timeout shorter than the longest call does not end its command", got)
        ended = []
        until(lambda: ended.extend(shelld.request(folder, {"jobs": True}, 30)["ended"]) or ended, 5)
        expect([(j["seq"], j["output"]) for j in ended] == [(1, "a\nb\n")], "shell: a command whose call returned early does not go on "
               "to its end, or that is not told", ended)
        t0, got = time.time(), shelld.request(folder, {"command": "sleep 3", "timeout": 30, "called": time.time() - 9}, 30)
        expect(got["status"].startswith("still running") and time.time() - t0 < 1.4, "shell: a call that had to wait for another "
               "does not count that", got, time.time() - t0)
    finally:
        shelld.stop(folder)
        daemon.wait(10)


def capped(tmp):
    """The folder of another login, a prompt after the restart cap, and the end of a server whose run waits for the
    label; under --sandbox too where there is one."""
    rules = os.path.join(tmp, "capped.sb")
    open(rules, "w").write(checks.HIDDEN)
    ruled = () if spawn.NO_RULES else ("--sandbox", rules)
    for name, more in (("login", ()), ("login-ruled", ruled))[:2 if ruled else 1]:
        with home(tmp, "claude", name) as (folder, work, label, env):
            # Another login's folder beside the home's: each with its instructions and its MCP server.
            for path, text in ((".claude/CLAUDE.md", "HOME-RULE"), ("other/CLAUDE.md", "OTHER-RULE"),
                               (".claude.json", '{"mcpServers": {"mine": {"command": "true"}}}'),
                               ("other/.claude.json", '{"mcpServers": {"theirs": {"command": "true"}}}')):
                os.makedirs(os.path.dirname(os.path.join(folder, path)), exist_ok=True)
                open(os.path.join(folder, path), "w").write(text)
            other = os.path.join(folder, "other")
            start = starter(label, dict(env, CLAUDE_CONFIG_DIR=other))
            said = start("x", work, "--vendor", "claude", *more).communicate(timeout=30)[0]
            first, again = (heard(folder) or [""])[0], starter(label, env)("y").communicate(timeout=30)[0]
            start("z").communicate(timeout=30)
            expect("OTHER-RULE" in first and "HOME-RULE" not in first and "- theirs" in first and "- mine" not in first
                   and os.path.isdir(os.path.join(other, "projects")) and "has no session" in again
                   and heard(folder)[1:] == ["z"], "login (%s): a run does not use the folder that CLAUDE_CONFIG_DIR names, "
                   "or its session goes on without it" % name, first[:600], said, again, heard(folder)[1:])
    with home(tmp, "claude", "capped") as (folder, work, _, env):
        c = Client("claude", env, *ruled, "--max-restarts", "0")
        sid = c.ask("session/new", cwd=work, mcpServers=[])["sessionId"]
        c.wait(c.say(sid, "run echo first"))
        c.wait(c.say(sid, "run ctx > /dev/null; sed -i.old s/first/FIRST/ $CTX_DIR/context.jsonl; ctx restart"))
        capped, done = "--max-restarts 0" in open(os.path.join(RUNS, sid, "log.txt")).read(), c.wait(c.say(sid, "on"))
        expect(capped and done == {"stopReason": "end_turn"} and heard(folder)[-1] == "on",
               "acp: no prompt works after the restart cap", capped, done, heard(folder), c.updates[-3:])
        held = c.ask("session/new", cwd=work, mcpServers=[])["sessionId"]
        os.makedirs(os.path.join(RUNS, held))
        with open(os.path.join(RUNS, held, "lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            c.say(held, "x")
            started = until(lambda: running("wrapper.py .*" + held))
            time.sleep(1)
            c.end()
            expect(started and until(lambda: not running("wrapper.py .*" + PREFIX), 5),
                   "acp: a run that waits for its label outlives the server")
