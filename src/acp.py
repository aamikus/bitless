#!/usr/bin/env python3
"""bitless as an ACP agent: an Agent Client Protocol client (bb, Zed) shows a run and talks to it, and the run stays
what it is without one.

usage: bitless acp --vendor <claude|codex|agy> [--model M] [--effort E] [wrapper.py flags]
JSON-RPC 2.0, one object per line on stdin and stdout. A session is a label: its messages go into the run's inbox/, what
the client sees is the run's events.jsonl, and `bitless send --session <label> TEXT` reaches the same run. Each prompt is a
wrapper.py process, which ends when nothing is left to do; the shell stays for the next one. Runs started from a
terminal are listed too, and opening one shows what it does now. A message sent while the model works
(`_session/steering`) is answered at once, and the prompt it belongs to ends when the model has read it and replied.
"""
import argparse
import contextlib
import fcntl
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import shelld  # noqa: E402
import spawn  # noqa: E402
import state  # noqa: E402
from state import RUNS  # noqa: E402

LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# What a client is shown for a vendor's own pick of model: one may refuse an empty value.
OWN = "default"
# bb's own instructions come as a block of the first prompt.
INSTRUCTIONS = re.compile(r"\s*<system_instructions>\s*(.*?)\s*</system_instructions>\s*", re.S)
# The parts of them that are sent shorter; a wording bb has changed goes through as it is.
MOVE = re.compile(r"^When the user asks you to move this thread to another checkout.*`update_environment_directory`.*$", re.M)
MOVE_SHORT = ("When the work moves to another checkout, worktree or directory, run `mcp call bb-bridge "
              "update_environment_directory '{\"path\": \"<absolute path>\"}'`, then end the turn: bb starts the next one there.")
SKILLS = re.compile(r"^bb skills are reusable instruction folders\..*\n\nAvailable bb skills:\n((?:- .*(?:\n|\Z))+)", re.M)
SKILL = re.compile(r"- (\S+): (.*) \(SKILL\.md: (.+)/\1/SKILL\.md\)")
# Listed by name only.
RARE_SKILLS = {"acp-provider", "concurrency-limit", "plugin-commands", "provider-retry", "push-notifications", "thread-list"}
POLL_S = 0.05
# Exit codes of a run that was stopped or hit a usage limit.
STOPPED, LIMIT = 143, 3
OUTPUT_S = 0.5
# bb ends the agent 4 s after its stop button; a turn that takes longer to stop loses its run instead.
STOP_S = 3
TITLE_CHARS = 80
NOT_FOUND, BUSY, NO_METHOD, BAD_PARAMS, FAILED = -32002, -32003, -32601, -32602, -32603
NOT_JSON, NO_REQUEST = -32700, -32600


