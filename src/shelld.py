#!/usr/bin/env python3
"""Persistent bash for the wrapper: one interactive bash on a pty, outliving claude -p restarts.

usage: shelld.py serve <state-dir> <workdir>   (started by wrapper.py; exits after FH_SHELL_IDLE_S idle seconds)
       shelld.py run <state-dir> <command> [timeout_s]   (client, for tests)
       shelld.py interrupt <state-dir>   (stops the running command, as Ctrl-C would)
       shelld.py stop <state-dir>
cwd, variables and functions persist between calls because each command is sourced into the same shell.
On timeout the pty's foreground process group gets SIGINT, then SIGKILL; background jobs live in their own groups.
A {"detach": true} request returns the running command's call at once: the command goes on in its own bash, to its own
timeout, and the calls after it get a new bash with the cwd, variables and functions from before it.
"""
import contextlib
import hashlib
import json
import os
import pty
import re
import signal
import socket
import socketserver
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import machine  # noqa: E402

IDLE_S = int(os.environ.get("FH_SHELL_IDLE_S") or 3600)
# Between two looks at whether the daemon is still needed.
LOOK_S = 5
MAX_CHARS = int(os.environ.get("FH_MAX_CHARS") or 40000)
# A vendor whose CLI cuts tool results by size gives a cap in UTF-8 bytes, the cut's note included.
# Popped, so the shell's commands, and another vendor's run started from them, do not inherit it.
MAX_BYTES = int(os.environ.pop("FH_MAX_BYTES", None) or 0)
# Read from each end of a long output: more than is shown, also when every character takes 4 bytes.
END = 4 * max(MAX_CHARS, MAX_BYTES)
# A command is stopped when its output passes this; one that reads its own output would fill the disk.
MAX_OUT = int(os.environ.get("FH_MAX_OUT") or 1 << 30)
# A command about to end is not detached.
DETACH_AFTER_S = 0.5
# A vendor whose CLI gives up on a tool call after a time gives a shorter one, at which a running command's call returns.
MAX_CALL_S = float(os.environ.pop("FH_MAX_CALL_S", None) or "inf")
EXITED = "the shell exited (exit or exec in the command)"


def sock_path(state):
    # AF_UNIX paths are capped at 104 bytes on macOS; a deep state dir would overflow it.
    path = os.path.join(state, "shell.sock")
    if len(path.encode()) < 100:
        return path
    return "/tmp/fh-shell-%s.sock" % hashlib.sha1(os.path.realpath(state).encode()).hexdigest()[:16]


def q(path):
    return "'" + path.replace("'", "'\\''") + "'"


