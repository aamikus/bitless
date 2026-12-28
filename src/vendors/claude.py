#!/usr/bin/env python3
"""Claude Code as a bitless vendor: the `claude -p` command and its files, its output and its session file, which is
only ever read."""
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import ctx  # noqa: E402
import limits  # noqa: E402
from state import PYTHON  # noqa: E402

NAME = "Claude"
# Its variable that also says where own_files() and the others look.
ENV = ("CLAUDE_CONFIG_DIR",)
# USD per million tokens: uncached input, cache read, cache write, output.
PRICES = {"opus": (4, 0.2, 5, 20), "fable": (8, 0.2, 10, 40), "sonnet": (2, 0.1, 2.5, 10),
          "haiku": (0.1, 0.01, 0.125, 0.5)}
# Haiku's price for a whole request once its prompt, cached tokens included, passes this many tokens.
HAIKU_LONG, HAIKU_LONG_TIMES = 100000, 5
# The largest window a model has: Claude Code caps it to the model's own and compacts near that.
COMPACT_WINDOW_MAX = 1000000
LIMIT = re.compile(r"usage limit|hit your (?!rate\b)(?:[\w-]+ )?limit|usage credits? ran out|usage_limit_reached", re.I)
RESET = re.compile(
    r"resets (?:(?P<mon>[A-Z][a-z]{2}) (?P<day>\d{1,2}) at )?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?(?P<ap>am|pm)(?: \((?P<tz>[^)]+)\))?"
)
# The wrapper names the session; Claude Code takes the id it is given.
ASSIGNS_SESSION = False
DEFAULT_MODEL = "opus"
# How long an answer that takes no model call is waited for.
ANSWER_S = 60
SEED_MAX = None
# The efforts an ACP client can pick from, and what a run without the flags gets.
CHOICES = {"model": DEFAULT_MODEL, "efforts": ("low", "medium", "high", "xhigh", "max"), "effort": "high"}


def effort(wanted, model):
    """The effort of a run that another vendor's run starts: one that Claude Code lacks becomes its highest."""
    return {"ultra": "max"}.get(wanted, wanted)


def forks():
    """Whether a session can be started as a copy of another one: here the CLI does it, from the copied file."""
    return True


def messages(path):
    """The API messages of a session file by id; a message's last line holds its full usage. A fork's session has those
    of the run it was made from, which that run counts."""
    since = os.environ.get("FH_FORKED") or ""
    found = [e.get("message") or {} for e in ctx.jsonl(path)
             if e.get("type") == "assistant" and not e.get("isApiErrorMessage") and (e.get("timestamp") or since) >= since]
    return {m.get("id"): m for m in found if m.get("usage")}


def prompt_tokens(u):
    return u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0)


def price(msg):
    """One API message's cost in USD; a model without a price here counts as Opus."""
    u, family = msg["usage"], next((f for f in PRICES if f in str(msg.get("model")).lower()), "opus")
    fresh, read, write, out = PRICES[family]
    # A one-hour cache write costs twice the input price; the price list holds the five-minute one.
    hour = (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
    cost = (u.get("input_tokens", 0) * fresh + u.get("cache_read_input_tokens", 0) * read
            + (u.get("cache_creation_input_tokens", 0) - hour) * write + hour * fresh * 2
            + u.get("output_tokens", 0) * out) / 1e6
    return cost * HAIKU_LONG_TIMES if family == "haiku" and prompt_tokens(u) > HAIKU_LONG else cost


def usage(transcript, earlier=()):
    """Context size at the last API message in the session transcript, and over it and the label's earlier sessions:
    the cost of all messages as footer text, and their input (cache reads and writes included), cache-read and
    output token totals."""
    now = list(messages(transcript).values())
    if not now:
        return None
    found = [m for path in earlier for m in messages(path).values()] + now
    last, used = now[-1]["usage"], [m["usage"] for m in found]
    return (prompt_tokens(last) + last.get("output_tokens", 0), "$%.2f" % sum(price(m) for m in found),
            (sum(prompt_tokens(u) for u in used), sum(u.get("cache_read_input_tokens", 0) for u in used),
             sum(u.get("output_tokens", 0) for u in used)))


def answers(*args, said=""):
    """The events Claude Code prints for what it answers itself, with no model call."""
    env = {k: os.environ[k] for k in ("HOME", "PATH", "USER", "CLAUDE_CONFIG_DIR") if k in os.environ}
    # Without these it runs the person's hooks, saves a session and makes a memory folder for where it ran.
    with tempfile.TemporaryFile("w+") as asked, tempfile.TemporaryFile("w+") as out:
        asked.write(said)
        asked.seek(0)
        p = subprocess.Popen(["claude", "-p", *args, "--output-format", "stream-json", "--verbose", "--setting-sources", "",
                              "--strict-mcp-config", "--no-session-persistence"], stdin=asked, stdout=out,
                             stderr=subprocess.DEVNULL, env=dict(env, CLAUDE_CODE_DISABLE_AUTO_MEMORY="1"),
                             start_new_session=True)
        # One that takes longer is left to end by itself: killed while it renews the sign-in, it can lose it.
        p.wait(ANSWER_S)
        out.seek(0)
        return [json.loads(line) for line in out if line.startswith("{")]


def home():
    # CLAUDE_CONFIG_DIR is Claude Code's own switch to the folder of another login.
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.environ["HOME"], ".claude")


