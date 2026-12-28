#!/usr/bin/env python3
"""The Codex CLI as a bitless vendor: the `codex app-server` command and its files, the talk with it, its output and its
session file (the rollout), which is only ever read."""
import contextlib
import glob
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import ctx  # noqa: E402
import limits  # noqa: E402
from state import PYTHON, STATE  # noqa: E402

NAME = "Codex"
# Codex names the session itself, when the thread starts.
ASSIGNS_SESSION = True
# None is Codex's own first choice in its model list.
DEFAULT_MODEL = None
# Codex sends this one itself.
CONTEXT = {"own": (), "sent": "~/.codex/AGENTS.md"}
# Everything that would add a tool, a prompt section, a background job or a user hook of Codex's own.
DISABLED = ("apps", "plugins", "multi_agent", "multi_agent_v2", "sleep_tool", "goals", "tool_suggest", "skill_search",
            "image_generation", "browser_use", "computer_use", "unified_exec", "shell_tool", "view_image", "memories",
            "hooks")
OFF = ('model_provider="openai"', "include_permissions_instructions=false", "include_apps_instructions=false",
       "include_collaboration_mode_instructions=false", "include_environment_context=false",
       "project_doc_max_bytes=0", "skills.include_instructions=false", 'web_search="disabled"',
       "tools.experimental_request_user_input.enabled=false")
# Per model in the catalog: our prompt, and none of the tools a model's entry switches on.
CATALOG = {"model_messages": None, "tool_mode": "direct", "multi_agent_version": None,
           "experimental_supported_tools": [], "apply_patch_tool_type": None, "supports_search_tool": False}
MODELS_MAX_AGE_S = 86400
# OpenAI's API prices, USD per million tokens: uncached input, cached input, output.
PRICES = {"gpt-6.3-astra": (8, 0.4, 40), "gpt-6.2-astra": (8, 0.4, 40), "gpt-6-astra": (10, 1, 50),
          "gpt-6.2-sol": (2, 0.1, 10), "gpt-6.1-sol": (2, 0.1, 10), "gpt-6-sol": (2, 0.2, 10),
          "gpt-6.1-terra": (1, 0.05, 5), "gpt-6-luna": (0.1, 0.01, 0.5),
          "gpt-5.6-sol": (5, 0.5, 30), "gpt-5.6-terra": (2, 0.2, 12), "gpt-5.6-luna": (0.2, 0.02, 1.2)}
# A request whose prompt, cached tokens included, passes this many tokens costs twice as much for input and 1.5 times
# for output.
LONG_PROMPT = 272000
LIMIT = re.compile(r"usage limit|usage_limit", re.I)
RESET = re.compile(r"try again at (?:(?P<mon>[A-Z][a-z]{2}) (?P<day>\d{1,2})(?:st|nd|rd|th), (?P<year>\d{4}) )?"
                   r"(?P<h>\d{1,2}):(?P<m>\d{2}) (?P<ap>AM|PM)")
SESSION_ID = re.compile(r"[0-9a-f-]{36}")
AGENTS_MD = "# AGENTS.md instructions"
# The row that stands for Codex's summary after its compaction: the summary is stored encrypted.
SUMMARY = "[Codex replaced the earlier conversation with its own summary here; the summary's text is not readable.]"
# No cut of a long message is known.
SEED_MAX = None
IMAGE_TASK = ("Make one picture with the image tool, with the attached images, if any, as its input and the text below as "
              "its prompt, exactly as written. Then reply with the word done, or, if the tool failed, with the reason."
              "\n\n")


def version():
    return subprocess.run(["codex", "--version"], capture_output=True, text=True).stdout.split()[-1]