class Bash:
    """One interactive bash on a pty."""

    # What every bash of this daemon started, and the machine's state.
    watch = machine.Watch()

    def __init__(self, workdir, state, saved=None):
        """In a folder, with the variables, functions and folder that the file `saved` holds, if one is given."""
        pid, fd = pty.fork()
        if pid == 0:
            # A worktree can be removed while its run goes on.
            os.chdir(workdir if os.path.isdir(workdir) else "/")
            # Under nohup it is ignored, and on Linux the shell's jobs would outlive the run for it.
            signal.signal(signal.SIGHUP, signal.SIG_DFL)
            # A script's `&` starts a run with it ignored, and an interrupt would then have to kill the shell.
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            env = dict(os.environ, PS1="", PS2="", PROMPT_COMMAND="", TERM="dumb", HISTFILE="/dev/null")
            flags = ["--noprofile", "--norc"] if os.environ.get("FH_SHELL_CLEAN") else ["--login"]
            os.execve("/bin/bash", ["bash"] + flags + ["-i"], env)
        self.pid, self.fd = pid, fd
        self.watch.shells.add(pid)
        threading.Thread(target=self.drain, daemon=True).start()
        lines = ["cd %s" % q(workdir)]
        # The login profile resets PATH, so the wrapper's additions are exported after it has run.
        exports = ["%s=%s" % (k, q(os.environ[k])) for k in ("CTX_DIR", "FH_VIEW_QUEUE", "FH_WORKDIR", "FH_MCP_PROJECTS", "FH_MCP_SAVE", "FH_SPAWN_QUEUE") if os.environ.get(k)]
        if os.environ.get("FH_PATH_PREPEND"):
            exports.append('PATH=%s:"$PATH"' % q(os.environ["FH_PATH_PREPEND"]))
        if exports:
            lines.append("export " + " ".join(exports))
        if saved:
            lines.append(". %s 2>/dev/null" % q(saved))
        # A file by this name says that the shell was left to a command whose call has returned: no result of its goes to the
        # model any more. After the saved variables, which hold the one of the shell before.
        self.gone = os.path.join(state, "left-%d" % pid)
        with contextlib.suppress(FileNotFoundError):
            os.remove(self.gone)
        lines.append("export FH_LEFT=%s" % q(self.gone))
        self.send_lines(os.path.join(state, "start-%s" % os.urandom(4).hex()), "\n".join(lines))

    def drain(self):
        # The pty echo and prompts are not used; output goes to per-command files.
        while True:
            with contextlib.suppress(OSError):
                if os.read(self.fd, 65536):
                    continue
            # On Linux a read also ends while nothing has the terminal open, as when exec put a program with its output in
            # a file in the shell's place: closed now, the terminal would hang that program up.
            if not self.alive():
                break
            time.sleep(0.1)
        # The number can be another shell's right after the close.
        fd, self.fd = self.fd, -1
        os.close(fd)

    def send(self, line):
        os.write(self.fd, (line + "\n").encode())

    def send_lines(self, path, lines):
        """Send lines of any length by way of a file: until bash reads, a terminal holds 1024 bytes and drops the rest."""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(lines + "\n")
        self.send(". %s" % q(path))

    def alive(self):
        try:
            return os.waitpid(self.pid, os.WNOHANG) == (0, 0)
        except ChildProcessError:
            return False

    def foreground(self):
        """The process group of the command in the foreground, if it has one of its own."""
        try:
            group = os.tcgetpgrp(self.fd)
        except OSError:
            return None
        # 0 is a pty without a foreground group, and to killpg the daemon's own.
        return group if group not in (0, self.pid) else None

    def hang_up(self):
        # The shell's hangup does not reach the command's group. Both can ignore it: exec puts a program in the shell's
        # place.
        command = self.foreground()
        for sig in (signal.SIGHUP, signal.SIGKILL):
            signal_group(command, sig)
            signal_group(self.alive() and self.pid, sig)
            end = time.time() + 1
            while (self.alive() or signal_group(command, 0)) and time.time() < end:
                time.sleep(0.02)

    def kill(self):
        """End bash in the middle of a command, and the command. SIGKILL, and bash first: it would go on with the rest of
        the command line."""
        command = self.foreground()
        # Its background jobs, which only a bash that ends by itself hangs up.
        jobs = [pid for pid, (parent, _, _) in machine.table().items() if parent == self.pid]
        for group in (self.pid, command):
            signal_group(group, signal.SIGKILL)
        for job in jobs:
            signal_group(job, signal.SIGHUP)
        end = time.time() + 1
        while self.alive() and time.time() < end:
            time.sleep(0.02)

    def wait(self, mark, out, end, stop):
        """The command's status once it has one; None when `stop` says so, or the time or its output is up first."""
        while time.time() < end and not stop() and not too_big(out):
            # Removed under the run, it would leave bash no place for the status.
            with contextlib.suppress(OSError):
                os.makedirs(os.path.dirname(mark), exist_ok=True)
            code = written(mark + ".rc")
            if code:
                return "exit code %s" % code
            if not self.alive():
                return EXITED
            time.sleep(0.05)
        return None

    def interrupt(self, mark, patience=3):
        """Interrupt the command; False when bash is not back from it after `patience` seconds."""
        # SIGINT to bash aborts the rest of the command line (so the rc file is never written); a marker line tells when bash is back.
        rc, marker = mark + ".rc", mark + ".int"
        # A bash that still loads its profile has not read the command, and would run it after this.
        with contextlib.suppress(OSError):
            os.remove(mark)
        signal_group(self.foreground(), signal.SIGINT)
        try:
            os.kill(self.pid, signal.SIGINT)
            self.send(": > %s" % q(marker))
        except OSError:
            pass
        end = time.time() + patience
        while time.time() < end:
            if os.path.exists(marker) or written(rc):
                return True
            time.sleep(0.05)
        return False


