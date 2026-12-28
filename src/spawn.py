#!/usr/bin/env python3
"""`bitless run --session LABEL --dir DIR TASK [--model M] [--vendor V]` inside a run: another run of this framework,
launched by the wrapper's broker outside the shell's sandbox with the run's own settings, on the run's vendor unless
named. `bitless send --session LABEL TEXT` goes to a run started before: into its work, or as its next turn once it has
ended.

The client puts a request in $FH_SPAWN_QUEUE by atomic rename, prints the run's output as it grows and exits with its
exit code. The broker (a thread of wrapper.py) launches wrapper.py for each request as <label>/sub/<given label>,
hands it the parent's settings on a pipe whose EOF stops it, and records each run in children.jsonl.
Queue files: <pid>.up from bin/bitless until the client has asked; <id>.req from the client; <id>.out and <id>.exit from
the broker.
"""
import argparse
import contextlib
import importlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import state  # noqa: E402

LABEL = re.compile(r"[A-Za-z0-9_-]+")
# A model name never starts with a dash, so the vendor's CLI cannot read it as a flag.
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\[\]-]*")
# One module per vendor. A copy made with the tar of macOS has a ._claude.py beside each.
VENDORS = sorted(f[:-3] for f in os.listdir(os.path.join(HERE, "vendors")) if f.endswith(".py") and f[0] != ".")
# Why --sandbox and --hide are refused, where they are.
NO_RULES = None if sys.platform == "darwin" else (
    "bitless: --sandbox and --hide need the sandbox-exec of macOS; on Linux run bitless in a container or as a user of "
    "its own")
# What a run hands on to the runs it starts, and takes up again when its label gets another message.
SETTINGS = ("model", "effort", "limit", "max_restarts", "no_context", "no_ctx", "profile")
POLL_S = 0.2
STOP_S = 20
# How long a run stays open for a client that has not asked yet.
START_S = 60
# The broker keeps the end of a longer output, and knows one that the model has seen by its last characters.
KEEP_BYTES, TAIL_CHARS = 1 << 22, 200


def modules():
    """The vendors' modules."""
    # They read it as they load.
    os.environ.setdefault("FH_VENDOR", VENDORS[0])
    return [importlib.import_module("vendors." + v) for v in VENDORS]


def shared(name, *args):
    """What the vendors' modules together have under a name, called with the arguments where it is a function."""
    found = [getattr(m, name) for m in modules() if hasattr(m, name)]
    return tuple(x for f in found for x in (f(*args) if callable(f) else f))


def post(inbox, text, limits=None, at=None):
    """Put a message in a run's inbox, where it stays until the model has read it; returns the file. Its name holds the
    time, which is its place among the others, and the message's id. Only a run with the same sandbox and hide rules
    takes one that has `limits`."""
    os.makedirs(inbox, exist_ok=True)
    path = os.path.join(inbox, "%d_%s.json" % (at or time.time_ns(), uuid.uuid4()))
    with open(path + ".tmp", "w") as f:
        # Text that is no UTF-8 would fail every run that takes it.
        json.dump({"text": text.encode("utf-8", "replace").decode(), "limits": limits}, f)
    os.rename(path + ".tmp", path)
    return path


def message_id(path):
    return os.path.basename(path)[:-len(".json")].partition("_")[2]


def posted(path):
    """When a message was put in the inbox, in nanoseconds."""
    return int(os.path.basename(path).partition("_")[0])


