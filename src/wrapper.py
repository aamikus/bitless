#!/usr/bin/env python3
"""Run a vendor's CLI in the stripped one-tool configuration, and start it again in a new session whenever the model
restarts from its edited context.

usage: wrapper.py run --vendor <claude|codex|agy> --session LABEL [--dir DIR] (TASK | --file FILE) [options; see --help]
       wrapper.py send --session LABEL TEXT   a message to that run: into its work, or as its next turn once it ended
       wrapper.py resume --session LABEL      resume a run that stopped on a usage limit (exit 3)
Every message, the task included, is a file in the run's inbox/ until the model has read it. While the CLI works, one
goes in through the CLI's own input (a vendor without one is stopped and resumed): a command still running returns
early and goes on in its own shell, a thought or reply in progress is dropped. The run is over when the model has
replied and no message, returned command or started run is left; one that ends later wakes the model with its result. A
message that a stop or a failure left unread goes with the label's next one. An overload of the machine by the run's own
processes reaches the model like a message.
Everything about the vendor's CLI is in vendors/<vendor>.py. Unless --no-ctx the model edits its own context: `ctx`
writes it to a file, and after `ctx restart` the bash server holds back the result of the command then running, the
wrapper stops the CLI and starts a new session of the same vendor whose first message is the edited file followed by
that command and its result. The vendor's session files are only ever read, and the shell lives on across the
restart. Nothing else trims the context: the vendor's own compaction near the model's window is the backstop.
On a new version of the vendor's CLI, check/versioncheck.py runs its round trip before any real work, unless
--no-check-wait.
Writes runs/<label>/ in state.STATE: out-N.jsonl (the CLI's output per turn), err-N.txt, log.txt, events.jsonl (the conversation as
ACP session updates; acp.py shows it), inbox/, ctx/ (the editable
context file, the restart's flags and the rows of the message that started the session), shell/, label.json (the label's
vendor, folder and settings, its session id and the ids of its earlier sessions; another vendor cannot resume it), lock
and ended (who has the label and the exit code of its last run, for those who wait for it), spawn/
(the queue of `bitless` calls from the shell), children.jsonl and sub/<label>/ (the runs those calls started).
SIGTERM or Ctrl-C stops the run: the model, its commands and the runs it started. The shell ends with the run; that of an ACP session
stays for the next prompt, until the session is closed or an hour passes without a command.
By default a usage limit ends the run at once with exit code 3 and writes limit.json so the caller or `bitless resume`
can resume it after reset; --max-limit-wait opts into waiting in-process for resets within that window.
Exit codes: 0 the task ended with a reply; 1 an error result, no result, the restart cap reached with a restart
pending, the label already running, or a message not delivered; 2 the version check failed; 3 usage limits; 128 and
the signal's number when it was stopped.
"""
import argparse
import atexit
import contextlib
import fcntl
import importlib
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import types
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import image  # noqa: E402
import limits  # noqa: E402
import machine  # noqa: E402
import shelld  # noqa: E402
import spawn  # noqa: E402
import state  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
# Between two looks at the machine.
WATCH_S = 5
# How long a shell that is there may take to answer, when the run would go wrong without the answer.
SHELL_STALL_S = 60

ap = argparse.ArgumentParser(prog="bitless", description="run starts a session with a task, send writes to one while it "
                             "works or afterwards, resume goes on with one that a usage limit stopped.")
ap.add_argument("command", choices=("run", "send", "resume"))
ap.add_argument("message", nargs="?", metavar="text", help="the task, or what to tell the session")
ap.add_argument("--file", type=argparse.FileType("r"), help="a file with the text, - for stdin")
ap.add_argument("--session", dest="label", required=True, metavar="NAME", help="the name you give the session and reach it by")
ap.add_argument("--dir", dest="workdir", help="run: the folder it works in (default: this one)")
ap.add_argument("--vendor", choices=spawn.VENDORS, help="run: whose CLI runs the model")
ap.add_argument("--vendor-session", dest="resume", metavar="ID",
                help="run: go on with this conversation of the vendor's CLI instead of a new one")
ap.add_argument("--no-ctx", action="store_true", help="the model does not edit its own context: no ctx command and no word of it in the prompt")
ap.add_argument("--model", help="default: the vendor's, as `bitless models` shows it")
ap.add_argument("--effort", help="passed to the vendor's CLI")
ap.add_argument("--limit", type=int, help="context tokens shown to the model as its limit; nothing acts on it "
                                          "(default: no limit)")
ap.add_argument("--max-restarts", type=int, help="default: 100")
# For the version check's own runs.
ap.add_argument("--skip-version-check", action="store_true", help=argparse.SUPPRESS)
ap.add_argument("--no-check-wait", action="store_true",
                help="never wait for the check of a new CLI version: until it passes, run the last version that did "
                     "(claude, while it is installed) or the new one unchecked")
ap.add_argument("--max-limit-wait", default="0",
                help="longest usage-limit reset to wait out (e.g. 5h, 24h, none; default: 0, exit 3 at once)")
ap.add_argument("--no-context", action="store_true",
                help="no block of instructions, skills and MCP servers for the model")
ap.add_argument("--sandbox", type=argparse.FileType("r"),
                help="sandbox-exec rules added to the shell's profile: network only to loopback, other runs hidden, "
                     "clean environment, no login profile")
ap.add_argument("--hide", type=argparse.FileType("r"),
                help="sandbox-exec rules added to an allow-everything profile for the shell, to hide paths; network, "
                     "environment and login profile stay; other runs are hidden")
ap.add_argument("--profile", help="a folder like ~/.claude, whose CLAUDE.md, rules and skills go in the first message "
                                  "instead of the person's own, beside those a vendor's CLI sends itself")
# A pipe from the run or the ACP server that started this one: its settings, then EOF when it ends.
ap.add_argument("--inherit", type=int, help=argparse.SUPPRESS)
# From the ACP server: that it is one, its client's own instructions and the folder the client moved the session to.
ap.set_defaults(acp=False, instructions=None, folder=None)
a = ap.parse_intermixed_args()
# Elsewhere than in its own folder, a run would write over other runs or files.
if not all(part.strip(".") for part in a.label.split("/")):
    ap.error("a session's name cannot be empty or hold an empty, . or .. part")
started = time.time_ns()
state.private()
run_dir = os.path.join(state.RUNS, a.label)
label_file, inbox = os.path.join(run_dir, "label.json"), os.path.join(run_dir, "inbox")
known = json.load(open(label_file)) if os.path.exists(label_file) else {}
# A message goes to the label's last session, with the settings it ran on.
follow = a.command != "run"
if follow and (a.workdir or a.resume):
    # A working run would take the message into its own session.
    ap.error("--dir and --vendor-session go with run")
if follow and not known.get("workdir"):
    ap.error("there is no session %s; `bitless run` starts one" % a.label)