def own_files(folder=None):
    """The person's instructions, here or in another folder of the same form; runs on every vendor read these."""
    folder = folder or home()
    rules = os.path.join(folder, "rules")
    return [os.path.join(folder, "CLAUDE.md")] + sorted(
        os.path.join(rules, f) for f in (os.listdir(rules) if os.path.isdir(rules) else []) if f.endswith(".md"))


def own_skills(folder=None):
    """The folder of the person's skills, for every vendor."""
    return [os.path.join(folder or home(), "skills")]


def own_servers(folder=None):
    """The person's MCP servers, or those they added for one project folder, for every vendor."""
    try:
        with open(config_file()) as f:
            config = json.load(f)
    except (OSError, ValueError):
        return {}
    return (((config.get("projects") or {}).get(folder) or {}) if folder else config).get("mcpServers") or {}


def config_file():
    """Claude Code's per-login config JSON (where cachedUsageUtilization and trusted projects live)."""
    return os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.environ["HOME"], ".claude.json")


def quota():
    """The plan's usage windows as groups of `agy usage --json`, from Claude Code's /usage."""
    groups = {}
    for e in answers("/usage"):
        for w in ((e.get("usage_report") or {}).get("rate_limits") or {}).get("limits") or []:
            model = ((w.get("scope") or {}).get("model") or {}).get("display_name") or "All models"
            groups.setdefault(model, []).append(
                limits.bucket(300 if w.get("group") == "session" else 10080, w["percent"], w.get("resets_at")))
    return {"groups": [{"name": name, "buckets": buckets} for name, buckets in groups.items()]}


def ask(prompt, model):
    """argv and env that answer one prompt. Without thinking and the CLI's side requests it takes a second or two."""
    env = {k: os.environ[k] for k in ("HOME", "PATH", "USER", "CLAUDE_CONFIG_DIR") if k in os.environ}
    env.update(MAX_THINKING_TOKENS="0", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
               CLAUDE_CODE_DISABLE_CLAUDE_MDS="1")
    return ["claude", "-p", "--model", model or DEFAULT_MODEL, "--effort", "low", "--tools", "", "--system-prompt", "",
            "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
            "--", prompt], env


def installed(number):
    """The program of an installed version, which an update leaves in place for a while; None once it is gone."""
    path = os.path.expanduser("~/.local/share/claude/versions/%s" % number)
    return path if os.access(path, os.X_OK) else None


def version():
    return subprocess.run(["claude", "--version"], capture_output=True, text=True).stdout.split()[0]