def client(argv):
    ap = argparse.ArgumentParser(prog="bitless", description="run starts another run of this framework, send writes to "
                                 "one you started, working or ended; `bitless models [--vendor V]` lists the models a "
                                 "vendor offers now")
    ap.add_argument("command", choices=("run", "send"))
    ap.add_argument("message", nargs="?", metavar="text", help="the task, or what to tell the run")
    ap.add_argument("--file", type=argparse.FileType("r"), help="a file with the text, - for stdin")
    ap.add_argument("--session", dest="label", required=True, metavar="NAME", help="your name for the run")
    ap.add_argument("--dir", help="run: your folder or one inside it (default: this one)")
    ap.add_argument("--vendor", choices=VENDORS, help="run: default yours")
    ap.add_argument("--model", help="run: default yours, or on another vendor that one's own default")
    a = ap.parse_intermixed_args(argv)
    if (a.message is None) == (a.file is None):
        ap.error("give the text once, as an argument or with --file")
    if a.command == "send" and (a.dir or a.vendor or a.model):
        ap.error("a run keeps its folder, vendor and model")
    message = a.file.read() if a.file else a.message
    queue = os.environ.get("FH_SPAWN_QUEUE")
    if not queue:
        sys.exit("bitless: not inside a run (FH_SPAWN_QUEUE is not set)")
    rid = uuid.uuid4().hex
    tmp = os.path.join(queue, "." + rid)
    with open(tmp, "w") as f:
        json.dump({"label": a.label, "folder": os.path.abspath(a.dir or ".") if a.command == "run" else None, "message": message,
                   "model": a.model, "vendor": a.vendor}, f)
    os.rename(tmp, os.path.join(queue, rid + ".req"))
    with contextlib.suppress(OSError):
        os.unlink(os.path.join(queue, "%d.up" % os.getpid()))
    out_path, exit_path = os.path.join(queue, rid + ".out"), os.path.join(queue, rid + ".exit")
    # The bash tool's timeout interrupts this process only; the run is the broker's child and keeps going.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    signal.signal(signal.SIGHUP, signal.default_int_handler)
    out = None
    try:
        while True:
            done = os.path.exists(exit_path)
            if out is None and os.path.exists(out_path):
                out = open(out_path, "rb")
            if out is not None:
                sys.stdout.buffer.write(out.read())
                sys.stdout.buffer.flush()
            if done:
                code = open(exit_path).read().strip()
                sys.exit(int(code) if code.isdigit() else 1)
            time.sleep(POLL_S)
    except KeyboardInterrupt:
        print("\nbitless: stopped waiting; run %s keeps going and its output goes to %s" % (a.label, out_path),
              flush=True)
        sys.exit(130)