if follow:
    a.vendor, a.workdir = a.vendor or known["vendor"], known["workdir"]
elif not a.vendor:
    ap.error("--vendor is required to start a session")
if a.file and a.message is not None:
    ap.error("the text is given twice, as an argument and with --file")
if a.file:
    a.message = a.file.read()
a.workdir = a.workdir or os.getcwd()
owner = known.get("vendor", a.vendor)
if owner != a.vendor:
    sys.exit("session %s runs on %s, so --vendor %s cannot continue it; use --vendor %s or another name"
             % (a.label, owner, a.vendor, owner))
# ctx.py and the bash server pick their vendor module by this name.
os.environ["FH_VENDOR"] = a.vendor
# The MCP servers an ACP client names, beside the person's own.
mcp_file = os.environ["FH_MCP_FILE"] = os.path.join(run_dir, "mcp.json")
vendor = importlib.import_module("vendors." + a.vendor)
sandbox_rules = a.sandbox and a.sandbox.read()
hide_rules = a.hide and a.hide.read()


# Whether this process has the label, and where it says how it ended.
holding, ended_file = False, os.path.join(run_dir, "ended")
SIGNALS = signal.SIGTERM, signal.SIGINT, signal.SIGHUP


def tell_end(code):
    global holding
    if holding:
        holding = False
        open(ended_file, "w").write(str(code))


def end(code):
    """Exit, and tell those who wait for the label how this run ended."""
    tell_end(code)
    sys.exit(code)


def leave(number, _):
    # A second signal must not cut the first one's clean-up short.
    for each in SIGNALS:
        signal.signal(each, signal.SIG_IGN)
    end(128 + number)


for number in SIGNALS:
    # Under nohup the run goes on when the terminal closes.
    if signal.getsignal(number) != signal.SIG_IGN:
        signal.signal(number, leave)
inherited, within = {}, None
if a.inherit is not None:
    # The parent's settings come from its memory, never from a file its shell could edit.
    parent_pipe = os.fdopen(a.inherit)
    inherited = json.loads(parent_pipe.readline())
    sandbox_rules, hide_rules = inherited.pop("sandbox_rules", sandbox_rules), inherited.pop("hide_rules", hide_rules)
    within = inherited.pop("within", None)
    # EOF on the pipe means the parent's wrapper is gone, even if it was killed before its own stop could run.
    threading.Thread(target=lambda: (parent_pipe.read(), os.kill(os.getpid(), signal.SIGTERM)), daemon=True).start()
# A message sent with rules is for a run under the same ones.
rules = None if sandbox_rules is None and hide_rules is None else [sandbox_rules, hide_rules]
if follow:
    saved = known.get("settings") or {}
    # Restore only current persisted settings (including instructions) so obsolete keys in older labels cannot fail resume.
    vars(a).update({k: v for k, v in saved.items()
                    if k in vars(a) and k not in ("sandbox_rules", "hide_rules", "max_limit_wait")
                    and (getattr(a, k) is None or getattr(a, k) is False)})
    if not rules:
        sandbox_rules, hide_rules = saved.get("sandbox_rules"), saved.get("hide_rules")
vars(a).update(inherited)
try:
    max_wait = limits.parse_wait(a.max_limit_wait)
except ValueError as exc:
    ap.error(str(exc))
a.max_restarts = 100 if a.max_restarts is None else a.max_restarts
a.model = a.model or vendor.DEFAULT_MODEL
# The model gets the profile's paths, and its shell is in another folder.
a.profile = a.profile and os.path.abspath(a.profile)
recover = a.command == "resume"
if recover and a.message is not None:
    ap.error("resume takes no text; `bitless send` does")
if not (a.message or "").strip() and not a.acp and not recover:
    ap.error("the text is missing: give it as an argument or with --file")
if None not in (sandbox_rules, hide_rules):
    ap.error("--sandbox and --hide are two shell profiles; pick one")
# Under a shell profile the folder is the model's to write, so nothing written there is read or followed outside it.
confined = sandbox_rules is not None or hide_rules is not None
if confined and spawn.NO_RULES:
    sys.exit(spawn.NO_RULES)
if confined:
    # Under rules that the shell cannot start with, the model would work without one.
    tried = subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)\n(allow default)\n" + (sandbox_rules or hide_rules or ""),
                            state.PYTHON, "-I", "-c", ""], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if tried.returncode:
        sys.exit("bitless: no shell starts under the --sandbox or --hide rules: %s" % tried.stderr.strip())

workdir = os.path.realpath(a.folder or a.workdir)
# The folder the label's session has been in so far, where that is another one.
left = a.workdir if a.folder and workdir != a.workdir else None
if within and not (workdir + os.sep).startswith(within + os.sep):
    sys.exit("wrapper: %s is not inside %s, the folder of the run that started this one" % (workdir, within))
ctx_dir = os.path.join(run_dir, "ctx")
shell_dir = os.path.join(run_dir, "shell")
os.makedirs(ctx_dir, exist_ok=True)


def unread(any_rules=False):
    """The inbox's messages, oldest first: those for a run under these rules, or all of them."""
    found = []
    for name in sorted(os.listdir(inbox)) if os.path.isdir(inbox) else []:
        path = os.path.join(inbox, name)
        # The run that holds the label can take one meanwhile.
        if name.endswith(".json") and os.path.exists(path):
            with contextlib.suppress(FileNotFoundError), open(path) as f:
                if any_rules or json.load(f).get("limits") in (None, [sandbox_rules, hide_rules]):
                    found.append(path)
    return found


def was_read(path):
    """Whether the run has shown a message as read, which it does before the file leaves the inbox."""
    shown, start = os.path.join(run_dir, "events.jsonl"), json.dumps(chunk(READ, spawn.message_id(path), ""))
    start = start[:start.index(', "content"')]
    return os.path.exists(shown) and any(line.startswith(start) for line in open(shown))


def chunk(kind, mid, text):
    return {"sessionUpdate": kind, "messageId": mid, "content": {"type": "text", "text": text}}


READ = "user_message_chunk"
# Of the CLI's output, a result in a longer line is not kept.
LONG_LINE = 1 << 16


task = a.message
mine = spawn.post(inbox, task, rules) if follow and task is not None else None
lock = open(os.path.join(run_dir, "lock"), "a")
while True:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # At once: a stop that reads the lock would signal the run before, whose pid is gone or another program's.
        lock.truncate(0)
        print(os.getpid(), file=lock, flush=True)
        for path in filter(was_read, unread()):
            # The run was stopped in between.
            os.remove(path)
        break
    except OSError:
        if (not follow or recover) and not a.acp:
            sys.exit("session %s is already running%s" % (
                a.label, "" if recover else "; `bitless send` writes to it, or use another name"))
        if mine and not os.path.exists(mine):
            break
        time.sleep(0.1)