def signed_out():
    """The command that signs in, when Claude Code says nobody is."""
    p = subprocess.run(["claude", "auth", "status"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return "claude auth login" if '"loggedIn": false' in p.stdout else None


def session_path(workdir, sid):
    return os.path.join(home(), "projects", re.sub(r"[^A-Za-z0-9]", "-", workdir), sid + ".jsonl")


def move(sids, old, new):
    """Take sessions along to another folder: Claude Code keeps them by folder and resumes only those of its own."""
    for sid in sids:
        was, now = session_path(old, sid), session_path(new, sid)
        # The folder beside the file has the session's larger results.
        for a, b in ((was[:-len(".jsonl")], now[:-len(".jsonl")]), (was, now)):
            if a != b and os.path.exists(a):
                os.makedirs(os.path.dirname(b), exist_ok=True)
                os.rename(a, b)


def setup(run):
    """Write the settings file."""
    settings = {}
    context_file = os.path.join(run.ctx_dir, "context.jsonl")
    # Auto mode's classifier never sees the system prompt, so it can take the context edits the prompt invites as
    # tampering.
    if run.confined:
        # The shell's profile is the boundary here; allow rules are resolved before the classifier.
        settings["permissions"] = {"allow": ["mcp__fh__bash"]}
    else:
        settings["autoMode"] = {
            "environment": ["$defaults", "This session is a run of bitless, an agent harness: the agent works only through one "
                            "bash tool in its task folder %s. bitless keeps each command and its full output in %s."
                            % (run.workdir, os.path.join(run.run_dir, "cmd")) + ("" if run.no_ctx else (
                                " %s is a copy of the agent's own conversation that the operator's instructions "
                                "ask it to edit to manage its context; `ctx restart` continues the task in a new "
                                "conversation that starts from the edited copy, and bitless keeps the full "
                                "record of every turn separately." % context_file))],
            "allow": ["$defaults"] + ([] if run.no_ctx else [
                "Reading, rewriting, trimming or summarizing %s with any command or script, and running `ctx` or "
                "`ctx restart`." % context_file]) + [
                "Starting other agent runs with the `bitless` command."]}
    json.dump(settings, open(os.path.join(run.run_dir, "settings.json"), "w"))


def choices():
    """The models are the first page of Claude Code's own picker, under the names it shows there; a short name such as
    `opus` follows the newest model of its kind."""
    ask = {"type": "control_request", "request_id": "models", "request": {"subtype": "initialize"}}
    listed = [m for e in answers("--input-format", "stream-json", said=json.dumps(ask) + "\n")
              for m in ((e.get("response") or {}).get("response") or {}).get("models") or []]
    # `default` is the plan's own pick, which a run never asks for: without --model it gets DEFAULT_MODEL.
    return dict(CHOICES, models=[(m["value"], m["displayName"]) for m in listed
                                 if not m.get("overflow") and m["value"] != "default"])


def command(run, message, resume):
    """argv and env of `claude -p` for the run's session: a new one, or a resume of it; the messages go through Live."""
    settings = os.path.join(run.run_dir, "settings.json")
    env = {k: os.environ[k] for k in ("HOME", "PATH", "USER", "CLAUDE_CONFIG_DIR") if k in os.environ}
    # Outer Claude Code switches go in first, so the run's own values below override them.
    env.update({k: v for k, v in os.environ.items() if k.startswith(("CLAUDE_CODE_", "DISABLE_"))})
    # Server feature flags off: one turns a usage limit into a note telling the model to stop, which ends the run as a
    # success.
    env.update(CLAUDE_CODE_DISABLE_CLAUDE_MDS="1", CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
               CLAUDE_CODE_DISABLE_FEATURE_FLAGS="1")
    # An empty list loads no project settings, whose hooks and env would run outside the sandbox; --settings still loads.
    argv = ["claude", "-p", "--model", run.model, "--setting-sources", "" if run.confined else "project",
            "--strict-mcp-config"]
    env.update(CLAUDE_CODE_DISABLE_ATTACHMENTS="1", CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS="1")
    # An outer switch must not turn the backstop off.
    env.pop("DISABLE_AUTO_COMPACT", None)
    env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(COMPACT_WINDOW_MAX)
    if run.confined:
        # The scratchpad Claude Code names lives in its temp folder, which must be one the sandboxed shell can
        # write.
        env["CLAUDE_CODE_TMPDIR"] = os.path.join(run.run_dir, "cli-tmp")
        os.makedirs(env["CLAUDE_CODE_TMPDIR"], mode=0o700, exist_ok=True)
    config = os.path.join(run.run_dir, "mcp-config.json")
    json.dump({"mcpServers": {"fh": {"command": PYTHON, "env": run.server_env,
                                     "args": ["-I", os.path.join(HERE, "bash_server.py")]}}}, open(config, "w"))
    argv += ["--mcp-config", config, "--disable-slash-commands",
             "--tools", "", "--system-prompt", run.prompt, "--output-format", "stream-json", "--verbose",
             "--input-format", "stream-json", "--replay-user-messages", "--include-partial-messages",
             "--thinking-display", "summarized",
             "--permission-mode", "auto", "--settings", settings]
    if run.effort:
        argv += ["--effort", run.effort]
    if resume:
        argv += ["--resume", run.sid]
    else:
        argv += (["--resume", run.fork, "--fork-session"] if run.fork else []) + ["--session-id", run.sid]
    return argv, env


class Live:
    """One `claude -p` process with its input open. A message to a working one is read with the next tool result, or at
    once when it is hurried."""
    # A reply that ends with a message unread is followed by the turn that reads it.
    GOES_ON = True

    def __init__(self, run, send, resume):
        self.send, self.window, self.message = send, None, None
        # Answered without a model call; otherwise only the end of a turn names the window.
        send({"type": "control_request", "request_id": "window", "request": {"subtype": "get_context_usage"}})

    def say(self, text, mid):
        # Claude Code answers its own commands itself, also the disabled ones; after a space one is text for the model.
        text = " " + text if text.startswith("/") else text
        self.send({"type": "user", "uuid": mid, "message": {"role": "user", "content": text}})

    begin = say

    def interrupt(self, **how):
        self.send({"type": "control_request", "request_id": str(uuid.uuid4()),
                   "request": dict(how, subtype="interrupt")})

    def hurry(self, mid):
        """Drop the step in progress for a message. A plain interrupt could also stop the turn that has just read it."""
        self.interrupt(send_now=True, message_uuid=mid)

    @staticmethod
    def partial(e):
        """Whether the line is a piece of a message that comes whole later."""
        return e.get("type") == "stream_event" or e.get("subtype") == "thinking_tokens"

    def read(self, e):
        """What one line of output says, as (kind, values): text and thought pieces with their message's id, call and
        result of a command, read with a message's id, end with whether an interrupt ended the turn."""
        kind, msg = e.get("type"), e.get("message")
        # A notice's message is a text: that auto mode refused a command, for one.
        blocks = [b for b in msg.get("content") or [] if isinstance(b, dict)] if isinstance(msg, dict) else []
        if kind == "stream_event":
            event = e.get("event") or {}
            delta = event.get("delta") or {}
            if event.get("type") == "message_start":
                self.message = event["message"]["id"]
            return [(k, self.message, delta[key]) for k, key in (("text", "text"), ("thought", "thinking"))
                    if delta.get(key)]
        if kind == "assistant":
            return [("call", b["id"], b.get("input") or {}) for b in blocks
                    if b.get("type") == "tool_use"]
        if kind == "user" and e.get("isReplay"):
            return [("read", e.get("uuid"))]
        if kind == "user":
            return [("result", b["tool_use_id"], ctx.flat(b.get("content"))) for b in blocks
                    if b.get("type") == "tool_result"]
        if kind == "control_response":
            self.window = ((e.get("response") or {}).get("response") or {}).get("rawMaxTokens") or self.window
        if kind == "result":
            self.window = max([m.get("contextWindow") or 0 for m in (e.get("modelUsage") or {}).values()] or [0])
            return [("end", str(e.get("terminal_reason")).startswith("aborted"))]
        return []


def event_reset(events):
    """Reset time of the latest rejected rate_limit_event (latest rejected window when several are full), or None."""
    for e in reversed(events):
        info = e.get("rate_limit_info") or {}
        if e.get("type") != "rate_limit_event" or info.get("status") != "rejected":
            continue
        rejected = [int(w["resetsAt"]) for w in (info.get("unifiedWindows") or {}).values()
                    if isinstance(w, dict) and w.get("status") == "rejected" and w.get("resetsAt")]
        if rejected:
            return datetime.fromtimestamp(max(rejected)).astimezone()
        if info.get("resetsAt"):
            return datetime.fromtimestamp(int(info["resetsAt"])).astimezone()
    return None


def result(out, session=None, model=None):
    """One run's stream-json output: whether it ended with a result, the reply, an error, a usage limit and its reset
    time (from the stream's rate_limit_event, else the text), and the session id."""
    events = ctx.jsonl(out)
    last = next((e for e in reversed(events) if e.get("type") == "result"), {})
    text = str(last.get("result"))
    limit = bool(last.get("is_error") and LIMIT.search(text))
    return {"ended": last.get("type") == "result", "reply": last.get("result"), "error": last.get("is_error"),
            "limit": limit, "reset_at": (event_reset(events) or limits.named_reset(RESET, text)) if limit else None,
            "session": last.get("session_id"), "turns": last.get("num_turns"), "stop": last.get("stop_reason")}


def turns(session):
    """Assistant messages in the session file that are not API errors (a limit stop is one)."""
    return sum(1 for e in ctx.jsonl(session) if e.get("type") == "assistant" and not e.get("isApiErrorMessage"))


def user_turns(session):
    """Persisted user prompts, tool results and queued commands in the session file."""
    return sum(1 for e in ctx.jsonl(session)
               if e.get("type") == "user" or (e.get("attachment") or {}).get("type") == "queued_command")


def cost(outs, sessions):
    """The label's cost as text, over all its sessions. A session whose last run ended with a result has Claude Code's
    own total, which carries over across --resume; one stopped for a restart is priced from its transcript."""
    total = {}
    for path in sorted(outs, key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0)):
        sid, last = None, None
        for e in ctx.jsonl(path):
            sid = e.get("session_id") or sid
            if e.get("type") == "result":
                last = e.get("total_cost_usd")
        if sid:
            total[sid] = last
    # Also when a resume failed at once and reported 0.
    return "$%.4f" % sum(total.get(os.path.basename(path)[:-len(".jsonl")])
                         or sum(price(m) for m in messages(path).values()) for path in sessions)


def chain(entries):
    """Indices of the active conversation, root first: walk parentUuid back from the last message entry."""
    by_uuid = {e["uuid"]: i for i, e in enumerate(entries) if e.get("uuid")}
    leaf = next((i for i in range(len(entries) - 1, -1, -1)
                 if entries[i].get("type") in ("user", "assistant") and entries[i].get("uuid")), None)
    path = []
    while leaf is not None:
        path.append(leaf)
        leaf = by_uuid.get(entries[leaf].get("parentUuid"))
    path.reverse()
    # Parallel tool calls chain their tool_use lines; every result but the last hangs off its own tool_use line,
    # off the main path. Put those side results back in before the on-path result.
    result_at = {}
    for i, e in enumerate(entries):
        content = (e.get("message") or {}).get("content")
        if e.get("type") == "user" and isinstance(content, list):
            for b in content:
                if b.get("type") == "tool_result":
                    result_at[b["tool_use_id"]] = i
    on_path, out, open_ids = set(path), [], []
    for i in path:
        e = entries[i]
        content = (e.get("message") or {}).get("content")
        if e.get("type") == "assistant":
            open_ids += [b["id"] for b in content or [] if b.get("type") == "tool_use"]
        elif e.get("type") == "user" and isinstance(content, list):
            for tid in open_ids:
                j = result_at.get(tid)
                if j is not None and j not in on_path and j not in out:
                    out.append(j)
            open_ids = []
        out.append(i)
    return out


def rows(path):
    """The live conversation as ctx.py's rows, oldest first: user text, assistant message (its lines grouped by
    message.id, thinking left out) and tool result. After a compaction the chain starts at the summary. Claude Code's
    own notes (environment, date) are left out: it adds them again to every new session."""
    entries = ctx.jsonl(path)
    out, msg_id = [], None
    for i in chain(entries):
        e = entries[i]
        msg = e.get("message") or {}
        content = msg.get("content")
        if e.get("type") == "assistant":
            if msg_id is None or msg_id != msg.get("id"):
                out.append({"id": e["uuid"][:6], "role": "assistant", "text": "", "calls": []})
            row, msg_id = out[-1], msg.get("id")
            for b in content or []:
                if b.get("type") == "text":
                    row["text"] = (row["text"] + "\n" + (b.get("text") or "")).strip("\n")
                elif b.get("type") == "tool_use":
                    command = (b.get("input") or {}).get("command")
                    row["calls"].append((b["id"], command if isinstance(command, str) else json.dumps(b.get("input"))))
            continue
        msg_id = None
        if e.get("type") == "user" and isinstance(content, list) and any(b.get("type") == "tool_result" for b in content):
            out += [{"id": b["tool_use_id"][-6:], "role": "tool_result", "call": b["tool_use_id"],
                     "content": ctx.flat(b.get("content"))} for b in content if b.get("type") == "tool_result"]
        elif e.get("type") == "user":
            out.append({"id": e["uuid"][:6], "role": "user", "content": ctx.flat(content)})
        elif (e.get("attachment") or {}).get("type") == "queued_command":
            # A message that came while a command ran.
            out.append({"id": e["uuid"][:6], "role": "user", "content": ctx.flat(e["attachment"].get("prompt"))})
    return out