class Error(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.body = dict({"code": code, "message": message}, **({"data": data} if data else {}))


def shorter_skills(match):
    """bb's skill list with each folder named once."""
    found = [SKILL.fullmatch(line) for line in match.group(1).splitlines()]
    if not all(found):
        return match.group(0)
    parts = []
    for root in dict.fromkeys(m.group(3) for m in found):
        here = [m for m in found if m.group(3) == root]
        rare = [m.group(1) for m in here if m.group(1) in RARE_SKILLS]
        parts.append("\n".join(
            ["bb skills: when the task matches one, first read %s/<name>/SKILL.md." % root]
            + ["- %s: %s" % m.group(1, 2) for m in here if m.group(1) not in RARE_SKILLS]
            + ["- also there: %s" % ", ".join(rare)] * bool(rare)))
    return "\n\n".join(parts) + "\n"


def shorter(instructions):
    return SKILLS.sub(shorter_skills, MOVE.sub(lambda _: MOVE_SHORT, instructions))


def content(blocks):
    """The text of a prompt's content blocks, and the client's own instructions when one of them holds them."""
    parts, instructions = [], None
    for b in blocks or []:
        text = b.get("text")
        if b.get("type") == "text" and INSTRUCTIONS.fullmatch(text):
            instructions = shorter(INSTRUCTIONS.fullmatch(text).group(1))
        elif b.get("type") == "text":
            parts.append(text)
        elif b.get("type") == "resource_link":
            uri = urllib.parse.urlsplit(b.get("uri") or "")
            parts.append("Attached: %s" % (urllib.parse.unquote(uri.path) if uri.scheme == "file" else b.get("uri")))
        elif b.get("type") == "resource":
            held = b.get("resource") or {}
            parts.append("Attached: %s\n%s" % (held.get("uri"), held.get("text") or "(not text)"))
    return "\n\n".join(parts), instructions


def servers(given):
    """The client's MCP servers in the form of Claude Code's config, which mcp_client.py reads."""
    def pairs(rows):
        return {r["name"]: r["value"] for r in rows or []}
    return {s["name"]: {"url": s["url"], "headers": pairs(s.get("headers"))} if s.get("url") else
            {"command": s["command"], "args": s.get("args") or [], "env": pairs(s.get("env"))} for s in given or []}


def rows(path, offset):
    """The whole lines of an events.jsonl after `offset`, one at a time, each with the offset after it."""
    with contextlib.suppress(OSError), open(path, "rb") as f:
        f.seek(offset)
        for line in f:
            if not line.endswith(b"\n"):
                return
            offset += len(line)
            # A wrapper that was killed can leave half a line.
            with contextlib.suppress(ValueError):
                yield json.loads(line), offset


def save(path, what):
    """Write a JSON file that only the person can read, whole or not at all; returns which file it is."""
    with os.fdopen(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(what, f)
    os.replace(path + ".tmp", path)
    return os.stat(path).st_ino


def working(run_dir):
    """The pid of the wrapper that holds the label, or None."""
    try:
        with open(os.path.join(run_dir, "lock")) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return None
            except OSError:
                return int(f.read() or 0) or None
    except OSError:
        return None


class Session:
    def __init__(self, server, label, cwd, mcp, replay=False, folder=None):
        self.server, self.label, self.cwd, self.mcp = server, label, cwd, servers(mcp)
        # Where the client wants the run to go on: the next prompt's wrapper moves it there from cwd.
        self.folder = folder or cwd
        self.run_dir = os.path.join(RUNS, label)
        self.events, self.mcp_file = (os.path.join(self.run_dir, f) for f in ("events.jsonl", "mcp.json"))
        self.offset = os.path.getsize(self.events) if os.path.exists(self.events) else 0
        saved = (self.saved() or {}).get("settings") or {}
        self.choice = {k: saved.get(k) or server.choice[k] for k in ("model", "effort")}
        # The prompt's wrapper and the pipe whose end stops it.
        self.child = self.pipe = self.instructions = self.mcp_id = None
        # What the wrapper prints, and whether its first line was looked at: a new version of the CLI is tried out first.
        self.log, self.checking = os.path.join(self.run_dir, "acp.txt"), False
        # The prompt's request id, the messages the model has not read and when a stop was asked for.
        self.prompt, self.unread, self.cancelled = None, set(), None
        # The commands the model waits for, in order, and what was shown of the first one's output.
        self.calls, self.shown, self.looked = [], "", 0
        # The reply last passed on since a command: a client may show the text between two commands as one message.
        self.said = None
        self.lock, self.open = threading.RLock(), True
        # Whether session/new made it and no prompt has come yet: only then can it be without a run.
        self.fresh = not replay and not self.saved()
        if replay:
            # All that the session showed before, for a client that keeps no history of its own.
            self.offset = 0
            self.show()
        threading.Thread(target=self.follow, daemon=True).start()

    def saved(self):
        try:
            return json.load(open(os.path.join(self.run_dir, "label.json")))
        except (OSError, ValueError):
            return None

    def moved(self):
        """Whether the label is no longer this session's: deleted, or a terminal's run in another folder or on another
        vendor by now."""
        mine = {"vendor": self.server.vendor, "workdir": self.cwd}
        known = mine if self.fresh else self.saved() or {}
        if known.get("workdir") == self.folder:
            mine["workdir"] = self.cwd = self.folder
        return any(known.get(k) != mine[k] for k in mine)

    def start(self):
        """A wrapper for the messages in the inbox, which ends when nothing is left to do."""
        if self.fresh:
            # A session that is stopped before the CLI saved it can be opened again.
            save(os.path.join(self.run_dir, "label.json"), {"vendor": self.server.vendor, "workdir": self.cwd})
            self.fresh = False
        self.mcp_id = save(self.mcp_file, {"mcpServers": self.mcp})
        self.checking = False
        if self.pipe:
            self.pipe.close()
        r, w = os.pipe()
        self.child = subprocess.Popen(
            [state.PYTHON, "-I", os.path.join(HERE, "wrapper.py"), "send", "--vendor", self.server.vendor, "--session", self.label,
             "--inherit", str(r)] + self.server.flags, pass_fds=(r,),
            stdin=subprocess.DEVNULL, stdout=open(self.log, "w"),
            # Out of the client's process group: the end of the pipe stops it, and it stops its own processes.
            stderr=subprocess.STDOUT, start_new_session=True)
        os.close(r)
        self.pipe = os.fdopen(w, "w")
        given = {"instructions": self.instructions} if self.instructions else {}
        if self.server.limits:
            # The text: the files can change while the session is open.
            given["sandbox_rules"], given["hide_rules"] = self.server.limits
        if self.folder != self.cwd:
            given["folder"] = self.folder
        self.pipe.write(json.dumps(dict(self.choice, acp=True, **given)) + "\n")
        self.pipe.flush()

    def post(self, blocks):
        text, instructions = content(blocks)
        if not text.strip():
            raise Error(BAD_PARAMS, "the prompt is empty")
        self.instructions = instructions or self.instructions
        path = spawn.post(os.path.join(self.run_dir, "inbox"), text, self.server.limits)
        self.unread.add(spawn.message_id(path))
        return path

    def ask(self, request, blocks):
        with self.lock:
            if self.prompt is not None:
                raise Error(BUSY, "a prompt of this session is still being answered", {"reason": "session_busy"})
            if self.moved():
                raise Error(NOT_FOUND, "session %s is gone or runs in another folder now; open it again" % self.label)
            path = self.post(blocks)
            try:
                self.start()
            except OSError:
                self.unread.clear()
                os.remove(path)
                raise
            self.prompt, self.cancelled = request, None

    def steer(self, blocks):
        with self.lock:
            if self.prompt is None or self.cancelled:
                return {"outcome": "promptRequired", "reason": "noRunningTurn"}
            if self.moved():
                raise Error(NOT_FOUND, "session %s is gone or runs in another folder now; open it again" % self.label)
            self.post(blocks)
            return {"outcome": "injected"}

    def cancel(self):
        with self.lock:
            if self.prompt is None or self.cancelled:
                return
            self.cancelled = time.time()
            self.child.terminate()
            # A message from a terminal can have another wrapper at work.
            pid = working(self.run_dir)
            if pid not in (None, self.child.pid) and not self.moved():
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGTERM)

    def settle(self, result=None, error=None):
        request, self.prompt, self.said = self.prompt, None, None
        self.unread.clear()
        self.server.answer(request, result, error)

    def follow(self):
        """Pass on what the run writes, and answer the prompt, until the session is closed."""
        while True:
            time.sleep(POLL_S)
            with self.lock:
                if not self.open:
                    return
                try:
                    self.look()
                except Exception as e:  # noqa: BLE001
                    # No prompt stays without an answer.
                    if self.prompt is not None:
                        self.settle(error={"code": FAILED, "message": repr(e)})

    def look(self):
        """One look at the run. The prompt is answered once its wrapper has ended and all that was sent is read."""
        gone = self.child is not None and self.child.poll() is not None
        self.show()
        self.output()
        if self.prompt is None:
            return
        if self.cancelled:
            # The next prompt's wrapper waits until this one has left.
            if gone or time.time() - self.cancelled > STOP_S:
                self.settle({"stopReason": "cancelled"})
        elif gone and not self.child.returncode and self.unread & self.waiting():
            # It came as the run was ending.
            self.start()
        elif gone and self.child.returncode == STOPPED:
            self.settle({"stopReason": "cancelled"})
        elif gone and self.child.returncode == LIMIT:
            self.settle(error={"code": FAILED, "message": self.limit_message()})
        elif gone and (self.child.returncode or self.unread):
            said = open(self.log, errors="replace").read().strip()
            self.settle(error={"code": FAILED, "message": "bitless ended: %s" % said[-2000:]})
        elif gone:
            self.settle({"stopReason": "end_turn"})
        elif not self.checking and os.path.getsize(self.log):
            said = open(self.log, errors="replace").readline()
            self.checking = True
            if said.startswith("version check:"):
                self.server.update(self.label, {"sessionUpdate": "agent_thought_chunk", "messageId": "check",
                                                "content": {"type": "text", "text": said}})

    def limit_message(self):
        """Structured limit error written by this child invocation, falling back to the last log line."""
        try:
            data = json.load(open(os.path.join(self.run_dir, "limit.json")))
            if data.get("pid") == self.child.pid and data.get("message"):
                return data["message"]
        except (OSError, ValueError):
            pass
        said = open(self.log, errors="replace").read().strip()
        return said.splitlines()[-1] if said else "Usage limit reached"

    def waiting(self):
        """The ids of the messages in the run's inbox."""
        return {spawn.message_id(f) for f in os.listdir(os.path.join(self.run_dir, "inbox")) if f.endswith(".json")}

    def show(self):
        for e, self.offset in rows(self.events, self.offset):
            self.take(e)

    def take(self, e):
        kind = e["sessionUpdate"]
        if kind == "user_message_chunk":
            self.unread.discard(e["messageId"])
        elif kind == "tool_call" and e["status"] == "in_progress":
            self.calls.append(e["toolCallId"])
        elif kind == "tool_call_update":
            self.calls, self.shown = [c for c in self.calls if c != e["toolCallId"]], ""
        if kind == "agent_message_chunk":
            if self.said not in (None, e["messageId"]):
                e = dict(e, content=dict(e["content"], text="\n\n" + e["content"]["text"]))
            self.said = e["messageId"]
        elif kind == "tool_call":
            self.said = None
        self.server.update(self.label, e)

    def output(self):
        """The running command's output so far, from the shell: what the model can write is not read here."""
        if not self.calls or time.time() - self.looked < OUTPUT_S:
            return
        self.looked = time.time()
        try:
            text = shelld.request(os.path.join(self.run_dir, "shell"), {"peek": True}, 1).get("output")
        except (OSError, ValueError):
            return
        if text and text != self.shown:
            self.shown = text
            self.server.update(self.label, {"sessionUpdate": "tool_call_update", "toolCallId": self.calls[0],
                                            "status": "in_progress",
                                            "content": [{"type": "content", "content": {"type": "text", "text": text}}]})

    def end(self):
        """Stop the work as session/cancel does, then close the session."""
        self.cancel()
        while self.prompt is not None:
            time.sleep(POLL_S)
        self.close()

    def close(self):
        """Close the session; its run ends with the pipe."""
        with self.lock:
            self.open = False
            if self.pipe:
                self.pipe.close()
            with contextlib.suppress(OSError):
                # A client that opened the session meanwhile has its own there.
                if os.stat(self.mcp_file).st_ino == self.mcp_id:
                    os.remove(self.mcp_file)


class Server:
    def __init__(self, argv):
        ap = argparse.ArgumentParser(prog="bitless acp", description="bitless as an ACP agent on stdin and stdout; "
                                     "other flags go to wrapper.py (bitless run --help lists them)", allow_abbrev=False)
        ap.add_argument("--vendor", required=True, choices=spawn.VENDORS)
        ap.add_argument("--model", help="the model of a new session; the client can pick another")
        ap.add_argument("--effort")
        ap.add_argument("--sandbox")
        ap.add_argument("--hide")
        a, self.flags = ap.parse_known_args(argv)
        if (a.sandbox or a.hide) and spawn.NO_RULES:
            sys.exit(spawn.NO_RULES)
        # A run that a terminal started without these rules takes no message of this server's.
        self.limits = [path and open(path).read() for path in (a.sandbox, a.hide)] if a.sandbox or a.hide else None
        state.private()
        self.vendor = a.vendor
        os.environ["FH_VENDOR"] = a.vendor
        self.module = __import__("vendors." + a.vendor, fromlist=["choices"])
        self.choices = self.module.choices()
        self.choice = {"model": a.model or self.choices["model"], "effort": a.effort or self.choices["effort"]}
        self.sessions, self.out = {}, threading.Lock()

    def send(self, message):
        with self.out:
            # A client that is gone needs no answer, and the end of its input ends the server.
            with contextlib.suppress(OSError):
                sys.stdout.write(json.dumps(dict(message, jsonrpc="2.0")) + "\n")
                sys.stdout.flush()

    def answer(self, request, result=None, error=None):
        self.send({"id": request, "error": error} if error else {"id": request, "result": result})

    def update(self, label, update):
        self.send({"method": "session/update", "params": {"sessionId": label, "update": update}})

    def serve(self):
        methods = {"initialize": self.initialize, "session/new": self.new, "session/fork": self.fork, "session/load": self.load,
                   "session/resume": self.resume, "session/list": self.list, "session/prompt": self.prompt,
                   "_session/steering": self.steer, "session/cancel": self.cancel,
                   "session/set_config_option": self.set_option, "session/close": self.close,
                   "session/delete": self.delete}
        # A byte that is no text costs its own message, not the server.
        sys.stdin.reconfigure(errors="replace")
        for line in filter(str.strip, sys.stdin):
            try:
                message = json.loads(line)
            except (ValueError, RecursionError):
                self.answer(None, error={"code": NOT_JSON, "message": "not JSON"})
                continue
            request, method = (message.get("id"), message.get("method")) if isinstance(message, dict) else (None, None)
            if not isinstance(method, str):
                self.answer(request, error={"code": NO_REQUEST, "message": "not a request"})
                continue
            try:
                if method not in methods:
                    raise Error(NO_METHOD, "no method %s" % method)
                result = methods[method](message.get("params") or {}, request)
                error = None
            except Error as e:
                result, error = None, e.body
            except Exception as e:  # noqa: BLE001
                result, error = None, {"code": FAILED, "message": repr(e)}
            # A prompt's answer comes when the model has replied.
            if request is not None and (error or method != "session/prompt"):
                self.answer(request, result, error)
        for session in self.sessions.values():
            session.close()

    def initialize(self, p, request):
        return {"protocolVersion": 1, "agentInfo": {"name": "bitless", "title": "bitless", "version": "1"},
                "authMethods": [], "_meta": {"steering": {"supported": True}},
                "agentCapabilities": {
                    "loadSession": True, "promptCapabilities": {"image": False, "embeddedContext": True},
                    "mcpCapabilities": {"http": True, "sse": False},
                    "sessionCapabilities": dict({"resume": {}, "list": {}, "close": {}, "delete": {}}, **(
                        {"fork": {}} if self.module.forks() else {}))}}

    def options(self, session):
        """The model and effort pickers; a value from the command line that the vendor's list leaves out is one more."""
        def option(which, category, name, listed):
            now = session.choice[which]
            listed = listed if now in [v for v, _ in listed] else [(now, now or "Default")] + listed
            return {"id": which, "name": name, "category": category, "type": "select", "currentValue": now or OWN,
                    "options": [{"value": v or OWN, "name": n} for v, n in listed]}
        efforts = [(e, e.capitalize()) for e in self.choices["efforts"]]
        return [option("model", "model", "Model", list(self.choices["models"]))] + (
            [option("effort", "thought_level", "Effort", efforts)] if efforts else [])

    def session(self, p):
        session = self.sessions.get(p.get("sessionId"))
        if not session:
            raise Error(NOT_FOUND, "session %s not found" % p.get("sessionId"))
        return session

    def new(self, p, request, fill=None):
        """A label and nothing else: the run starts with the first prompt. `fill` makes what a fork's label holds."""
        cwd = p.get("cwd") or ""
        if not os.path.isabs(cwd) or not os.path.isdir(cwd):
            raise Error(BAD_PARAMS, "cwd is not a folder: %r" % cwd)
        cwd = os.path.realpath(cwd)
        name = re.sub(r"[^A-Za-z0-9]+", "-", os.path.basename(cwd)).strip("-")[:24] or "run"
        label = "%s-%s-%s" % (name, time.strftime("%m%d-%H%M"), secrets.token_hex(2))
        if fill:
            run_dir = os.path.join(RUNS, label)
            save(os.path.join(run_dir, "label.json"), dict({"vendor": self.vendor, "workdir": cwd}, **fill(run_dir)))
        self.sessions[label] = Session(self, label, cwd, p.get("mcpServers"))
        return {"sessionId": label, "configOptions": self.options(self.sessions[label])}

    def fork(self, p, request):
        """A new label that goes on from a copy of what this one knows now, also in the middle of its turn. Its run starts
        with the first prompt; the one it is made from is only read."""
        label = p.get("sessionId")
        saved, source = self.stored(label), self.sessions.get(label) if isinstance(label, str) else None
        if not saved:
            raise Error(NOT_FOUND, "session %s not found" % label)
        if not self.module.forks():
            raise Error(NO_METHOD, "this version of %s cannot fork a session" % self.vendor)
        # After a restart from an edited context the label names the session that came of it.
        known, made = saved.get("session"), saved.get("fork") or {}
        held = self.module.session_path(saved["workdir"], known) if known else made.get("file")
        if not held or not os.path.exists(held):
            raise Error(FAILED, "session %s has no conversation to fork yet" % label)
        return self.new(dict(p, cwd=p.get("cwd") or saved["workdir"]), request,
                        lambda run_dir: self.copy(label, saved, source, known or made.get("session"), held, run_dir))

    def copy(self, label, saved, source, known, held, run_dir):
        """Fill a fork's folder: the conversation so far, the rows of its first message and the settings."""
        at, session, ctx_dir = datetime.now(timezone.utc), None, os.path.join(run_dir, "ctx")
        if hasattr(self.module, "fork"):
            # The vendor makes the copy now, and its file has only what comes after; ctx needs the rest beside it.
            session, file = self.module.fork(known, saved["workdir"]), os.path.join(ctx_dir, "fork.jsonl")
            steps = self.module.whole(held, os.path.join(RUNS, label, "ctx", "fork.jsonl"))
            text = "".join(json.dumps(e) + "\n" for e in steps).encode()
        else:
            file = os.path.join(run_dir, "fork.jsonl")
            with open(held, "rb") as f:
                text = f.read()
            # The last line can be half written.
            text = text[:text.rfind(b"\n") + 1]
        os.makedirs(ctx_dir)
        with os.fdopen(os.open(file, os.O_WRONLY | os.O_CREAT, 0o600), "wb") as f:
            f.write(text)
        seed = os.path.join(RUNS, label, "ctx", "seed.json")
        if os.path.exists(seed):
            shutil.copyfile(seed, os.path.join(ctx_dir, "seed.json"))
        out = os.path.join(RUNS, label, "cmd")
        return {"settings": dict(saved.get("settings") or {}, **(source.choice if source else {})), "fork": {
            "label": label, "file": file, "session": session,
            "at": at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "time": at.astimezone().strftime("%H:%M"), "out": out, "events": os.path.join(RUNS, label, "events.jsonl"),
            "seq": (saved.get("fork") or {}).get("seq", 0) + shelld.commands(out)}}

    def resume(self, p, request, replay=False):
        label = p.get("sessionId")
        saved = self.stored(label)
        if not saved:
            raise Error(NOT_FOUND, "session %s not found" % label)
        if label in self.sessions:
            if self.sessions[label].prompt is not None:
                # Opening it anew would end its work.
                raise Error(BUSY, "session %s is working" % label)
            self.sessions.pop(label).end()
        folder = os.path.realpath(p.get("cwd") or saved["workdir"])
        if self.limits or not os.path.isdir(folder):
            # bb moves a thread when its model asks for it, and a model under rules must not pick its folder.
            folder = saved["workdir"]
        self.sessions[label] = Session(self, label, saved["workdir"], p.get("mcpServers"), replay, folder)
        return {"configOptions": self.options(self.sessions[label])}

    def load(self, p, request):
        return self.resume(p, request, replay=True)

    def stored(self, label):
        """A label's saved state when this server can go on with it: a run of this vendor."""
        if not isinstance(label, str) or not LABEL.fullmatch(label):
            return None
        try:
            saved = json.load(open(os.path.join(RUNS, label, "label.json")))
        except (OSError, ValueError):
            return None
        return saved if isinstance(saved, dict) and saved.get("workdir") and saved.get("vendor") == self.vendor else None

    def list(self, p, request):
        found = []
        for label in os.listdir(RUNS) if os.path.isdir(RUNS) else []:
            saved, path = self.stored(label), os.path.join(RUNS, label, "events.jsonl")
            if not saved or p.get("cwd") and os.path.realpath(p["cwd"]) != saved["workdir"]:
                continue
            path = path if os.path.exists(path) else os.path.join(RUNS, label, "label.json")
            first = {}
            try:
                at = os.path.getmtime(path)
                with open(path) as f, contextlib.suppress(ValueError):
                    first = json.loads(f.readline())
            except OSError:
                # Another client deleted it meanwhile.
                continue
            text = " ".join(((first.get("content") or {}).get("text") or label).split())
            found.append((at, {"sessionId": label, "cwd": saved["workdir"], "title": text[:TITLE_CHARS],
                               "updatedAt": datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds")}))
        return {"sessions": [s for _, s in sorted(found, key=lambda x: -x[0])]}

    def prompt(self, p, request):
        if request is None:
            raise Error(NO_REQUEST, "a prompt without an id has no answer")
        self.session(p).ask(request, p.get("prompt"))

    def steer(self, p, request):
        return self.session(p).steer(p.get("prompt"))

    def cancel(self, p, request):
        self.session(p).cancel()

    def set_option(self, p, request):
        session = self.session(p)
        if p.get("configId") not in session.choice:
            raise Error(BAD_PARAMS, "no option %s" % p.get("configId"))
        # It goes with the next prompt.
        session.choice[p["configId"]] = None if p.get("value") == OWN else p.get("value") or None
        return {"configOptions": self.options(session)}

    def close(self, p, request):
        session = self.session(p)
        session.end()
        if not session.moved() and working(session.run_dir) in (None, session.child and session.child.pid):
            # A run that a terminal started, and that this client only showed, goes on.
            shelld.stop(os.path.join(session.run_dir, "shell"))
        del self.sessions[p["sessionId"]]
        return {}

    def delete(self, p, request):
        label = p.get("sessionId")
        saved, session = self.stored(label), self.sessions.get(label) if isinstance(label, str) else None
        if session and session.moved():
            # Another run's folder by now: only the client's view of it goes.
            saved = None
        if saved and working(os.path.join(RUNS, label)) and (not session or session.prompt is None):
            # Nothing of this client's to stop first, and the session stays open in it.
            raise Error(BUSY, "run %s is working" % label)
        if session:
            del self.sessions[label]
            session.end()
            if session.child:
                session.child.wait(20)
        if saved:
            with open(os.path.join(RUNS, label, "lock"), "a") as lock:
                try:
                    # Held to the end: a run that started meanwhile would lose its folder.
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    raise Error(BUSY, "run %s is working" % label) from None
                shelld.stop(os.path.join(RUNS, label, "shell"))
                shutil.rmtree(os.path.join(RUNS, label))
        return {}


if __name__ == "__main__":
    Server(sys.argv[1:]).serve()