if mine and not os.path.exists(mine):
    if was_read(mine):
        print("delivered: %s was working and has read it" % a.label)
        sys.exit(0)
    sys.exit("not delivered: %s dropped the message; its log.txt says why" % a.label)
# Read again: the run that held the lock may have moved on to another session.
known = json.load(open(label_file)) if os.path.exists(label_file) else {}
if follow and (known.get("vendor"), known.get("workdir")) != (a.vendor, a.workdir):
    if mine:
        os.remove(mine)
    sys.exit("not delivered: session %s was removed or started again elsewhere while the message waited" % a.label)
had = [(known.get("settings") or {}).get(k) for k in ("sandbox_rules", "hide_rules")]
if had not in ([None, None], [sandbox_rules, hide_rules]):
    if mine:
        os.remove(mine)
    # A process that its shell left behind can still write in the run's folder, and so start runs under the new rules.
    sys.exit("session %s ran under other --sandbox or --hide rules; use another name" % a.label)
if not os.path.isdir(workdir):
    if mine:
        os.remove(mine)
    sys.exit("there is no folder %s" % workdir)
# How the label's last run ended.
last = open(ended_file).read() if os.path.exists(ended_file) else "0"
limit_file = os.path.join(run_dir, "limit.json")
prev_limit = None
if os.path.exists(limit_file):
    with contextlib.suppress(OSError, ValueError):
        prev_limit = json.load(open(limit_file))
if recover and prev_limit is None:
    sys.exit("session %s did not stop on a usage limit; `bitless send` goes on with it" % a.label)
# Whether this run dropped the message it was started with.
lost = False
asked = [mine] if mine else unread() if a.acp else []
if asked and last != "0" and all(spawn.posted(f) < os.stat(ended_file).st_mtime_ns for f in asked):
    # It would do the stopped or failed work again; it goes with the next message.
    sys.exit("not read yet: %s was stopped or failed before that (exit code %s); its next message takes this one along"
             % (a.label, last))
# Whether this run leaves the session that the label had, or its folder.
moved = not follow and (not a.resume or a.resume != known.get("session") or workdir != known.get("workdir"))
prev_pending = (prev_limit or {}).get("pending") if not moved else None
if follow and not a.resume:
    # None when the label's only turn ended before the CLI saved it: the next one starts over.
    a.resume = known.get("session")
# A vendor that names the session itself tells its id in the first run; until then the label holds none.
sid = a.resume or (None if vendor.ASSIGNS_SESSION else str(uuid.uuid4()))
if a.resume and not os.path.exists(vendor.session_path(left or workdir, sid) or ""):
    if mine:
        os.remove(mine)
    # Refused before anything of the session that the label has is touched.
    sys.exit("wrapper: %s has no session %s for %s" % (a.vendor, sid, left or workdir))
holding = True
if moved and os.path.exists(limit_file):
    os.remove(limit_file)
# For an end without end(), such as a crash; registered first, so it runs last.
atexit.register(tell_end, 1)
# Such a vendor also picks the file's place, so the run keeps a link to it under one fixed name.
session = os.path.join(run_dir, "session.jsonl") if vendor.ASSIGNS_SESSION else vendor.session_path(workdir, sid)
# What acp.py saved of the run that this one is a copy of; its session is the copy, where the vendor made that already.
fork = known.get("fork") if follow else None
os.environ.pop("FH_FORKED", None)
if fork:
    os.environ["FH_FORKED"] = fork["at"]
# The label's sessions before this one, oldest first: the cost and the token totals count them too.
earlier = [s for s in known.get("earlier", []) + [known.get("session")] if s and s != sid]
settings = dict({k: getattr(a, k) for k in spawn.SETTINGS}, sandbox_rules=sandbox_rules, hide_rules=hide_rules)
# The session the label goes on with: the last one that the CLI saved.
saved_sid = a.resume


def save_label():
    # Whole or not at all: a message to the label reads it at any time.
    with open(label_file + ".tmp", "w") as f:
        json.dump({"vendor": a.vendor, "session": saved_sid, "earlier": earlier,
                   "workdir": workdir, "fork": fork,
                   "settings": dict(settings, instructions=a.instructions)}, f)
    os.replace(label_file + ".tmp", label_file)


def link():
    """Point the run's fixed session path at the file of the session a vendor named, once there is one."""
    real = vendor.session_path(workdir, sid)
    if os.path.islink(session) and os.path.realpath(session) != real:
        os.remove(session)
    if real and not os.path.lexists(session):
        os.symlink(real, session)


log, events = (open(os.path.join(run_dir, f), "a") for f in ("log.txt", "events.jsonl"))
if events.tell():
    # A crash can leave half a line.
    events.write("\n")
n_run = len([f for f in os.listdir(run_dir) if f.startswith("out-")])


# In a reply it could clear the terminal or set the clipboard.
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def note(msg):
    line = "%s %s" % (time.strftime("%H:%M:%S"), msg)
    print(CONTROL.sub("", line), flush=True)
    log.write(line + "\n")
    log.flush()


def limit_exit(hit, pending=None):
    """Record a structured usage-limit failure and exit 3 so the caller or `bitless resume` can recover."""
    reset_at = hit.get("reset_at")
    msg = limits.describe(vendor.NAME, hit.get("reply"), reset_at)
    note(msg)
    if not a.acp:
        print("after the reset: bitless resume --session %s" % a.label, flush=True)
    record = {"pid": os.getpid(), "vendor": a.vendor, "message": msg, "reply": str(hit.get("reply") or ""),
              "reset_at": reset_at.isoformat() if reset_at else None, "pending": pending}
    with open(limit_file + ".tmp", "w") as f:
        json.dump(record, f)
    os.replace(limit_file + ".tmp", limit_file)
    log.close()
    end(3)


def text_of(files):
    return "\n\n".join(json.load(open(f))["text"] for f in files)


def drop(path, why):
    global last, lost
    text, last, lost = text_of([path]), "1", lost or path == mine
    note("dropped an unread message of %d bytes (%s): %s" % (len(text.encode()), why, text[:200]))
    os.remove(path)


if vendor.ASSIGNS_SESSION:
    link()
if moved:
    # What waits under any rules was for the session before: gone before the label is this run's.
    for path in unread(any_rules=True):
        if path != mine:
            drop(path, "it was for another session")
    if os.path.exists(os.path.join(run_dir, "sub")):
        # The runs that the session before started are not this one's to send messages to.
        os.rename(os.path.join(run_dir, "sub"), os.path.join(run_dir, "sub-%d" % time.time()))
if left:
    # The client may delete the folder left behind: the shell must not stand in it, and what a vendor keeps by folder goes along.
    shelld.stop(shell_dir, SHELL_STALL_S)
    if hasattr(vendor, "move"):
        vendor.move(earlier + ([a.resume] if a.resume else []), left, workdir)
    note("moved from %s to %s" % (left, workdir))