class Broker(threading.Thread):
    """Launches and reaps the runs the shell asks for; it only launches, reaps and writes its own log."""

    def __init__(self, queue, label, run_dir, workdir, vendor, settings):
        super().__init__(daemon=True)
        os.makedirs(queue, exist_ok=True)
        # Names resolve against the opened folder, so a symlink the shell puts in its place is never followed.
        self.fd = os.open(queue, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.label, self.run_dir, self.workdir, self.settings = label, run_dir, workdir, settings
        self.vendor = vendor
        self.children = {}
        # A request is taken once, also one that cannot be removed.
        self.taken = set()
        # The runs that ended and whose end the model was not told of, as (label, exit code, output).
        self.done = []
        self.lock = threading.Lock()
        self.stopping = False
        self.log = open(os.path.join(run_dir, "children.jsonl"), "a")

    def record(self, **fields):
        self.log.write(json.dumps(dict(fields, time=time.strftime("%Y-%m-%d %H:%M:%S"))) + "\n")
        self.log.flush()

    def asked(self):
        """The ids of the requests not taken yet."""
        return sorted({n[:-len(".req")] for n in os.listdir(self.fd) if n.endswith(".req")} - self.taken)

    def starting(self):
        """The clients that have yet to ask. One that takes too long is told of as a run that ended."""
        found = []
        for name in [n for n in os.listdir(self.fd) if re.fullmatch(r"[0-9]{1,9}\.up", n)]:
            try:
                os.kill(int(name[:-len(".up")]), 0)
                late = time.time() - os.stat(name, dir_fd=self.fd, follow_symlinks=False).st_mtime > START_S
            except OSError:
                # It ended, as one with wrong arguments does, or has just asked.
                late = None
            if late is False:
                found.append(name)
                continue
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=self.fd)
            if late:
                self.done.append(("(starting)", 1, "bitless: a `bitless run` or `send` of your shell has not started within "
                                  "%d s and is not waited for" % START_S))
        return found

    def claim(self, rid):
        self.taken.add(rid)
        try:
            os.unlink(rid + ".req", dir_fd=self.fd)
        except OSError:
            pass

    def run(self):
        while True:
            time.sleep(POLL_S)
            with self.lock:
                if self.stopping:
                    return
                for rid in self.asked():
                    try:
                        self.take(rid)
                    except Exception as exc:  # noqa: BLE001
                        # The shell can write anything there, and the other requests still need this thread.
                        self.refuse(rid, None, "bitless: bad request (%s)" % type(exc).__name__)
                for rid in [r for r, c in self.children.items() if c["proc"].poll() is not None]:
                    self.reap(rid)

    def read(self, name):
        """The last KEEP_BYTES of a file in the queue."""
        # Non-blocking and no symlinks: the shell could leave a fifo or a link to a file outside its sandbox.
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd), "rb") as f:
            status = os.fstat(f.fileno())
            if not stat.S_ISREG(status.st_mode):
                raise ValueError("not a regular file")
            f.seek(max(0, status.st_size - KEEP_BYTES))
            return f.read(KEEP_BYTES).decode("utf-8", "replace")

    def take(self, rid):
        try:
            req = json.loads(self.read(rid + ".req"))
        except (OSError, ValueError, RecursionError) as exc:
            req = "bitless: unreadable request (%s)" % exc
        self.claim(rid)
        if not isinstance(req, dict):
            return self.refuse(rid, None, req if isinstance(req, str) else "bitless: the request is not an object")
        label, folder, message, model = (req.get(k) for k in ("label", "folder", "message", "model"))
        vendor = req.get("vendor") or self.vendor
        # A message to a run of this label: the run's own label.json has its folder, vendor, model and effort.
        again = folder is None
        real = self.workdir if again else os.path.realpath(folder) if isinstance(folder, str) else ""
        if not isinstance(label, str) or not LABEL.fullmatch(label):
            return self.refuse(rid, label, "bitless: a name is letters, digits, _ and - only")
        if not isinstance(message, str) or not message.strip():
            return self.refuse(rid, label, "bitless: the text is empty")
        if model is not None and not (isinstance(model, str) and MODEL.fullmatch(model)):
            return self.refuse(rid, label, "bitless: %r is not a model name" % model)
        if vendor not in VENDORS:
            return self.refuse(rid, label, "bitless: %r is not a vendor (%s)" % (vendor, ", ".join(VENDORS)))
        if not (real == self.workdir or real.startswith(self.workdir + os.sep)) or not os.path.isdir(real):
            return self.refuse(rid, label, "bitless: %s is not a folder inside %s" % (folder, self.workdir))
        try:
            out = os.open(rid + ".out", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=self.fd)
        except OSError as exc:
            return self.refuse(rid, label, "bitless: cannot write the output file (%s)" % exc)
        sub = os.path.join(self.run_dir, "sub", label)
        if again and not os.path.exists(os.path.join(sub, "label.json")):
            return self.refuse(rid, label, "bitless: there is no run %s yet; `bitless run` starts one" % label, out)
        if again and (model or req.get("vendor")):
            return self.refuse(rid, label, "bitless: run %s keeps its vendor and model" % label, out)
        if again:
            vendor = json.load(open(os.path.join(sub, "label.json")))["vendor"]
        elif os.path.exists(sub):
            return self.refuse(rid, label, "bitless: the name %s is already used in this run; `bitless send` "
                               "writes to it" % label, out)
        os.makedirs(sub, exist_ok=True)
        settings = dict(self.settings, message=message,
                        effort=importlib.import_module("vendors." + vendor).effort(self.settings["effort"], model),
                        # Another vendor does not know the parent's model.
                        model=model or (self.settings["model"] if vendor == self.vendor else None))
        if again:
            settings = {k: settings[k] for k in ("message", "sandbox_rules", "hide_rules", "max_limit_wait", "no_check_wait")
                        if k in settings}
        # The wrapper resolves its folder anew, and the shell can have put a link in its place since the look above.
        settings["within"] = self.workdir
        r, w = os.pipe()
        try:
            proc = subprocess.Popen(
                [state.PYTHON, "-I", os.path.join(HERE, "wrapper.py"), "send" if again else "run",
                 "--session", "%s/sub/%s" % (self.label, label)]
                + ([] if again else ["--dir", real, "--vendor", vendor]) + ["--inherit", str(r)]
                # The parent's start checked its own vendor's CLI only.
                + (["--skip-version-check"] if vendor == self.vendor else []),
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, pass_fds=(r,), start_new_session=True)
        except OSError as exc:
            os.close(w)
            return self.refuse(rid, label, "bitless: the run did not start (%s)" % exc, out)
        finally:
            os.close(r)
        os.close(out)
        pipe = os.fdopen(w, "w")
        try:
            pipe.write(json.dumps(settings) + "\n")
            pipe.flush()
        except OSError:
            pass
        self.children[rid] = {"proc": proc, "pipe": pipe, "label": label}
        self.record(event="message", label=label, task=message, request=rid) if again else self.record(
            event="start", label=label, vendor=vendor, model=settings["model"], folder=real, task=message, request=rid)

    def refuse(self, rid, label, reason, out=None):
        try:
            if out is None:
                out = os.open(rid + ".out", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644,
                              dir_fd=self.fd)
            os.write(out, (reason + "\n").encode())
            os.close(out)
        except OSError:
            pass
        self.finish(rid, 1)
        self.record(event="refused", label=label, reason=reason, request=rid)

    def finish(self, rid, code):
        tmp = "." + rid + ".exit"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=self.fd)
            os.write(fd, b"%d\n" % code)
            os.close(fd)
            os.rename(tmp, rid + ".exit", src_dir_fd=self.fd, dst_dir_fd=self.fd)
        except OSError:
            pass

    def reap(self, rid):
        child = self.children.pop(rid)
        code = child["proc"].returncode
        code = code if code >= 0 else 128 - code
        try:
            child["pipe"].close()
        except OSError:
            pass
        self.finish(rid, code)
        try:
            output = self.read(rid + ".out")
        except (OSError, ValueError):
            output = "(its output is gone)"
        self.done.append((child["label"], code, output))
        self.record(event="end", label=child["label"], exit=code, request=rid)

    def seen(self, text):
        """The model got this result: a run whose output ends in it needs no telling. Of runs that end alike, only one
        whose start is there too."""
        with self.lock:
            met = [d for d in self.done if d[2].strip() and d[2].strip()[-TAIL_CHARS:] in text]
            if len(met) > 1:
                met = [d for d in met if d[2].strip()[:TAIL_CHARS] in text]
            self.done = [d for d in self.done if d not in met]

    def ended(self):
        """The runs whose end the model was not told of, each once, and the labels of those still going."""
        with self.lock:
            # Before the requests: a client asks first and then takes its mark away.
            going = {"(starting)" for _ in self.starting()} | {"(starting)" for _ in self.asked()}
            done, self.done = self.done, []
            return done, sorted({c["label"] for c in self.children.values()} | going)

    def pids(self):
        """The wrappers of the runs still going."""
        with self.lock:
            return [c["proc"].pid for c in self.children.values()]

    def stop(self):
        """SIGTERM to each run still going, whose wrapper then stops its vendor's CLI, its shell and its own runs; one
        asked for and not started does not start with the label's next run."""
        with self.lock:
            self.stopping = True
            for rid in self.asked():
                self.claim(rid)
                self.refuse(rid, None, "bitless: stopped by the user")
            for child in self.children.values():
                child["proc"].terminate()
            end = time.time() + STOP_S
            for rid in list(self.children):
                proc = self.children[rid]["proc"]
                try:
                    proc.wait(max(0.1, end - time.time()))
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                self.reap(rid)


if __name__ == "__main__":
    client(sys.argv[1:])
