#!/usr/bin/env python3
"""The Antigravity CLI (agy) as a bitless vendor: `agy acp`, the interface it has for editors, and its agent file, its
output, and its per-call transcript, which is only ever read, like all of its conversation store."""
import contextlib
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import ctx  # noqa: E402
import limits  # noqa: E402
from state import PYTHON, STATE  # noqa: E402

NAME = "Antigravity"
# agy names the conversation itself.
ASSIGNS_SESSION = True
# None leaves the choice to agy.
DEFAULT_MODEL = None
# The bash server's tool as agy names it.
TOOL = "mcp_fh_bash"
# agy cuts a user message at 192,000 bytes and keeps its head, so a longer first message is refused.
SEED_MAX = 190000
# Google's API prices, USD per million tokens: uncached input, cached input, output with thinking.
PRICES = {"gemini-4-carbon": (4, 0.2, 20), "gemini-4-neon": (3, 0.15, 15), "gemini-4-hydrogen": (1.5, 0.075, 7.5)}
# From the task folder agy would load an agent the sandboxed shell wrote there, and run its MCP server unconfined.
OWN_FOLDER = True
# Measured on Gemini runs of bitless.
CHARS_PER_TOKEN = 3.4
# What agy puts before a tool result and around a user message in its transcript.
HEADER = re.compile(r"\A(?:(?:Created|Completed) At: [^\n]*\n)+")
# Up to the last closing tag: the message itself may hold one.
REQUEST = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>(?!.*</USER_REQUEST>)", re.S)
# Past a compaction only the system prompt and a capped summary remain, and the summary would spend itself on the block.
CONTEXT_IN_PROMPT = True
# The agent file turns agy's own customizations off, so the block carries the person's instructions from agy's paths.
CONTEXT = {"own": ("~/.gemini/AGENTS.md", "~/.gemini/GEMINI.md")}
# agy cuts an MCP result longer than this to a head and a tail of its own.
RESULT_BYTES = 9888
# Room under that cut for what the bash server adds to the shell's output: the status line and the footer.
RESULT_RESERVE = 400
# It gives up on a tool call after 3 minutes, and `agy acp` takes no other time. The rest is for the pictures.
CALL_S = 150
SHELL_ENV = {"FH_MAX_BYTES": str(RESULT_BYTES - RESULT_RESERVE), "FH_MAX_CALL_S": str(CALL_S)}
# agy saves a picture over 10 KB in a tool result to a file, which the model has no tool to open; in a message it takes
# any. So a result's pictures go in a message of their own, which reaches the model with the result.
PICTURES = "[bitless] The pictures of the command above:"
# How long a result waits for agy to take that message.
PICTURES_S = 20
# How long a step has to end after a cancel. agy can overlook one that comes at the start of a step.
CANCEL_S = 1
# How agy words a model call that failed, as a message of its own; its transcript has no such step.
FAILED = re.compile(r"\n\u26a0 (.+)\n", re.S)
# What the file with the pictures is renamed to once they are on their way to agy, and when agy refused them.
TAKEN, REFUSED = ".taken", ".refused"
# Without it the model has to look the tool up first, through tools of agy's that the agent removes.
TOOL_META = {"antigravity/alwaysLoad": True}
LIMIT = re.compile(r"usage limit|exhausted your quota|quota (?:exceeded|exhausted|reached)|RESOURCE_EXHAUSTED", re.I)
# Before this version `agy acp` goes on with conversations that another process left in the middle of a turn.
FORKS_FROM = (1, 5, 28)
FORK_S = 60
# bb waits 8 seconds for a title: this one takes about 4 with agy's start, the larger ones up to 8.
ASK_MODEL = "gemini-4-hydrogen-low"
# Google's image model is out of capacity for seconds at a time.
IMAGE_BUSY = "No capacity"
# agy reads an agent only from .agents/agents/<name>.md in a folder it is given.
HELPERS = os.path.join(STATE, "agy")
SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def choices():
    """The models an ACP client can pick from, each name with its effort in it; the empty one is agy's own choice."""
    p = subprocess.run(["agy", "models"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    listed = [tuple(line.split("\t")) for line in p.stdout.splitlines() if "\t" in line]
    return {"models": [(None, "Default")] + listed, "model": None, "efforts": (), "effort": None}


def version():
    return subprocess.run(["agy", "--version"], capture_output=True, text=True).stdout.split()[-1]


def signed_out():
    """The command that signs in, when agy says nobody is."""
    p = subprocess.run(["agy", "models"], capture_output=True, text=True, stdin=subprocess.DEVNULL, env=passed())
    return "agy login" if "Please sign in" in p.stdout + p.stderr else None


def passed():
    """The caller's variables that agy gets."""
    # agy reads a sign-in made over SSH only when it sees the SSH session, hence the SSH pair; the version check makes
    # agy compact early with the last one.
    names = ("HOME", "PATH", "USER", "SSH_CONNECTION", "SSH_CLIENT", "AGY_CLI_AUTO_COMPACT_OVERRIDE")
    return {k: os.environ[k] for k in names if k in os.environ}


def effort(wanted, model):
    """The effort of a run that another vendor's run starts. agy's model names end in one, and it refuses another beside
    them; its default model stops at xhigh."""
    return None if model else {"max": "xhigh", "ultra": "xhigh"}.get(wanted, wanted)


def forks():
    return tuple(int(n) for n in re.findall(r"\d+", version())[:3]) >= FORKS_FROM


def fork(sid, workdir):
    """The id of a new conversation that has what this one holds now, also in the middle of its turn. agy's own ACP
    server makes it, the only place where its CLI does that without a terminal."""
    asked = [("initialize", {"protocolVersion": 1, "clientCapabilities": {}}),
             ("session/fork", {"sessionId": sid, "cwd": workdir, "mcpServers": []})]
    p = subprocess.Popen(["agy", "acp", "--include-default-customizations=false"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, cwd=workdir, env=passed())
    late = threading.Timer(FORK_S, p.kill)
    late.start()
    try:
        for method, params in asked:
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": method, "method": method, "params": params}) + "\n")
            p.stdin.flush()
            answer = next((m for m in map(json.loads, p.stdout) if m.get("id") == method and "method" not in m), {})
            if "result" not in answer:
                raise RuntimeError("agy: %s: %s" % (method, (answer.get("error") or {}).get("message") or "no answer"))
        # Its end, not a kill: it finishes writing the copy.
        p.stdin.close()
        p.wait()
    finally:
        late.cancel()
        p.kill()
        p.wait()
    return answer["result"]["sessionId"]


def session_path(workdir, sid):
    """The conversation's per-call transcript under the person's agy home, or None."""
    if not sid or not SESSION_ID.fullmatch(sid):
        return None
    path = os.path.join(os.environ["HOME"], ".gemini", "antigravity-cli", "brain", sid, ".system_generated", "logs",
                        "transcript_full.jsonl")
    return path if os.path.exists(path) else None


def agent_name(run):
    """One name per label, unlike any agent the person or the task folder has."""
    return "fh-" + hashlib.sha1(run.run_dir.encode()).hexdigest()[:10]


def write_agent(folder, name, description, prompt, more=""):
    """An agent with none of agy's own prompt, tools or customizations."""
    path = os.path.join(folder, ".agents", "agents", name + ".md")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Whole at any time: two calls can write the same agent at once.
    with open("%s.%d.tmp" % (path, os.getpid()), "w") as f:
        f.write("---\nname: %s\ndescription: %s\nmainAgent: true\nsubagent: false\nexcludeDefaultComponents: true\n"
                "inheritCustomizations: false\n%s---\n%s" % (name, description, more, prompt))
    os.replace(f.name, path)


def setup(run):
    """Write the agent file."""
    # In the run's own folder, which --add-dir names: nothing is written to the task folder or to ~/.gemini.
    write_agent(run.run_dir, agent_name(run), "One-tool coding agent of a bitless run.", run.prompt)


def command(run, resume):
    """argv and env of `agy acp`; the conversation and the messages go through Live."""
    return ["agy", "acp", "--agent", agent_name(run), "--add-dir", run.run_dir,
            "--include-default-customizations=false"], passed()


class Live:
    """One `agy acp` process: JSON-RPC on its standard input and output, one conversation in it. agy takes a message while a
    command runs and gives it to the model with the command's result. One that comes while the model thinks or writes would
    wait for the end of that step, so the step is dropped for it."""
    # A message that waits here starts the next prompt within the turn, so none is left at the turn's end.
    GOES_ON = False

    def __init__(self, run, send, resume):
        self.run, self.resume, self.window = run, resume, None
        self.write = lambda **message: send(dict(message, jsonrpc="2.0"))
        self.sid = run.sid
        self.pictures = os.path.join(run.run_dir, "pictures.json")
        # The message that starts the turn, and whether the conversation is open for it.
        self.first, self.ready = None, False
        # What takes the answer to each request; the prompts without an answer, oldest first, with their messages; the
        # last one that was answered while a later one went on.
        self.asked, self.after, self.open_prompts, self.passed = 0, {}, {}, None
        # Messages agy was not given yet; the ids of those it was given and has not saved; how many it has saved.
        self.waiting, self.unsaved, self.saved = [], [], 0
        # The commands that run; the id of the message whose text comes in; when the step in progress was cancelled; whether
        # the person stopped it; whether agy refused a message, and gets none before the prompt in progress has its answer.
        self.calls, self.message, self.cancelled, self.stopped, self.refused = set(), None, 0, False, False
        # Whether the last thing agy said is that a model call failed.
        self.failed = False
        self.leave_pictures()
        self.ask("initialize", self.open, protocolVersion=1, clientCapabilities={})

    def ask(self, method, then, **params):
        """Send a request, whose result goes to `then`; an error ends the turn."""
        self.asked += 1
        self.after[self.asked] = then
        self.write(id=self.asked, method=method, params=params)
        return []

    def open(self, result):
        """Start or resume the conversation; a fork's first turn resumes the one made for it."""
        sid = self.sid if self.resume else self.run.fork
        env = dict(self.run.server_env, FH_PICTURES=self.pictures)
        # Not in the agent file, whose servers `agy acp` leaves out. The folder is the run's, as agy loads what is in it.
        server = {"name": "fh", "command": PYTHON, "args": ["-I", os.path.join(HERE, "bash_server.py")],
                  "env": [{"name": k, "value": v} for k, v in env.items()]}
        return self.ask("session/resume" if sid else "session/new", self.opened, cwd=self.run.run_dir,
                        mcpServers=[server], **{"sessionId": sid} if sid else {})

    def opened(self, result):
        self.sid = result["sessionId"]
        self.saved = len(prompts(session_path(None, self.sid)))
        model, own = self.run.model, (result.get("models") or {}).get("currentModelId")
        if self.run.effort and own and not model:
            # Its model names end in their effort.
            model = "%s-%s" % (own.rpartition("-")[0], self.run.effort)
        return self.ask("session/set_model", self.start, sessionId=self.sid, modelId=model) if model else self.start({})

    def start(self, result):
        self.ready = True
        # None after a stop that came before the conversation was open: its task is not started any more.
        return self.begin(*self.first) if self.first else []

    def begin(self, text, mid):
        self.first, self.stopped = (text, mid), False
        if self.ready:
            self.prompt(blocks(text), mid)
        return []

    def prompt(self, content, mid):
        self.open_prompts[self.asked + 1] = mid, content
        self.unsaved += [mid] * bool(mid)
        self.ask("session/prompt", None, sessionId=self.sid, prompt=content)

    def say(self, text, mid):
        self.waiting.append((blocks(text), mid))
        self.go_on()

    def go_on(self):
        """Give agy what waits for it: at the end of a turn, or while a command runs. It takes one such message at a time."""
        ending = time.time() - self.cancelled < CANCEL_S
        if self.stopped:
            return
        if self.calls and len(self.open_prompts) == 1 and not ending:
            pictures = self.take_pictures()
            if pictures or self.waiting and not self.refused:
                self.prompt(*(pictures, None) if pictures else self.waiting.pop(0))
        elif self.waiting and not self.open_prompts:
            self.prompt(*self.waiting.pop(0))
        elif self.waiting and not self.calls and not self.unsaved and not ending:
            self.cancel()

    def take_pictures(self):
        """The message with the pictures of a result that waits for it. The bash server may give up on them at any time."""
        with contextlib.suppress(FileNotFoundError):
            os.rename(self.pictures, self.pictures + TAKEN)
            with open(self.pictures + TAKEN) as f:
                return blocks(PICTURES) + json.load(f)

    def leave_pictures(self):
        for end in ("", TAKEN, REFUSED):
            with contextlib.suppress(FileNotFoundError):
                os.remove(self.pictures + end)

    def cancel(self):
        self.cancelled = time.time()
        self.write(method="session/cancel", params={"sessionId": self.sid})

    def interrupt(self):
        self.first, self.waiting, self.stopped = None, [], True
        if self.sid:
            self.cancel()

    def hurry(self, mid):
        pass

    def partial(self, e):
        """Whether the line stays out of the turn's output: a piece of a thought, or an answer that does not end the turn."""
        return ((e.get("params") or {}).get("update") or {}).get("sessionUpdate") == "agent_thought_chunk" or (
            "method" not in e and e.get("id") is not None and e["id"] == self.passed)

    def read(self, e):
        """What one line of output says, in the words of claude.Live.read; without a line, what the transcript has by now.
        cut is the end of a step that was dropped for a message."""
        method, p = e.get("method"), e.get("params") or {}
        said = self.look()
        if method == "session/request_permission":
            kind = "allow_once" if (p.get("toolCall") or {}).get("name") == TOOL else "reject_once"
            chosen = next((o["optionId"] for o in p.get("options") or [] if o.get("kind") == kind), None)
            self.write(id=e["id"], result={"outcome": {"outcome": "selected", "optionId": chosen} if chosen else {
                "outcome": "cancelled"}})
        elif method and "id" in e:
            self.write(id=e["id"], error={"code": -32601, "message": "not supported by this client"})
        elif method == "session/update":
            said += self.update(p.get("update") or {})
        elif e.get("id") in self.open_prompts:
            said += self.answered(e)
        elif e.get("id") in self.after:
            then = self.after.pop(e["id"])
            said += [("end", False)] if "error" in e else then(e.get("result") or {})
        self.go_on()
        return said

    def look(self):
        """The messages that the transcript has by now: agy says nothing when it takes one."""
        if not self.unsaved:
            return []
        steps = prompts(session_path(None, self.sid))[self.saved:]
        self.saved += len(steps)
        fresh = sum(not e.get("media") for e in steps)
        said, self.unsaved = self.unsaved[:fresh], self.unsaved[fresh:]
        return [("read", mid) for mid in said]

    def answered(self, e):
        """agy answers a prompt at the turn's end, or as soon as it has taken the next one."""
        mid, content = self.open_prompts.pop(e["id"])
        self.after.pop(e["id"])
        refused = "error" in e and mid in self.unsaved
        if refused:
            self.unsaved.remove(mid)
        # What was cancelled, or refused a message, was the prompt before the one that goes on.
        self.cancelled = 0
        if self.open_prompts:
            self.passed = e["id"]
            if refused:
                self.waiting.insert(0, (content, mid))
            elif "error" in e and not mid:
                with contextlib.suppress(FileNotFoundError):
                    os.rename(self.pictures + TAKEN, self.pictures + REFUSED)
            elif None in [m for m, _ in self.open_prompts.values()]:
                # The result may follow them.
                with contextlib.suppress(FileNotFoundError):
                    os.remove(self.pictures + TAKEN)
            self.refused = self.refused or refused
            return []
        self.refused = False
        dropped, self.calls = self.calls, set()
        self.leave_pictures()
        failed, self.failed = self.failed or "error" in e, False
        if self.waiting and not failed and not self.stopped:
            # go_on() gives it what waits.
            return [("result", call, "") for call in dropped] + [("cut",)]
        # The wrapper still has those that a failure or a stop leaves, in their order.
        self.waiting = []
        return [("end", (e.get("result") or {}).get("stopReason") == "cancelled")]

    def update(self, u):
        kind, text = u.get("sessionUpdate"), (u.get("content") or {}).get("text") if isinstance(u.get("content"), dict) else None
        if kind in ("agent_message_chunk", "agent_thought_chunk") and text:
            mid = "%s-%s" % (self.sid, u.get("messageId"))
            if kind == "agent_thought_chunk":
                return [("thought", mid, text)]
            new, self.message = self.message != mid, mid
            # The driver tells a failure itself, from result().
            self.failed = bool(new and FAILED.fullmatch(text))
            return [] if self.failed else [("text", mid, text)]
        if kind == "tool_call" and u.get("name") == TOOL:
            self.calls.add(u["toolCallId"])
            self.failed = False
            return [("call", u["toolCallId"], u.get("rawInput") or {})]
        if kind == "tool_call_update" and u.get("status") in ("completed", "failed") and u.get("toolCallId") in self.calls:
            self.calls.discard(u["toolCallId"])
            return [("result", u["toolCallId"], str(u.get("rawOutput") or ""))]
        if kind == "usage_update":
            self.window = u.get("size") or self.window
        return []


def blocks(text):
    """A message for agy. After a space, one that starts with a slash is no command of its own."""
    text = text.replace("\0", "")
    return [{"type": "text", "text": " " + text if text.startswith("/") else text}]


def hand_over(pictures, called, dropped):
    """Have the wrapper send the pictures of a command's result as a message, before the bash server gives agy the result:
    the model then gets both at once. What the result is to say when that failed. agy made the call at `called`, and
    `dropped` tells whether it gave up on it."""
    path = os.environ["FH_PICTURES"]
    with open(path + ".tmp", "w") as f:
        json.dump(pictures, f)
    os.rename(path + ".tmp", path)
    until = min(time.time() + PICTURES_S, called + CALL_S + PICTURES_S + 5)
    # In this order: the wrapper renames the first to the second when it takes them.
    while os.path.exists(path) or os.path.exists(path + TAKEN):
        if time.time() > until or dropped():
            break
        time.sleep(0.02)
    lost = False
    for end in ("", TAKEN, REFUSED):
        with contextlib.suppress(FileNotFoundError):
            os.remove(path + end)
            lost = True
    return "\n[if the pictures do not follow, they were lost: run view again]" if lost else ""


def ask(prompt, model):
    """argv and env that answer one prompt. agy keeps a conversation of it, as it has no switch against that."""
    write_agent(HELPERS, "fh-ask", "Answers one prompt of `bitless ask`.", "Reply with the answer only.\n")
    return ["agy", "--agent", "fh-ask", "--add-dir", HELPERS, "--model", ASK_MODEL,
            "--disable-slash-commands", "--print=" + prompt], passed()


def image(prompt, refs):
    """argv and env that make one picture; agy saves it in the conversation's folder."""
    write_agent(HELPERS, "fh-image", "Makes one picture for bitless's `image` command.",
                "Call generate_image once. Its Prompt is the user's text exactly as written, without the list of reference "
                "images; those go in ImagePaths. An aspect ratio the text names also goes in AspectRatio. Then reply with "
                "the word done, or, if the call failed, with the reason.\n", "tools:\n  - generate_image\n")
    listed = "\n\nReference images:\n" + "\n".join(refs) if refs else ""
    return ["agy", "--agent", "fh-image", "--add-dir", HELPERS, "--model", ASK_MODEL,
            "--output-format", "stream-json", "--disable-slash-commands", "--print=" + prompt + listed], passed()


def image_result(out):
    """The picture's file, or None and why there is none."""
    sid, said, failed = None, None, None
    for line in out.splitlines():
        e = json.loads(line) if line.startswith("{") else {}
        sid = e.get("conversation_id") or sid
        error = ((e.get("step_update") or {}).get("tool_info") or {}).get("error") or {}
        failed = error.get("message") or failed
        if e.get("event") == "result":
            said = e["result"].get("error") or e["result"].get("response")
    folder = os.path.join(os.environ["HOME"], ".gemini", "antigravity-cli", "brain", sid or "-")
    made = [f for kind in ("jpg", "jpeg", "png", "webp") for f in glob.glob(os.path.join(folder, "*." + kind))]
    return max(made, key=os.path.getmtime, default=None), failed or said


def quota():
    """The plan's quota groups, as `agy usage --json` prints them."""
    p = subprocess.run(["agy", "usage", "--json"], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    return {"groups": json.loads(p.stdout)["command"]["data"]["groups"]}


def plan_reset(model=None):
    """When the plan's exhausted quota resets, from `agy usage` (one row per quota: group, name, share left, reset
    time), scoped to the model's quota group when present; None when no matching row is at zero with a future reset."""
    try:
        p = subprocess.run(["agy", "usage"], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    family = next((k for k in ("gemini", "claude", "gpt") if model and k in model.lower()), None)
    now, groups, exhausted = datetime.now().astimezone(), set(), []
    for row in p.stdout.splitlines():
        cells = [c.strip() for c in row.split("\t")]
        if len(cells) < 4:
            continue
        group = cells[0].lower()
        groups.add(group)
        if cells[-2] != "0%":
            continue
        try:
            at = datetime.fromisoformat(cells[-1].replace("Z", "+00:00"))
        except ValueError:
            continue
        if at.tzinfo and at > now:
            exhausted.append((group, at.astimezone()))
    if family and any(family in g for g in groups):
        found = [at for g, at in exhausted if family in g]
    else:
        found = [at for _, at in exhausted]
    return max(found) if found else None


def result(out, session=None, model=None):
    """One turn's output: whether the turn ended, the reply, a failure, a usage limit and its reset time, and the
    conversation id. agy ends a turn whose model call failed like any other, with the failure as its last message; its
    transcript has a step for each message of the model's, and none for that one."""
    last = said = message = sid = None
    calls = 0
    for e in ctx.jsonl(out):
        p = e.get("params") or {}
        u, answer = p.get("update") or {}, e.get("result") or {}
        sid = p.get("sessionId") or answer.get("sessionId") or sid
        if e.get("cut"):
            # The turn went on with a message.
            last = said = None
        elif "method" not in e and ("error" in e or "stopReason" in answer):
            last = e
        elif u.get("sessionUpdate") == "agent_message_chunk":
            text = (u.get("content") or {}).get("text") or ""
            said = said + text if said and message == u.get("messageId") else text
            message = u.get("messageId")
        elif u.get("sessionUpdate") == "tool_call":
            said, calls = None, calls + 1
    if last is None:
        return {"ended": False, "reply": None, "error": None, "limit": False, "reset_at": None, "session": sid,
                "turns": calls, "stop": None}
    stop, failed = (last.get("result") or {}).get("stopReason"), FAILED.fullmatch(said or "")
    wrote = {"step-%s" % s.get("step_index") for s in ctx.jsonl(session) if s.get("type") == "PLANNER_RESPONSE"} if failed else ()
    failed = failed.group(1).strip() if failed and message not in wrote else None
    # What the model wrote before it was stopped is no reply.
    said = None if stop == "cancelled" else said
    if "error" in last:
        failed = (last["error"] or {}).get("message") or "agy failed"
    elif not failed and stop != "cancelled" and not (said or "").strip():
        failed = "agy ended without a reply (%s)" % stop
    limit = bool(failed and LIMIT.search(failed))
    return {"ended": True, "reply": failed or said, "error": bool(failed), "limit": limit,
            "reset_at": plan_reset(model) if limit else None, "session": sid, "turns": calls,
            "stop": "failed" if failed else stop}


def calls(path):
    """The steps that were model calls: each carries its own token counts. A compaction names no model and takes the one
    of the call before it."""
    found, model = [], None
    for e in ctx.jsonl(path):
        if isinstance(e.get("input_tokens"), int):
            model = e.get("model") or model
            found.append(dict(e, model=model))
    return found


def price(e):
    """One model call's cost in USD, or None for a model without a price here. Its name ends in its effort."""
    rates = PRICES.get(str(e["model"]).rpartition("-")[0])
    tokens = (e["input_tokens"], e.get("cache_read_tokens") or 0, e.get("output_tokens") or 0)
    return rates and sum(n * rate for n, rate in zip(tokens, rates)) / 1e6


def usage(transcript, earlier=(), digits=2):
    """Context size at the last model call in the transcript (its input and cached tokens), and over it and the label's
    earlier conversations: the cost of all calls as footer text, and their input (cached included), cached and output
    token totals."""
    found = calls(transcript)
    if not found:
        return None
    context = found[-1]["input_tokens"] + (found[-1].get("cache_read_tokens") or 0)
    found = [e for path in earlier for e in calls(path)] + found
    cached = sum(e.get("cache_read_tokens") or 0 for e in found)
    return (context, limits.spent([price(e) for e in found], digits=digits),
            (sum(e["input_tokens"] for e in found) + cached, cached, sum(e.get("output_tokens") or 0 for e in found)))


def turns(session):
    """The model's calls in the transcript."""
    return len(calls(session))


def prompts(session):
    """The steps of the transcript that are messages to the model."""
    return [e for e in ctx.jsonl(session) if e.get("type") == "USER_INPUT"]


def message(e):
    """The text of a message's step."""
    m = REQUEST.search(e.get("content") or "")
    return m.group(1) if m else e.get("content") or ""


def user_turns(session):
    """Persisted user prompts in the transcript, without those that only bring a result's pictures."""
    return sum(not e.get("media") for e in prompts(session))


def cost(outs, sessions):
    return limits.plan_cost(usage, sessions)


def whole(path, base=None):
    """The transcript's steps, after a fork's part of the conversation it was made from: agy numbers the fork's own steps
    from there on, and has only those in its transcript."""
    own = ctx.jsonl(path)
    first = own[0].get("step_index") or 0 if own else 0
    return ([e for e in ctx.jsonl(base or ctx.BASE) if (e.get("step_index") or 0) < first] if first else []) + own


def rows(path):
    """The live conversation as ctx.py's rows, oldest first: the transcript's steps from its last compaction on,
    whose summary is the first row. A call's arguments other than the command are agy's own and left out."""
    steps = whole(path)
    cut = max([i for i, e in enumerate(steps) if e.get("type") == "CHECKPOINT"] or [0])
    out, pending = [], []
    for e in steps[cut:]:
        t, rid, content = e.get("type"), "s%s" % e.get("step_index"), e.get("content") or ""
        if t == "USER_INPUT":
            seen = next((r for r in reversed(out) if r["role"] == "tool_result"), None) if e.get("media") else None
            if seen:
                images = [{"type": "image"}] * len(e["media"])
                seen["content"] = ctx.flat([{"type": "text", "text": seen["content"]}] + images)
            else:
                out.append({"id": rid, "role": "user", "content": message(e)})
        elif t == "CHECKPOINT":
            out.append({"id": rid, "role": "system", "content": content})
        elif t == "PLANNER_RESPONSE":
            found = [(c.get("args") or {}).get("command") for c in e.get("tool_calls") or []]
            found = [(rid + "_%d" % n, c if isinstance(c, str) else json.dumps(c)) for n, c in enumerate(found)]
            pending = [cid for cid, _ in found]
            out.append({"id": rid, "role": "assistant", "text": content.strip("\n"), "calls": found})
        elif t == "GENERIC" and pending:
            out.append({"id": rid, "role": "tool_result", "call": pending.pop(0), "content": HEADER.sub("", content)})
    return out