# The label is this run's from here on, also when it ends before the CLI saved a session.
save_label()
if task is not None and not mine:
    # Before the version check, and with the time of the start: a message sent to the run meanwhile comes after the task.
    mine = spawn.post(inbox, task, at=started)
if not follow or had != [sandbox_rules, hide_rules]:
    # A shell still up from the label's last run has that run's folder and limits.
    shelld.stop(shell_dir, SHELL_STALL_S)
# The shell outlives a session, so its ctx reads the current session's path from this file.
pointer = os.path.join(ctx_dir, "session")
open(pointer, "w").write(session)
if not a.skip_version_check:
    sys.path.insert(0, os.path.join(ROOT, "check"))
    import roundtrip
    import versioncheck
    try:
        versioncheck.use_passed(a.vendor) if a.no_check_wait else versioncheck.ensure(a.vendor, max_wait)
    except roundtrip.Limit as exc:
        limit_exit(exc.args[0], prev_pending)
# Kept until here, so a run that ends in its version check leaves what waits in it to the next one.
if os.path.exists(limit_file):
    os.remove(limit_file)
restart_flag, paused_file = os.path.join(ctx_dir, "restart"), os.path.join(ctx_dir, "paused.json")
# A restart an earlier job left unfinished names a call that is long over.
for stale in (restart_flag, paused_file):
    if os.path.exists(stale):
        os.remove(stale)
# view writes scaled images beside its queue, so the queue has a folder the sandbox can open to the shell.
view_queue = os.path.join(run_dir, "view", "queue")
spawn_queue = os.path.join(run_dir, "spawn")
os.makedirs(os.path.dirname(view_queue), exist_ok=True)
if hasattr(vendor, "view_fit"):
    # On every start: a resume can bring another model.
    open(view_queue + "-fit", "w").write(vendor.view_fit(a.model))
server_env = {"FH_TRANSCRIPT": session, "CTX_DIR": ctx_dir, "FH_VIEW_QUEUE": view_queue, "FH_SHELL_DIR": shell_dir,
              "FH_START": "%d" % time.time(), "FH_VENDOR": a.vendor}
if fork:
    server_env["FH_FORKED"] = fork["at"]
if not a.no_ctx:
    server_env["FH_CTX"] = "1"
if a.limit:
    server_env["FH_LIMIT"] = str(a.limit)
if a.acp:
    server_env["FH_DESCRIBE"] = "1"
# The profile may hide the session file: the bash server copies it here, where the shell can read but not write.
session_copy = os.path.join(run_dir, "session-copy.jsonl")
if confined and not a.no_ctx:
    server_env["FH_SESSION_COPY"] = session_copy

sandbox_file = os.path.join(run_dir, "sandbox.sb")
runs = state.RUNS
# Resolving a path inside the run stats the runs folder and each folder down to the run's own.
ancestors = [runs] + [os.path.join(runs, *a.label.split("/")[:i + 1]) for i in range(a.label.count("/") + 1)]
# Of its run dir the shell reaches only these; configs, sandbox.sb, transcripts and sub/ are read again outside it.
run_rules = [
    '(deny file-read* file-read-data file-write* (subpath "%s"))' % runs,
    "(allow file-read-metadata %s)" % " ".join('(literal "%s")' % d for d in ancestors),
    "(allow file-read* file-read-data file-write* %s)" % " ".join(
        '(subpath "%s")' % d for d in (ctx_dir, shell_dir, os.path.join(run_dir, "tmp"),
                                      os.path.join(run_dir, "cli-tmp"), os.path.join(run_dir, "cmd"),
                                      os.path.join(run_dir, "mcp-files"), os.path.dirname(view_queue), spawn_queue)),
    # A long run dir puts the shell's socket in /tmp: another run's must not be replaced, and a bench's rules may hide it.
    '(deny file-write* (path-regex #"/fh-shell-"))',
    '(allow file-read* file-read-data file-write* (literal "%s"))' % os.path.realpath(shelld.sock_path(shell_dir)),
    # A fork's first message names the outputs of the run it was made from.
    *(['(allow file-read* file-read-data (subpath "%s"))' % fork["out"]] if fork else []),
    # The link to the session file tells ctx which session it is in; the target stays as hidden as the profile has it.
    '(allow file-read* file-read-data (literal "%s") (literal "%s") (literal "%s"))' % (
        os.path.join(run_dir, "session.jsonl"), session_copy, mcp_file),
    # The bash server and the wrapper write in these outside the sandbox, so a link there would lead them anywhere.
    "(deny file-write* (require-all (vnode-type SYMLINK) (require-any %s)))" % " ".join(
        '(subpath "%s")' % d for d in (ctx_dir, shell_dir, os.path.dirname(view_queue), spawn_queue)),
    # A run's shell takes commands from anyone who can connect to its socket.
    '(deny network-outbound (remote unix-socket (subpath "%s")) (remote unix-socket (path-regex #"/fh-shell-")))' % runs,
    ""]
if hide_rules is not None:
    open(sandbox_file, "w").write("\n".join(["(version 1)", "(allow default)", hide_rules] + run_rules))
if sandbox_rules is not None:
    # The last matching rule wins, but a rule naming file-read-data beats a file-read* one, so both are named.
    # Docker's socket would start containers with full network access.
    open(sandbox_file, "w").write("\n".join([
        "(version 1)", "(allow default)", "(deny network*)",
        '(allow network-bind network-inbound (local ip "localhost:*"))',
        '(allow network-outbound (remote ip "localhost:*"))',
        "(allow network* (local unix-socket) (remote unix-socket))",
        '(deny network-outbound (remote unix-socket (path-regex #"docker")))',
        sandbox_rules] + run_rules))


# Whether the shell ends with the run.
own_shell = watched = False
# Held while the shell is started, and from its stop on.
shell_lock = threading.Lock()
# Between two looks at whether the shell is up.
SHELL_LOOK_S = 1


def as_shell(script, *args):
    """The command and the environment of one of bitless's scripts where the shell runs: under its profile."""
    env = dict(os.environ)
    cmd = [state.PYTHON, "-I", os.path.join(HERE, script)] + list(args)
    if sandbox_rules is not None:
        env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "PATH", "LANG", "SHELL", "FH_STATE") + spawn.shared("ENV")
               if k in os.environ}
        env.update(TMPDIR=os.path.join(run_dir, "tmp"), XDG_CONFIG_HOME=os.path.join(run_dir, "tmp"),
                   GIT_CONFIG_GLOBAL="/dev/null", FH_SHELL_CLEAN="1")
        os.makedirs(env["TMPDIR"], exist_ok=True)
    if confined:
        cmd = ["/usr/bin/sandbox-exec", "-f", sandbox_file] + cmd
    # Without a folder `ctx` refuses.
    env.update(CTX_DIR="" if a.no_ctx else ctx_dir, FH_PATH_PREPEND=os.path.join(HERE, "bin"), FH_VIEW_QUEUE=view_queue,
               FH_WORKDIR=workdir, FH_MCP_SAVE=os.path.join(run_dir, "mcp-files"), FH_OUT_DIR=run_dir,
               FH_SPAWN_QUEUE=spawn_queue, FH_VENDOR=a.vendor, FH_MCP_FILE=mcp_file,
               FH_SESSION_COPY=server_env.get("FH_SESSION_COPY", ""), FH_SHELL_SEQ=str(fork["seq"] if fork else 0),
               **getattr(vendor, "SHELL_ENV", {}))
    return cmd, env