class Shell:
    def __init__(self, state, workdir):
        self.state, self.workdir = state, workdir
        self.cmd_dir = os.path.join(os.environ.get("FH_OUT_DIR") or state, "cmd")
        os.makedirs(self.cmd_dir, exist_ok=True)
        # A fork's numbers go on from those of the run it copies, whose results its conversation holds.
        self.seq = int(os.environ.pop("FH_SHELL_SEQ", None) or 0) + commands(self.cmd_dir)
        # A daemon started after earlier commands (it exited idle, or a later --resume) has a new shell; say so once.
        self.fresh = ("[a new shell was started in the workdir since the last command; cwd and variables reset]\n"
                      if self.seq else "")
        self.lock = threading.Lock()
        self.cancel, self.detach = threading.Event(), threading.Event()
        # Detached commands whose end is not told yet, and the bashes they were left in.
        self.jobs, self.left = [], []
        # Where the command that runs now writes its output.
        self.running = None
        self.last = time.time()
        self.bash = Bash(workdir, state)

    def run(self, command, timeout, called):
        with self.lock:
            if self.cancel.is_set():
                # One that the model asked for beside the command that was stopped.
                return {"seq": None, "output": "", "status": "not run: the run was stopped"}
            self.last = time.time()
            note, self.fresh = self.fresh, ""
            if not self.bash.alive():
                self.bash = Bash(self.workdir, self.state)
                note = "[the shell had exited; a new one was started in the workdir, variables reset]\n"
            self.detach.clear()
            self.seq += 1
            os.makedirs(self.cmd_dir, exist_ok=True)
            base, saved = os.path.join(self.cmd_dir, "%d" % self.seq), os.path.join(self.state, "saved")
            mark = os.path.join(self.state, "%d-%s" % (self.seq, os.urandom(4).hex()))
            # A model can write half of an emoji, which no file takes.
            open(base + ".sh", "w", errors="replace").write(command + "\n")
            out, rc, start = base + ".out", mark + ".rc", time.time()
            # Held open: the command can delete the file and write on. The shell may have noclobber set, hence the >|.
            held, self.running = open(out, "w"), out
            # Made here, it can be read whatever umask the shell has.
            open(rc, "w").close()
            # Bash 3.2 gives the exports and types only of variables it is asked for by name.
            # The cd comes first: after PWD is set it would take the same folder for the one before.
            # `builtin`, the file and the quotes: the shell can have an alias, a function or an IFS that changes the code, or
            # its echo turned off.
            self.bash.send_lines(mark, "(umask 077; { printf 'cd %%q\\n' \"$PWD\"; declare -p; IFS=$' \\t\\n'; "
                                 "declare -p $(compgen -v -X IFS); declare -f; } >| %s 2>/dev/null); "
                                 "{ . %s ; } >| %s 2>&1 < /dev/null; "
                                 "for fh_status in \"$?\"; do builtin echo \"$fh_status\" || /bin/echo \"$fh_status\"; done >| %s"
                                 % (q(saved), q(base + ".sh"), q(out), q(rc)))
            # Counted from the call: one made beside another waits for that one's command first.
            most = max(called + MAX_CALL_S, start + DETACH_AFTER_S)
            status = self.bash.wait(mark, held, start + timeout, lambda: self.cancel.is_set() or time.time() > (
                start + DETACH_AFTER_S if self.detach.is_set() else most))
            status = status and status.replace(EXITED, EXITED + "; a new one starts with the next call")
            if status is None and (self.detach.is_set() or time.time() > most) and not self.cancel.is_set() \
                    and time.time() < start + timeout:
                open(self.bash.gone, "w").close()
                job = {"seq": self.seq, "path": out, "held": held, "status": None, "bash": self.bash, "cancel": threading.Event()}
                self.jobs.append(job)
                self.left = [b for b in self.left if b.alive()] + [self.bash]
                threading.Thread(target=self.follow, args=(job, mark, start, timeout), daemon=True).start()
                self.bash = Bash(self.workdir, self.state, saved)
                status = ("still running, with %d s left of its timeout: it goes on in its own shell and writes to %s; "
                          "you will be told when it ends. Your shell is a new one with the cwd, variables and "
                          "functions from before this command" % (start + timeout - time.time(), out))
            elif status is None:
                status, back = self.stopped(self.bash, mark, held, timeout, self.cancel)
                if not back:
                    self.bash.kill()
                    self.bash = Bash(self.workdir, self.state, saved)
                    status += "; your shell is a new one with the cwd, variables and functions from before this command"
            self.running = None
            for job in self.ended():
                note += "[command %d, which was still running, ended: %s; its output is in %s]\n" % (
                    job["seq"], job["status"], job["path"])
            self.last = time.time()
            return {"seq": self.seq, "output": note + read_output(out), "status": status, "path": out}

    def stopped(self, bash, mark, out, timeout, cancel):
        """Interrupt a command that ran out of time or output, or that the person stopped: its status, and whether bash
        is back."""
        why = ("by the user" if cancel.is_set() else "because its output passed %d MB" % (MAX_OUT >> 20) if too_big(out)
               else "after %ds timeout" % timeout)
        # A client waits for a person's stop.
        back = bash.interrupt(mark, 1.5 if cancel.is_set() else 3)
        return "%s %s" % ("interrupted" if back else "killed", why), back

    def follow(self, job, mark, start, timeout):
        status = job["bash"].wait(mark, job["held"], start + timeout, job["cancel"].is_set)
        back = True
        if not status:
            status, back = self.stopped(job["bash"], mark, job["held"], timeout, job["cancel"])
        job["status"], self.last = status, time.time()
        if not back:
            return job["bash"].kill()
        try:
            # The shell stays for its background jobs and for what it does at its exit.
            job["bash"].send('[ -n "$(jobs -p)$(trap)" ] || exit')
        except OSError:
            pass

    def ended(self):
        """The detached commands that have ended, each told once, and one the person stopped not at all."""
        done = [j for j in self.jobs if j["status"]]
        self.jobs = [j for j in self.jobs if j not in done]
        return [j for j in done if not j["cancel"].is_set()]

    def stop_commands(self):
        """Stop the running command and the detached ones."""
        self.cancel.set()
        for job in self.jobs:
            job["cancel"].set()