def signed_out():
    """The command that signs in, when Codex says nobody is."""
    p = subprocess.run(["codex", "login", "status"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return "codex login" if "Not logged in" in p.stdout + p.stderr else None


def models():
    """Codex's model list for this version, from `codex debug models`, kept for a day."""
    path = os.path.join(STATE, "codex-models-%s.json" % version())
    if not os.path.exists(path) or time.time() - os.path.getmtime(path) > MODELS_MAX_AGE_S:
        p = subprocess.run(["codex", "debug", "models"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        try:
            if not json.loads(p.stdout)["models"]:
                raise ValueError("no models")
            os.makedirs(STATE, exist_ok=True)
            # Runs starting together each write their own file.
            tmp = "%s.%d.tmp" % (path, os.getpid())
            open(tmp, "w").write(p.stdout)
            os.replace(tmp, path)
        except (ValueError, KeyError, TypeError) as exc:
            if not os.path.exists(path):
                sys.exit("codex: `codex debug models` gave no model list (%s): %s" % (exc, p.stderr[-300:]))
    return json.load(open(path))["models"]


def session_path(workdir, sid):
    """The session's rollout file under the person's Codex home, or None."""
    if not sid or not SESSION_ID.fullmatch(sid):
        return None
    found = glob.glob(os.path.join(os.environ["HOME"], ".codex", "sessions", "*", "*", "*", "rollout-*%s.jsonl" % sid))
    return found[0] if found else None


def setup(run):
    """Write the prompt file and the model catalog."""
    listed = models()
    if run.model and run.model not in [m["slug"] for m in listed]:
        sys.exit("codex: %s is not in Codex's model list (%s)" % (run.model, ", ".join(m["slug"] for m in listed)))
    open(os.path.join(run.run_dir, "prompt.md"), "w").write(run.prompt)
    json.dump({"models": [dict(m, base_instructions=run.prompt, **CATALOG) for m in listed]},
              open(os.path.join(run.run_dir, "model-catalog.json"), "w"))


def choices():
    """The models and efforts an ACP client can pick from, and what a run without the flags gets: Codex's defaults."""
    listed = sorted((m for m in models() if m.get("visibility") == "list"), key=lambda m: m.get("priority") or 0)
    first = listed[0] if listed else {"slug": None}
    return {"models": [(m["slug"], m.get("display_name") or m["slug"]) for m in listed], "model": first["slug"],
            "efforts": [x["effort"] for x in first.get("supported_reasoning_levels") or []],
            "effort": first.get("default_reasoning_level")}


def toml(value):
    if isinstance(value, dict):
        return "{%s}" % ",".join("%s=%s" % (k, toml(v)) for k, v in value.items())
    if isinstance(value, list):
        return "[%s]" % ",".join(toml(v) for v in value)
    # TOML refuses the surrogate pairs JSON escapes a character outside the basic plane to.
    return json.dumps(value, ensure_ascii=False)


def effort(wanted, model):
    """The effort of a run that another vendor's run starts."""
    return wanted


def forks():
    return True


def quiet(result):
    """What keeps the person's and the project's config.toml, as config/read gave it, out of a thread."""
    servers = (result.get("config") or {}).get("mcp_servers") or {}
    config = {"mcp_servers.%s.enabled" % name: False for name in servers if name != "fh"}
    return dict(config, developer_instructions="", notify=[])


def fork(sid, workdir):
    """The id of a new thread that has what the thread holds now, also in the middle of its turn. Its file names the
    other one and how much of it is its own."""
    with served() as ask:
        made = ask("thread/fork", threadId=sid, cwd=workdir, excludeTurns=True, approvalPolicy="never",
                   sandbox="danger-full-access",
                   config=quiet(ask("config/read", includeLayers=False, cwd=workdir)))
        return made["thread"]["id"]


def extra():
    """The version check points codex at its fake API with these."""
    return json.loads(os.environ.get("FH_CODEX_ARGS") or "[]")


def ask(prompt, model, flags=(), disabled=DISABLED):
    """argv and env that answer one prompt."""
    argv = ["codex", "exec", "--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
            "--sandbox", "read-only", "--color", "never", "-c", 'model_reasoning_effort="low"']
    argv += ["--model", model] if model else []
    for setting in OFF:
        argv += ["-c", setting]
    for feature in disabled:
        argv += ["--disable", feature]
    return argv + [*flags, "--", prompt], {k: os.environ[k] for k in ("HOME", "PATH", "USER") if k in os.environ}


def image(prompt, refs):
    """argv and env that make one picture; Codex saves it under its home, in a folder named by the thread."""
    return ask(IMAGE_TASK + prompt, None, ["--json"] + ["--image=" + ref for ref in refs],
               [feature for feature in DISABLED if feature != "image_generation"])


def image_result(out):
    """The picture's file, or None and what Codex said instead."""
    sid, said = None, None
    for line in out.splitlines():
        try:
            e = json.loads(line) if line.startswith("{") else {}
        except ValueError:
            # Cut short, as when it was killed.
            continue
        item = e.get("item") or {}
        if e.get("type") == "thread.started":
            sid = e["thread_id"]
        elif item.get("type") == "agent_message":
            said = item.get("text")
        elif e.get("type") in ("error", "turn.failed"):
            said = e.get("message") or (e.get("error") or {}).get("message")
    made = glob.glob(os.path.join(os.environ["HOME"], ".codex", "generated_images", sid, "*")) if sid else []
    return max(made, key=os.path.getmtime, default=None), said


def command(run, message, resume):
    """argv and env of `codex app-server`; the session and the messages go through Live."""
    server = {"command": PYTHON, "args": ["-I", os.path.join(HERE, "bash_server.py")],
              "default_tools_approval_mode": "approve", "tool_timeout_sec": 86400, "env": run.server_env}
    argv = ["codex", "app-server"]
    for setting in OFF + ("model_instructions_file=" + toml(os.path.join(run.run_dir, "prompt.md")),
                          "model_catalog_json=" + toml(os.path.join(run.run_dir, "model-catalog.json")),
                          "mcp_servers.fh=" + toml(server)):
        argv += ["-c", setting]
    for feature in DISABLED:
        argv += ["--disable", feature]
    return argv + extra(), {k: os.environ[k] for k in ("HOME", "PATH", "USER") if k in os.environ}


class Live:
    """One `codex app-server` process: JSON-RPC on its standard input and output, one thread in it. Codex reads a message
    sent to a working turn before its next request, and drops the thought or reply in progress for it."""
    # A turn that ended with a message unread does not read it any more.
    GOES_ON = False

    def __init__(self, run, send, resume):
        self.run, self.send, self.resume = run, send, resume
        self.sid, self.turn, self.window, self.first, self.ready = run.sid, None, None, None, False
        self.asked, self.after, self.streamed = 0, {}, set()
        self.ask("initialize", self.greeted, clientInfo={"name": "bitless", "title": None, "version": "0"},
                 capabilities={"experimentalApi": True})

    def ask(self, method, then=lambda result: [], failed=lambda: [("end", False)], **params):
        """Send a request; `then` takes its result, `failed` what follows from an error: by default the turn's end."""
        self.asked += 1
        self.after[self.asked] = then, failed
        self.send({"id": self.asked, "method": method, "params": params})
        return []

    def greeted(self, result):
        self.send({"method": "initialized"})
        return self.ask("config/read", self.open, includeLayers=False, cwd=self.run.workdir)

    def open(self, result):
        """Start or resume the thread; a fork's first turn resumes the thread made for it."""
        sid = self.sid if self.resume else self.run.fork
        which = {"threadId": sid, "excludeTurns": True} if sid else {}
        return self.ask("thread/resume" if sid else "thread/start", self.opened, cwd=self.run.workdir,
                        config=quiet(result), approvalPolicy="never", sandbox="danger-full-access",
                        serviceTier="default",
                        model=self.run.model or choices()["model"], **which)

    def opened(self, result):
        self.sid, self.ready = result["thread"]["id"], True
        # None after a stop that came before the thread was open: its task is not started any more.
        return self.begin(*self.first) if self.first else []

    def begin(self, text, mid):
        self.first = text, mid
        if not self.ready:
            return []
        effort = self.run.effort or next((m.get("default_reasoning_level") for m in models()
                                          if m["slug"] == (self.run.model or choices()["model"])), None)
        return self.ask("turn/start", threadId=self.sid, input=[{"type": "text", "text": text}],
                        clientUserMessageId=mid, effort=effort, summary="auto")

    def say(self, text, mid):
        self.ask("turn/steer", failed=lambda: [("unread", mid)], threadId=self.sid, expectedTurnId=self.turn,
                 input=[{"type": "text", "text": text}], clientUserMessageId=mid)

    def interrupt(self):
        self.first = None
        self.ask("turn/interrupt", threadId=self.sid, turnId=self.turn)

    def hurry(self, mid):
        pass

    @staticmethod
    def partial(e):
        """Whether the line is a piece of an item that comes whole later."""
        return str(e.get("method")).endswith(("Delta", "/delta", "/progress"))

    def read(self, e):
        """What one line of output says, in the words of claude.Live.read; unread is a message the turn did not take."""
        method, p = e.get("method"), e.get("params") or {}
        item = p.get("item") or {}
        kind, iid = item.get("type"), item.get("id")
        if method is None:
            then, failed = self.after.pop(e.get("id"), (None, None))
            return [] if then is None else failed() if "error" in e else then(e.get("result") or {})
        if "id" in e:
            self.send({"id": e["id"], "error": {"code": -32601, "message": "not supported by this client"}})
        elif method == "turn/started":
            self.turn = p["turn"]["id"]
        elif method in ("item/agentMessage/delta", "item/reasoning/summaryTextDelta"):
            self.streamed.add(p["itemId"])
            return [("text" if "agent" in method else "thought", p["itemId"], p["delta"])]
        elif method == "item/reasoning/summaryPartAdded" and p.get("summaryIndex"):
            return [("thought", p["itemId"], "\n\n")]
        elif method == "item/completed" and kind == "agentMessage" and iid not in self.streamed and item.get("text"):
            return [("text", iid, item["text"])]
        elif method == "item/started" and kind == "userMessage":
            return [("read", item.get("clientId"))]
        elif method == "item/started" and kind == "mcpToolCall":
            return [("call", iid, item.get("arguments") or {})]
        elif method == "item/completed" and kind == "mcpToolCall":
            said = (item.get("result") or {}).get("content") or (item.get("error") or {}).get("message")
            return [("result", iid, ctx.flat(unpacked(said)))]
        elif method == "thread/tokenUsage/updated":
            self.window = p["tokenUsage"].get("modelContextWindow")
        elif method == "turn/completed":
            return [("end", p["turn"].get("status") == "interrupted")]
        return []


def unpacked(said):
    """A tool result's blocks: one over 1 MiB, as with a large picture, is reported as a single text, the JSON of them all."""
    text = said[0].get("text") if isinstance(said, list) and len(said) == 1 else None
    if str(text).startswith('{"content":['):
        try:
            return json.loads(text)["content"]
        except ValueError:
            pass
    return said


def events(entries, kind):
    return [e["payload"] for e in entries
            if e.get("type") == "event_msg" and (e.get("payload") or {}).get("type") == kind]


def limited(entries, turn_id=None):
    """Whether the session's last completed turn (matching turn_id when given) ended at the usage limit."""
    done = events(entries, "task_complete")
    if not done:
        return False
    last = done[-1]
    if turn_id and last.get("turn_id") and last.get("turn_id") != turn_id:
        return False
    return (last.get("error") or {}).get("codex_error_info") == "usage_limit_exceeded"


def windows(entries):
    """The plan's usage windows as Codex last reported them."""
    counts = [p for p in events(entries, "token_count") if (p.get("rate_limits") or {}).get("primary")]
    rates = counts[-1]["rate_limits"] if counts else {}
    return [w for w in (rates.get("primary"), rates.get("secondary")) if w]


def limit_reset(entries):
    """When the plan's exhausted window resets, or None when Codex reported none as full."""
    full = [w["resets_at"] for w in windows(entries) if w.get("used_percent", 0) >= 100 and w.get("resets_at")]
    return datetime.fromtimestamp(max(full)).astimezone() if full else None


def plan(entries):
    """The share of each of the plan's usage windows used, as footer text; empty before the first report."""
    return ", ".join("%s %d%%" % (limits.window(w.get("window_minutes") or 0), w.get("used_percent") or 0)
                     for w in windows(entries))


@contextlib.contextmanager
def served():
    """A `codex app-server` for a few requests outside a run: a function that sends one and returns its result."""
    p = subprocess.Popen(["codex", "app-server"] + extra(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True,
                         env={k: os.environ[k] for k in ("HOME", "PATH", "USER") if k in os.environ})

    def ask(method, **params):
        p.stdin.write(json.dumps({"id": method, "method": method, "params": params}) + "\n")
        p.stdin.flush()
        # The server's own requests carry an id too.
        answer = next((m for m in map(json.loads, p.stdout) if m.get("id") == method and "method" not in m), {})
        if "result" not in answer:
            raise RuntimeError("codex: %s: %s" % (method, (answer.get("error") or {}).get("message") or "no answer"))
        return answer["result"]
    try:
        ask("initialize", clientInfo={"name": "bitless", "title": None, "version": "0"},
            capabilities={"experimentalApi": True})
        p.stdin.write(json.dumps({"method": "initialized"}) + "\n")
        yield ask
        # Its end, not a kill: it finishes writing what it was asked for.
        p.stdin.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(10)
    finally:
        p.kill()
        p.wait()


def iso(seconds):
    return seconds and datetime.fromtimestamp(seconds).astimezone().isoformat()


def quota():
    """The plan's usage windows as groups of `agy usage --json`, and the resets the person can still use, from the
    app-server's own account/rateLimits/read."""
    with served() as ask:
        found = ask("account/rateLimits/read")
    groups = [{"name": plan.get("limitName") or "All models",
               "buckets": [limits.bucket(w.get("windowDurationMins") or 0, w["usedPercent"], iso(w.get("resetsAt")))
                           for w in (plan.get("primary"), plan.get("secondary")) if w]}
              for plan in (found.get("rateLimitsByLimitId") or {"": found["rateLimits"]}).values()]
    resets = found.get("rateLimitResetCredits") or {}
    left = resets.get("availableCount") or 0
    # The list can be missing or shorter than the count.
    ends = [c["expiresAt"] for c in resets.get("credits") or [] if c.get("expiresAt")]
    out = {"groups": [g for g in groups if g["buckets"]]}
    if left:
        out["resets"] = [{"left": left, "expires_at": iso(min(ends, default=None))}]
    return out


def requests(entries):
    """The session's API requests as (model, token counts)."""
    found, model = [], None
    for e in entries:
        if e.get("type") == "turn_context":
            model = e["payload"].get("model")
        elif e.get("type") == "token_usage_record":
            found.append((model, e["payload"].get("usage") or {}))
    return found


def price(model, u):
    """One request's cost in USD, or None for a model without a price here."""
    if model not in PRICES:
        return None
    fresh, read, out = PRICES[model]
    prompt, cached = u.get("input_tokens", 0), u.get("cached_input_tokens", 0)
    # Writing a token to the cache costs a quarter of the input price on top of it.
    cost_in = (prompt - cached + 0.25 * u.get("cache_write_input_tokens", 0)) * fresh + cached * read
    cost_out = u.get("output_tokens", 0) * out
    return (cost_in * 2 + cost_out * 1.5 if prompt > LONG_PROMPT else cost_in + cost_out) / 1e6


def usage(transcript, earlier=(), digits=2):
    """Context size at the last API request in the session file, and over it and the label's earlier sessions: the cost
    of all requests with the plan's usage as footer text, and their input (cached included), cached and output token
    totals."""
    entries = ctx.jsonl(transcript)
    now = requests(entries)
    if not now:
        return None
    found, last, used = [r for path in earlier for r in requests(ctx.jsonl(path))] + now, now[-1][1], plan(entries)
    return (last.get("input_tokens", 0) + last.get("output_tokens", 0),
            limits.spent([price(*r) for r in found], "plan " + used if used else "", digits),
            tuple(sum(u.get(key, 0) for _, u in found)
                  for key in ("input_tokens", "cached_input_tokens", "output_tokens")))


def result(out, session=None, model=None):
    """One turn's output: whether the turn ended, the reply, a failure, a usage limit and its reset time (from the
    session file's plan windows, else the text), and the session id. An error counts only when the turn did not end:
    Codex also reports one for a request it then repeats."""
    reply = failed = error = sid = turn_id = turn_err_info = err_info = None
    ended, calls = False, 0
    for e in ctx.jsonl(out):
        p = e.get("params") or {}
        item_e, turn = p.get("item") or {}, p.get("turn") or {}
        if e.get("method") == "turn/started":
            turn_id = turn.get("id") or turn_id
        elif e.get("method") == "item/completed" and item_e.get("type") == "agentMessage":
            reply = item_e.get("text")
        elif e.get("method") == "item/completed" and item_e.get("type") == "mcpToolCall":
            calls += 1
        elif e.get("method") == "turn/completed":
            turn_id = turn.get("id") or turn_id
            terr = turn.get("error") or {}
            turn_err_info = terr.get("codexErrorInfo") or terr.get("codex_error_info")
            ended, failed = True, terr.get("message") or ("failed" if turn.get("status") == "failed" else None)
        elif e.get("method") == "error" or "method" not in e and e.get("error"):
            err = e.get("error") or p.get("error") or {}
            err_info = err.get("codexErrorInfo") or err.get("codex_error_info")
            error = err.get("message") or "failed"
        elif (e.get("result") or {}).get("thread"):
            sid = e["result"]["thread"].get("id")
    failed = failed or ("codex ended without a reply" if ended and not reply else None if ended else error)
    entries = ctx.jsonl(session) if failed else []
    code = turn_err_info if ended else err_info
    # Only consult the session's task_complete when this turn completed; an earlier turn's limit must not taint a crash.
    limit = bool(failed and (code in ("usageLimitExceeded", "usage_limit_exceeded") or LIMIT.search(failed)
                             or (ended and limited(entries, turn_id))))
    return {"ended": ended or bool(failed), "reply": failed or reply, "error": bool(failed), "limit": limit,
            "reset_at": (limit_reset(entries) or limits.named_reset(RESET, failed)) if limit else None,
            "session": sid, "turns": calls, "stop": "failed" if failed else None}


def turns(session):
    """The model's calls and messages in the session file."""
    return sum(1 for e in ctx.jsonl(session) if item(e).get("type") == "function_call"
               or item(e).get("type") == "message" and item(e).get("role") == "assistant")


def user_turns(session):
    """Persisted user prompts and tool results in the session file."""
    return sum(1 for e in ctx.jsonl(session) if item(e).get("type") == "function_call_output"
               or item(e).get("type") == "message" and item(e).get("role") == "user")


def cost(outs, sessions):
    return limits.plan_cost(usage, sessions)


def item(e):
    """A line's response item, the unit of the model's conversation; empty for every other line."""
    p = e.get("payload")
    return p if e.get("type") == "response_item" and isinstance(p, dict) else {}


def whole(path, base=None):
    """The session file's lines, after a fork's part of the thread it was made from: its first line names how much."""
    own = ctx.jsonl(path)
    held = (own[0].get("payload") or {}).get("history_base") if own else None
    if not held:
        return own
    return [e for e in ctx.jsonl(base or ctx.BASE) if e.get("ordinal", 0) < held["end_ordinal_exclusive"]] + own


def rows(path):
    """The live conversation as ctx.py's rows, oldest first: user text, the model's messages and calls up to the next
    result (reasoning left out), and tool results. After a compaction it starts at what Codex kept: the user's
    messages and its own summary, which only Codex can read. The prompt and Codex's AGENTS.md message are no rows."""
    entries = whole(path)
    cut = max([i for i, e in enumerate(entries) if e.get("type") == "compacted"] or [-1])
    kept = (entries[cut].get("payload") or {}).get("replacement_history") or [] if cut >= 0 else []
    out, turn = [], None
    for n, p in enumerate(kept + [item(e) for e in entries[cut + 1:]]):
        # A user message has no id of its own in the file.
        t, rid = p.get("type"), str(p.get("id") or p.get("call_id") or "m%d" % n)[-6:]
        if t == "function_call" or t == "message" and p.get("role") == "assistant":
            if turn is None:
                turn = {"id": rid, "role": "assistant", "text": "", "calls": []}
                out.append(turn)
            if t == "message":
                turn["text"] = (turn["text"] + "\n" + ctx.flat(p.get("content"))).strip("\n")
                continue
            try:
                command = json.loads(p.get("arguments") or "{}").get("command")
            except (ValueError, AttributeError):
                command = None
            turn["calls"].append((p.get("call_id"), command if isinstance(command, str) else str(p.get("arguments"))))
        elif t == "function_call_output":
            turn = None
            out.append({"id": rid, "role": "tool_result", "call": p.get("call_id"), "content": ctx.flat(p.get("output"))})
        elif t == "message" and p.get("role") == "user" and not ctx.flat(p.get("content")).startswith(AGENTS_MD):
            turn = None
            out.append({"id": rid, "role": "user", "content": ctx.flat(p.get("content"))})
        elif t == "compaction":
            turn = None
            out.append({"id": rid, "role": "system", "content": SUMMARY})
    return out