def start_shell():
    """Start the shell daemon unless it is up, and see that it stays up; without a run it exits after an idle hour."""
    global own_shell, watched
    with shell_lock:
        # One that is up is told of the run: since the stop of the one before it takes no command.
        if not shell(SHELL_STALL_S, begin=True):
            own_shell = not a.acp
            launch_shell()
    if not watched:
        watched = True
        threading.Thread(target=watch_shell, daemon=True).start()


def watch_shell():
    """Start the shell again when it was killed, or when its socket is gone, such as with a folder that was removed."""
    while True:
        time.sleep(SHELL_LOOK_S)
        with shell_lock:
            try:
                shelld.request(shell_dir, {"keepalive": True}, 1)
            except (ConnectionRefusedError, FileNotFoundError) as exc:
                note("the shell is gone (%s)" % exc.strerror)
                with contextlib.suppress(OSError):
                    launch_shell()
            except (OSError, ValueError):
                pass


def launch_shell():
    os.makedirs(shell_dir, exist_ok=True)
    cmd, shell_env = as_shell("shelld.py", "serve", shell_dir, workdir)
    daemon = subprocess.Popen(cmd, env=shell_env, stdin=subprocess.DEVNULL,
                              stdout=open(os.path.join(shell_dir, "shelld.log"), "a"),
                              stderr=subprocess.STDOUT, start_new_session=True)
    until = time.time() + SHELL_STALL_S
    while not shelld.is_up(shell_dir) and daemon.poll() is None and time.time() < until:
        time.sleep(0.05)
    note("shell started in %s" % shell_dir)


def shell(seconds=5, **request):
    try:
        return shelld.request(shell_dir, request, seconds)
    except (OSError, ValueError):
        return {}


def stop_shell():
    """End the shell, or only its commands when it stays for an ACP session's next prompt."""
    shell_lock.acquire()
    if own_shell:
        shelld.stop(shell_dir)
        if not log.closed:
            note("shell stopped")
    until = time.time() + 2
    while (shell(interrupt=True).get("interrupted") or shell(jobs=True).get("running")) and time.time() < until:
        time.sleep(0.05)


# Restarts inside this job keep the shell; a later --resume of the label starts a fresh one.
atexit.register(stop_shell)
broker = spawn.Broker(spawn_queue, a.label, run_dir, workdir, a.vendor, dict(settings, max_limit_wait=a.max_limit_wait,
                                                                               no_check_wait=a.no_check_wait))
broker.start()
# Registered between the two, so the vendor's CLI stops first (no new calls) and the shell last.
atexit.register(broker.stop)


images = (" `image \"<prompt>\" --out <file>` makes a picture, or edits those given with `--ref <file>`."
          if sandbox_rules is None and image.maker(a.vendor) else "")
prompt, editing = (open(os.path.join(HERE, "prompts", f)).read() for f in ("base.md", "ctx.md"))
prompt = prompt.replace("{image}", images).replace("{ctx}", "" if a.no_ctx else editing + "\n")
if a.instructions:
    prompt += "\n" + a.instructions.strip() + "\n"

run_facts = types.SimpleNamespace(
    model=a.model, effort=a.effort, no_ctx=a.no_ctx, confined=confined, workdir=workdir, run_dir=run_dir, ctx_dir=ctx_dir,
    sid=sid, session=session, fork=(fork.get("session") or fork["file"]) if fork and not a.resume else None,
    server_env=server_env, prompt=prompt)


def sessions():
    """The files of the label's sessions, the current one last."""
    paths = [vendor.session_path(workdir, s) for s in earlier]
    return [p for p in paths if p and os.path.exists(p)] + [session]


block = None
# A vendor that keeps only its system prompt and a summary past a compaction gets the block there, on resumes too.
in_prompt = getattr(vendor, "CONTEXT_IN_PROMPT", False)
if (not (a.resume or run_facts.fork) or in_prompt) and not a.no_context:
    import context
    sources = dict(getattr(vendor, "CONTEXT", {}))
    if a.profile:
        # A profile's instructions take the place of the person's own; Codex sends those itself, so there both go in.
        sources["own"] = True
    context_file = os.path.join(run_dir, "context.txt")
    if confined and a.resume and os.path.exists(context_file):
        block = open(context_file).read()
    else:
        # A started or resumed run's folder may hold files a sandboxed shell wrote: only the profile's part goes in.
        folder = not (confined and (a.inherit is not None and not a.acp or a.resume))
        if folder and confined:
            # Read where the shell runs: the folder's files can name what the rules hide, and its MCP servers would be
            # asked from here with this process's environment.
            cmd, env = as_shell("context.py", "--folder", workdir)
            got = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
            folder = got.returncode == 0 and json.loads(got.stdout)
            if not folder:
                note("the folder's instructions, skills and MCP servers are left out: %s" % got.stderr.strip()[-300:])
        block = context.block(workdir, a.profile, folder=folder, **sources)
        open(context_file, "w").write(block)
    note("context block: %d chars%s" % (len(block), " in the prompt" if in_prompt else ""))
    if in_prompt:
        run_facts.prompt += "\n" + block.rstrip("\n") + "\n"
vendor.setup(run_facts)
server_env["FH_EARLIER"] = os.pathsep.join(sessions()[:-1])
# The vendor's process, its output lines, the module's talk with it and the file of its error output.
proc = lines = live = errors = None


def stop_vendor(why):
    if proc and proc.poll() is None:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
                proc.wait(timeout=5)
                break
            except (OSError, subprocess.TimeoutExpired):
                pass
        note("%s stopped %s" % (a.vendor, why))


def close_cli(seconds=10):
    """End a CLI that has nothing to do: it leaves once its input is closed."""
    global proc
    if proc:
        if proc.stdin:
            proc.stdin.close()
        try:
            proc.wait(seconds)
        except subprocess.TimeoutExpired:
            stop_vendor("at its end")
    proc = None


def leave_cli():
    # The commands first: one that was left running would go on while the CLI and the runs it started end.
    shell(interrupt=True)
    if live:
        close_cli(2)
    stop_vendor("with the wrapper")