def commands(folder):
    """How many commands a run's folder of outputs holds."""
    return len([f for f in os.listdir(folder) if f.endswith(".sh")]) if os.path.isdir(folder) else 0


def signal_group(group, sig):
    """Signal a process group, if one is given; whether it is there."""
    try:
        return bool(group) and os.killpg(group, sig) is None
    except OSError:
        return False


def too_big(out):
    return os.fstat(out.fileno()).st_size > MAX_OUT


def written(path):
    """The exit code in a status file, or an empty text."""
    try:
        # Non-blocking: a command could leave a fifo there.
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as f:
            # A DEBUG trap of the shell can print before it.
            return "".join(re.findall(r"(\d+)\n\Z", (f.read(65536) or b"").decode("utf-8", "replace")))
    except OSError:
        return ""


def read_output(path):
    if not os.path.exists(path):
        return ""
    # Bytes that are no text count as they are, and are shown as a replacement sign.
    with open(path, encoding="utf-8", errors="surrogateescape") as f:
        text = f.read(2 * END)
        # After the read, since a running command still writes.
        size = os.path.getsize(path)
        if size > 2 * END:
            f.seek(size - END)
            text = text[:END] + f.read(END)
    return truncate_middle(text, path, size).encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def truncate_middle(text, path, size=None, chars=MAX_CHARS):
    """The start and end of a text that is too long; `size` is the length in bytes of the file it was read from."""
    raw, mark = text.encode("utf-8", "surrogateescape"), "\n…[%d bytes truncated; full output in %s]…\n"
    size = len(raw) if size is None else size
    if len(raw) <= MAX_BYTES or not MAX_BYTES and len(text) <= chars:
        return text
    if MAX_BYTES:
        keep = max(MAX_BYTES - len((mark % (size, path)).encode("utf-8")), 0)
        first, last = (part.decode("utf-8", "ignore") for part in (raw[:keep // 2], raw[len(raw) - (keep - keep // 2):]))
    else:
        first, last = text[:chars // 2], text[-(chars - chars // 2):]
    return first + mark % (size - len((first + last).encode("utf-8", "surrogateescape")), path) + last


def serve(state, workdir):
    state, workdir = os.path.abspath(state), os.path.abspath(workdir)
    # Tools that remove a worktree end what still stands in it, and between turns this daemon has no parent.
    os.chdir("/")
    os.makedirs(state, exist_ok=True)
    sock = sock_path(state)
    if os.path.exists(sock):
        os.remove(sock)
    shell = Shell(state, workdir)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            line = self.rfile.readline()
            if not line:
                # is_up only looks whether someone answers.
                return
            req = json.loads(line)
            if req.get("stop"):
                reply = {"stopped": True}
            elif req.get("keepalive"):
                # The wrapper asks while its run goes on: a wait for a run or a usage limit can outlast the idle exit.
                shell.last = time.time()
                reply = {"ok": True}
            elif req.get("begin"):
                # A run's first word: until it, no command is taken after a stop.
                shell.cancel.clear()
                reply = {"ok": True}
            elif req.get("interrupt"):
                # Sent without the lock: the running command sees the flag and is interrupted.
                reply = {"interrupted": shell.lock.locked()}
                shell.stop_commands()
            elif req.get("detach"):
                # A command that starts after this clears the flag, so the wrapper asks until its message is read.
                shell.detach.set()
                reply = {"running": shell.lock.locked()}
            elif req.get("peek"):
                path = shell.running
                reply = {"output": path and read_output(path)}
            elif req.get("machine"):
                # The wrapper names the runs it started; the status line only asks.
                Bash.watch.others = req.get("others", Bash.watch.others)
                reply = {"machine": Bash.watch.look()}
            elif req.get("jobs"):
                # Asked between the model's turns, when no command runs.
                shell.last = time.time()
                reply = {"ended": [{"seq": j["seq"], "status": j["status"], "output": read_output(j["path"])}
                                   for j in shell.ended()], "running": [j["seq"] for j in shell.jobs]}
            else:
                reply = shell.run(req["command"], req.get("timeout", 120), req.get("called", time.time()))
            # Who asked may have stopped waiting.
            with contextlib.suppress(OSError):
                self.wfile.write((json.dumps(reply) + "\n").encode())
            if req.get("stop"):
                threading.Thread(target=server.shutdown).start()

    class Server(socketserver.ThreadingUnixStreamServer):
        # A full queue refuses connections, which the wrapper takes for the daemon's death.
        request_queue_size = 128

    server = Server(sock, Handler)
    made = os.stat(sock).st_ino

    def reachable():
        """Whether the socket is still this daemon's: the wrapper starts another daemon when it is gone."""
        with contextlib.suppress(OSError):
            return os.stat(sock).st_ino == made

    def idle():
        while True:
            time.sleep(LOOK_S)
            if shell.lock.locked():
                continue
            if not reachable() or not shell.jobs and time.time() - shell.last > IDLE_S:
                server.shutdown()
                return

    threading.Thread(target=idle, daemon=True).start()
    server.serve_forever()
    for bash in shell.left + [shell.bash]:
        if bash.alive():
            bash.hang_up()
    if reachable():
        os.remove(sock)


def stop(state, seconds=5):
    """End the daemon and wait until it has ended its commands, for a stalled one no longer than `seconds` twice."""
    if is_up(state):
        with contextlib.suppress(OSError, ValueError):
            request(state, {"stop": True}, seconds)
        until = time.time() + seconds
        # The daemon removes its socket last; connecting would fail before that, once its queue is full.
        while os.path.exists(sock_path(state)) and time.time() < until:
            time.sleep(0.05)


def request(state, req, timeout=None):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(sock_path(state))
    s.sendall((json.dumps(req) + "\n").encode())
    data = b""
    while not data.endswith(b"\n"):
        chunk = s.recv(65536)
        if not chunk:
            break
        data += chunk
    return json.loads(data)


def is_up(state):
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(sock_path(state))
        s.close()
        return True
    except OSError:
        return False


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["serve"]:
        serve(a[1], a[2])
    elif a[:1] == ["run"]:
        print(json.dumps(request(a[1], {"command": a[2], "timeout": int(a[3]) if len(a) > 3 else 120})))
    elif a[:1] == ["interrupt"]:
        print(json.dumps(request(a[1], {"interrupt": True})))
    elif a[:1] == ["stop"]:
        stop(a[1])
    else:
        sys.exit(__doc__)