# The vendor's CLI runs in its own session, so a signal to the wrapper does not reach it; registered after the shell's
# stop, so it runs first.
atexit.register(leave_cli)


def learn(out):
    """Take the session id once the vendor has named the session, and link and save the session once its file exists."""
    global sid, saved_sid
    if vendor.ASSIGNS_SESSION and not sid:
        sid = run_facts.sid = live.sid if live else vendor.started(out)
        if sid:
            note("session %s" % sid)
    if vendor.ASSIGNS_SESSION and sid and not os.path.lexists(session):
        link()
    if saved_sid != sid and os.path.exists(session):
        saved_sid = sid
        save_label()


# The commands the model waits for, by the call's id; the messages the CLI was given and has not read, by the id it got;
# pieces of text not yet in events.jsonl; the turn's text so far; when the model last got a result.
calls, sent, pieces, spoken = {}, {}, [], []
looked = flushed = 0
# When a reply ended with a message unread; when the CLI was last asked to read one now.
over, hurried = None, 0
restarts = 0
# The model's context window. A CLI that has just started may not have named it yet.
window = vendor.window(a.model) if hasattr(vendor, "window") else None
# What the model is to be told of the machine and has not read.
alarm = None
CHUNK = {"text": "agent_message_chunk", "thought": "agent_thought_chunk"}
# The end of a command's result: the status and the footer from the bash server, then a line in brackets for each picture,
# which every CLI words in its own way.
STATUS = re.compile(r"\n\[(?:exit code (\d+)|([^\n]*))\]\n\[bitless\][^\n]*(?:\n\[[^\n]*\])*\Z")


def emit(*updates):
    """Add ACP session updates to events.jsonl, after the pieces of text gathered before them."""
    global flushed
    rows = [{"sessionUpdate": pieces[0][0], "messageId": pieces[0][1],
             "content": {"type": "text", "text": "".join(p[2] for p in pieces)}}] if pieces else []
    del pieces[:]
    events.write("".join(json.dumps(row) + "\n" for row in rows + list(updates)))
    events.flush()
    flushed = time.time()


def waiting():
    """The messages that the CLI was not given. One that it could not take is dropped: kept, it would block the others."""
    given, found = {f for m in sent.values() for f in m["files"]}, []
    for path in unread():
        if path not in given and too_long(text_of([path])):
            drop(path, "%s takes %d bytes" % (a.vendor, vendor.SEED_MAX))
        elif path not in given:
            found.append(path)
    return found


def watch():
    """Look at the machine while the run goes on, and raise the alarm once for each overload by the run's processes."""
    global alarm
    before, told = set(), set()
    while True:
        time.sleep(WATCH_S)
        state = shell(machine=True, others=broker.pids()).get("machine")
        causes = machine.causes(state)
        # Two looks in a row: a moment's peak is none.
        fresh = (causes & before) - told
        if fresh:
            told |= fresh
            alarm = machine.alert(state)
            note("the run's processes overload the machine: %s" % machine.summary(state))
        elif not causes:
            alarm = None
        before = causes
        told -= machine.eased(state) if state else set()


def pending():
    """The alarm, unless the CLI was given it."""
    return None if any(m["alarm"] for m in sent.values()) else alarm


def show_alarm(text):
    """Shown as a call, like the end of a command: it is why the model changes course."""
    global alarm
    alarm = None
    emit({"sessionUpdate": "tool_call", "toolCallId": str(uuid.uuid4()), "title": "The machine is overloaded", "kind": "other",
          "status": "completed", "content": [{"type": "content", "content": {"type": "text", "text": text}}]})


def too_long(message):
    return vendor.SEED_MAX and len(message.encode()) > vendor.SEED_MAX


def read(mid):
    """The model has read a message, so its files leave the inbox."""
    message = sent.pop(mid, None)
    for path in message["files"] if message else ():
        text = text_of([path])
        emit(chunk(READ, spawn.message_id(path), text))
        os.remove(path)
        if message["late"]:
            note("message read: %s" % " ".join(text.split())[:100])
    if message and message["alarm"]:
        show_alarm(message["alarm"])


def held_back(command):
    """The result of the command that asked for a restart: the CLI, stopped at it, reports an error or nothing."""
    if command is None or not os.path.exists(paused_file):
        return None
    paused = json.load(open(paused_file))
    # A CLI may cut a long command short in what it reports.
    return paused["result"] if paused["command"].startswith(command.rstrip("\u2026")) else None


def show_result(call, text):
    m = STATUS.search(text)
    code, status = m.groups() if m else (None, None)
    shown = text[:m.start()] + ("\n[%s]" % status if status else "") if m else text
    fine = code == "0" or str(status).startswith("still running")
    emit({"sessionUpdate": "tool_call_update", "toolCallId": call, "status": "completed" if fine else "failed",
          "content": [{"type": "content", "content": {"type": "text", "text": shown}}],
          "rawOutput": dict({"stdout": shown}, **({"exitCode": int(code)} if code else {}))})


def show_usage(used=None):
    """The context size, or `used` in its place, and the cost so far."""
    global window
    totals = vendor.usage(session, sessions()[:-1])
    window = a.limit or getattr(live, "window", None) or window
    cost = totals and re.search(r"\$([\d.]+)", totals[1])
    if totals and window:
        emit(dict({"sessionUpdate": "usage_update", "used": used or totals[0], "size": window},
                  **({"cost": {"amount": float(cost.group(1)), "currency": "USD"}} if cost else {})))


def take(kind, *said):
    """Act on one thing the CLI's output says (see claude.Live.read); True when the reply has ended."""
    global looked, over
    if kind in CHUNK:
        if pieces and pieces[0][:2] != (CHUNK[kind], said[0]):
            emit()
        pieces.append((CHUNK[kind],) + said)
        if kind == "text":
            spoken.append(said[1])
    elif kind == "call":
        command, does = str(said[1].get("command")), str(said[1].get("description") or "")
        calls[said[0]] = command
        emit({"sessionUpdate": "tool_call", "toolCallId": said[0], "title": does or command, "kind": "execute",
              "status": "in_progress", "rawInput": dict({"command": command}, **({"description": does, "cwd": workdir} if does else {}))})
    elif kind == "result":
        command = calls.pop(said[0], None)
        looked = time.time()
        broker.seen(said[1])
        show_result(said[0], said[1] if STATUS.search(said[1]) else held_back(command) or said[1])
        show_usage()
    elif kind == "read":
        over = None
        read(said[0])
    elif kind == "unread":
        sent.pop(said[0], None)
    elif kind == "end":
        show_usage()
        if said[0]:
            # A command that started as the interrupt came goes on like one a message met.
            shell(detach=True)
        over = time.time() if sent and live.GOES_ON else None
        return not over
    return kind == "end"


def deliver():
    """Give the working CLI the messages that came in and the alarm, and see that it reads them soon: a running command returns early,
    and a thought or reply in progress is interrupted."""
    global looked, hurried
    fresh, warning, now = waiting(), pending(), time.time()
    news = fresh or warning
    # The message that started the turn is read first.
    if any(not m["late"] for m in sent.values()):
        return
    if not live:
        # No way in: once the model has the result of a command still running, the CLI is stopped, then resumed with them.
        if news and shell(detach=True).get("running"):
            looked = now
        elif news and now - looked > 1:
            stop_vendor("for a message")
        return
    if news:
        mid = str(uuid.uuid4())
        sent[mid] = {"files": fresh, "late": now, "alarm": warning}
        live.say("\n\n".join([text_of(fresh)] * bool(fresh) + [warning] * bool(warning)), mid)
    elif any(now - m["late"] > 0.15 for m in sent.values()) and lines.empty() and now - hurried > 0.5:
        if not shell(detach=True).get("running") and not calls:
            hurried = now
            live.hurry(next(iter(sent)))


def pump(stream, into):
    for line in stream:
        into.put(line)
    into.put(None)


def send(message):
    try:
        proc.stdin.write((json.dumps(message) + "\n").encode())
        proc.stdin.flush()
    except OSError:
        # It has exited, and the end of its output says so.
        pass


def open_cli(resume, message):
    global proc, lines, live, errors
    errors = os.path.join(run_dir, "err-%d.txt" % (n_run - 1))
    argv, env = vendor.command(run_facts, message, resume)
    keeps_input = hasattr(vendor, "Live")
    proc = subprocess.Popen(argv, cwd=run_dir if getattr(vendor, "OWN_FOLDER", False) else workdir, env=env,
                            stdin=subprocess.PIPE if keeps_input else subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=open(errors, "w"), start_new_session=True)
    lines = queue.Queue()
    threading.Thread(target=pump, args=(proc.stdout, lines), daemon=True).start()
    live = vendor.Live(run_facts, send, resume) if keeps_input else None


def turn(resume, message, files=()):
    """One message and the CLI's work to the end of its reply; the CLI stays up for the next one if it can."""
    global n_run, proc, over, hurried, sid
    start_shell()
    n, n_run = n_run, n_run + 1
    out = open(os.path.join(run_dir, "out-%d.jsonl" % n), "wb")
    t0 = time.time()
    calls.clear()
    sent.clear()
    del spoken[:]
    over, hurried = None, 0
    if proc and proc.poll() is not None:
        close_cli()
    # Never an id it was given before: Claude Code says nothing to one that it has.
    mid = str(uuid.uuid4())
    before_user = vendor.user_turns(session) if os.path.exists(session) else 0
    if not proc:
        if vendor.ASSIGNS_SESSION and not resume:
            # One that a CLI named and never saved is none.
            sid = run_facts.sid = None
        open_cli(resume, message)
    sent[mid] = {"files": files, "late": 0, "alarm": None}
    if live:
        live.begin(message, mid)
    reader = live.read if live else vendor.read
    line, ended = "", False

    def saved():
        """Without a way in, the CLI has read the message once its session persists a new user turn."""
        if not live and os.path.exists(session) and vendor.user_turns(session) > before_user:
            read(mid)

    def hear():
        """Take the CLI's next line, if one comes; whether the turn is over."""
        nonlocal line
        try:
            line = lines.get(timeout=0.1)
        except queue.Empty:
            line = ""
            return bool(over and time.time() - over > 10)
        try:
            event = json.loads(line or "{}")
        except ValueError:
            event = {}
        event = event if isinstance(event, dict) else {}
        said = list(reader(event))
        # A long result, as one with a picture, is in the vendor's session and in events.jsonl.
        long = len(line or "") > LONG_LINE and any(kind == "result" for kind, *_ in said)
        if line and not long and not (live and live.partial(event)):
            out.write(line)
            out.flush()
        return any([take(*each) for each in said])

    try:
        while line is not None and not ended:
            learn(out.name)
            saved()
            if pieces and time.time() - flushed > 0.1:
                emit()
            if os.path.exists(paused_file):
                # The bash server holds the call's result back: the model gets it in the next session's first message.
                stop_vendor("for the restart")
            else:
                deliver()
            ended = hear()
    except SystemExit:
        # A stop. The running command ends first, so that the model has what it had printed; then the model, whose
        # session keeps the reply it was writing.
        until = time.time() + 2
        if shell(interrupt=True).get("interrupted"):
            while calls and line is not None and time.time() < until:
                hear()
        if live:
            live.interrupt()
            until = time.time() + 2
            while line is not None and not (hear() or over) and time.time() < until:
                pass
        raise
    finally:
        learn(out.name)
        saved()
        # The last text goes out also when no command is left.
        emit()
        for call, command in calls.items():
            text = held_back(command)
            if text:
                show_result(call, text)
            else:
                emit({"sessionUpdate": "tool_call_update", "toolCallId": call, "status": "failed"})
    code = None
    if line is None:
        code = proc.wait()
        proc = None
    elif sent:
        # It may still go on with a message it was given, and the next turn gives it that one again.
        stop_vendor("with a message unread")
        proc = None
    learn(out.name)
    out.close()
    sent.clear()
    result = vendor.result(out.name, session, a.model)
    if line is None and not (result["reply"] or set(waiting()) - set(files) or pending() or os.path.exists(paused_file)):
        how = "killed by signal %d" % -code if code < 0 else "exit code %d" % code
        result["reply"] = "%s ended without a reply (%s): %s" % (
            a.vendor, how, open(errors, errors="replace").read()[-600:].strip())
    note("run %d: %.1fs, turns %s, is_error %s, stop %s" % (n, time.time() - t0, result["turns"], result["error"],
                                                          result["stop"]))
    return result


def tell(text):
    """A line of bitless's own, or a reply that did not come in pieces, in the conversation an ACP client shows."""
    # Trailing newline so streaming clients that flush only complete lines display single-line notices at once.
    body = str(text)
    emit(chunk("agent_message_chunk", str(uuid.uuid4()), body if body.endswith("\n") else body + "\n"))


def reply_to(resume, message, files=(), seed=False):
    """turn(), waiting out a usage limit only when its reset fits --max-limit-wait; otherwise record limit.json and exit 3."""
    windows, turns = 0, vendor.turns(session)
    while True:
        before_user = vendor.user_turns(session) if os.path.exists(session) else 0
        result = turn(resume, message, files)
        # A restart asked for before the limit goes first: the new session meets the limit again.
        if not (result["limit"] and not os.path.exists(paused_file)):
            return result
        close_cli()
        now = vendor.turns(session)
        windows = 1 if now > turns else windows + 1
        turns = now
        persisted = os.path.exists(session) and vendor.user_turns(session) > before_user
        still_unread = [f for f in files if os.path.exists(f)]
        pending = None if persisted or still_unread else {
            "kind": "seed" if seed else "message",
            "text": message,
            "resume": resume,
        }
        if windows > limits.MAX_WINDOWS or not limits.can_wait(result["reset_at"], max_wait):
            limit_exit(result, pending)
        t0 = time.time()
        limits.wait(str(result["reply"]), lambda said: (note(said), tell("[bitless] " + said)), result["reset_at"])
        # The status line's minutes leave out the wait.
        server_env["FH_START"] = "%d" % (int(server_env["FH_START"]) + time.time() - t0)
        if persisted:
            # A resume needs a message; the task and the work so far are in the session.
            resume, message, files, seed = True, "continue", (), False
        else:
            files = still_unread


def new_session():
    """Leave the session as the vendor wrote it and point the run at a new one, which the next turn starts."""
    global sid, session
    run_facts.fork = None
    earlier.extend([sid] * bool(sid))
    server_env["FH_EARLIER"] = os.pathsep.join(sessions()[:-1])
    if vendor.ASSIGNS_SESSION:
        sid = None
        link()
    else:
        sid = str(uuid.uuid4())
        session = server_env["FH_TRANSCRIPT"] = vendor.session_path(workdir, sid)
        open(pointer, "w").write(session)
    run_facts.sid, run_facts.session = sid, session
    note("session %s" % (sid or "named by %s" % a.vendor))


def converse(resume, message, files=(), seed=False):
    """reply_to(), and the new sessions started from an edited context on the way."""
    global restarts
    result = reply_to(resume, message, files, seed=seed)
    while os.path.exists(paused_file) and restarts < a.max_restarts:
        restarts += 1
        made = subprocess.run([state.PYTHON, "-I", os.path.join(HERE, "ctx.py"), "seed"], capture_output=True,
                              text=True, env=dict(os.environ, CTX_DIR=ctx_dir, CTX_SESSION=session))
        note("restart %d: %s" % (restarts, (made.stdout + made.stderr).strip()))
        for used in (restart_flag, paused_file, os.path.join(ctx_dir, "context.jsonl"),
                     os.path.join(ctx_dir, "exported.json")):
            if os.path.exists(used):
                os.remove(used)
        if made.returncode != 0:
            result = reply_to(True, "continue (the restart from your edited context failed, so the conversation goes "
                                    "on as it was; your last command ran, and its output was lost)")
            continue
        start = json.load(open(os.path.join(ctx_dir, "seed.json")))
        # An estimate, which the new session's own numbers replace within a command or two.
        show_usage(sum(row["tokens"] for row in start["rows"]))
        new_session()
        result = reply_to(False, start["text"], seed=True)
    return result


FORK_NOTE = """[bitless] You are now a copy of the run that this conversation comes from, made at {time}. That run ({label}) goes \
on with its work by itself and does not see this conversation. Answer the message below from what you know; do not go on \
with that run's task, stop its processes or change its files unless the message asks for it. A command of its that has no \
result, or that is called interrupted, canceled or aborted, may still be running there. The outputs of its commands, \
also of later ones, are in {out} (N.sh the command, N.out the output), and what it says and does is in {events}: when \
the message asks about its progress, look there first. Your own shell is a new one.

"""


def more():
    """What the model gets after its reply, as a text and the message files it came from: the messages that came in, or
    the results of the returned commands and started runs that ended since it last looked. Waits while one is going;
    None when nothing is left."""
    while True:
        files = waiting()
        while len(files) > 1 and too_long(text_of(files)):
            files.pop()
        if files:
            return text_of(files), files
        warning = pending()
        if warning:
            show_alarm(warning)
            return warning, []
        if broker.done:
            # A command that waited for the run prints its output too, and ends right after it.
            time.sleep(1)
        jobs = shell(SHELL_STALL_S, jobs=True)
        ended = jobs.get("ended") or []
        broker.seen("".join(j["output"] for j in ended))
        runs, going = broker.ended()
        if runs or ended:
            parts = [("Command %d ended: %s" % (j["seq"], j["status"]), j["output"]) for j in ended]
            parts += [("Run %s ended with exit code %d" % (label, code), shelld.truncate_middle(
                text, spawn_queue, chars=shelld.MAX_CHARS // len(runs))) for label, code, text in runs]
            parts += [("Run %s is still going" % label, "") for label in going]
            text = "\n\n".join("%s\n%s" % part for part in parts)
            # Shown as a call: it is why the model goes on, and bb joins two replies without one between them.
            emit({"sessionUpdate": "tool_call", "toolCallId": str(uuid.uuid4()), "title": parts[0][0], "kind": "other",
                  "status": "completed", "content": [{"type": "content", "content": {"type": "text", "text": text}}]})
            return "[bitless] " + text, []
        if not going and not jobs.get("running"):
            return None
        time.sleep(0.2)


threading.Thread(target=watch, daemon=True).start()
threading.Thread(target=state.tidy, daemon=True).start()
note("session %s (%s, %s)" % (sid or "named by %s" % a.vendor,
                             "no ctx" if a.no_ctx else "ctx",
                             a.model or "%s's default model" % a.vendor))
result, files = None, []
if prev_pending:
    if prev_pending.get("kind") == "seed":
        new_session()
        result = converse(False, prev_pending["text"], seed=True)
    else:
        result = converse(bool(prev_pending.get("resume")) and os.path.exists(session), prev_pending["text"])
    if result["reply"] and str(result["reply"]).strip() not in "".join(spoken):
        tell(result["reply"])
elif recover and not waiting():
    result = converse(os.path.exists(session), "continue")
    if result["reply"] and str(result["reply"]).strip() not in "".join(spoken):
        tell(result["reply"])
# A CLI that failed before it read a message would do so again.
while not any(map(os.path.exists, files)):
    given = more()
    if not given:
        break
    if result and result["reply"]:
        note("reply, and the run goes on: %s" % result["reply"])
    message, files = given
    resume = os.path.exists(session)
    if run_facts.fork and not resume:
        message = FORK_NOTE.format(**fork) + message
    elif block and not in_prompt and not resume:
        message = block + message
    result = converse(resume, message, files)
    if result["reply"] and str(result["reply"]).strip() not in "".join(spoken):
        tell(result["reply"])
close_cli()
if not result:
    # The run that had the label before read the messages, or they were dropped.
    if last != "0":
        note("nothing is left to do; the run that had the message ended with exit code %s" % last)
    end(int(last))
restart_pending = os.path.exists(paused_file)
note("final: %s" % result["reply"])
note("cost: %s" % vendor.cost([os.path.join(run_dir, f) for f in os.listdir(run_dir) if f.startswith("out-")],
                              sessions()))
if restart_pending:
    note("stopped at --max-restarts %d with a restart pending" % a.max_restarts)
end(1 if lost or restart_pending or not result["ended"] or result["error"] else 0)
