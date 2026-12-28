#!/usr/bin/env python3
"""The Antigravity CLI (agy) as a bitless vendor: the `agy -p` command and its agent file, its output, and its per-call
transcript, which is only ever read, like all of its conversation store."""
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import ctx  # noqa: E402
import limits  # noqa: E402
from state import PYTHON, STATE  # noqa: E402

NAME = "Antigravity"
# agy names the conversation itself, in its first output line.
ASSIGNS_SESSION = True
# None leaves the choice to agy.
DEFAULT_MODEL = None
# The bash server's tool as agy names it.
TOOL = "mcp_fh_bash"
# agy cuts a user message at 192,000 bytes and keeps its head, so a longer first message is refused. Linux takes no
# argument over 128 KiB, and the note to a fork has to fit in as well.
SEED_MAX = 190000 if sys.platform == "darwin" else 128000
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
SHELL_ENV = {"FH_MAX_BYTES": str(RESULT_BYTES - RESULT_RESERVE)}
# agy saves a larger picture to a file, which the model has no tool to open.
PICTURE_BYTES = 10240
# Only the bash tool is allowed; anything else agy asks for is refused, never approved wholesale.
SETTINGS = {"toolPermission": "request-review", "permissions": {"allow": ["mcp(fh/bash)"]}}
LIMIT = re.compile(r"usage limit|exhausted your quota|quota (?:exceeded|exhausted|reached)|RESOURCE_EXHAUSTED", re.I)
ERROR_LINE = "AGY_ERROR: "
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


def view_fit(model):
    """The format and size `view` gives a picture: HEIC keeps the most detail, but only Gemini reads it."""
    return "%s %d" % ("jpeg" if model and not model.startswith("gemini") else "heic", PICTURE_BYTES)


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
    # Eager: a lazily loaded tool reaches the model only through call_mcp_tool and a system section the agent removes.
    # agy keeps a conversation's server command and reruns it on a resume under any label, so the command is the same
    # for every run and each agy call brings its run's env.
    # In the run's own folder, which --add-dir names: nothing is written to the task folder or to ~/.gemini.
    write_agent(run.run_dir, agent_name(run), "One-tool coding agent of a bitless run.", run.prompt,
                "\nmcpServers:\n  - name: fh\n    command: %s\n    args: [\"-I\", %s]\n"
                "    tools:\n      bash:\n        eager: true\n" % (
                    PYTHON, json.dumps(os.path.join(HERE, "bash_server.py"))))


def command(run, message, resume):
    """argv and env of `agy -p` for the run's conversation: a new one, or a resume of it."""
    argv = ["agy", "--agent", agent_name(run), "--add-dir", run.run_dir, "--output-format", "stream-json",
            "--settings", json.dumps(SETTINGS)]
    argv += ["--model", run.model] if run.model else []
    # Its model names end in an effort, and it refuses another one beside them.
    argv += ["--effort", run.effort] if run.effort and not run.model else []
    sid = run.sid if resume else run.fork
    argv += ["--conversation", sid] if sid else []
    # Attached to the flag, a message that starts with a dash is still the prompt; an argument cannot hold a null.
    return argv + ["--print=" + message.replace("\0", "")], dict(passed(), **run.server_env)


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


def failure(err):
    """The AGY_ERROR line agy printed with exit code 3, as a dict, or None."""
    if not os.path.exists(err):
        return None
    for line in open(err, encoding="utf-8", errors="replace"):
        if line.startswith(ERROR_LINE):
            try:
                found = json.loads(line[len(ERROR_LINE):])
            except ValueError:
                continue
            return found if isinstance(found, dict) else None
    return None


def result(out, session=None, model=None):
    """One run's stream-json output: whether it ended with a result, the reply, a failure, a usage limit and its reset
    time, and the conversation id. A success without a reply is a failure: agy ends that way when it refuses a tool
    permission. A failure is a usage limit only when agy's AGY_ERROR line says so; its exit code 3 covers every
    failure. One that was stopped has no reply, only a word of agy's own for it."""
    last, sid = None, None
    for e in ctx.jsonl(out):
        if e.get("event") == "init":
            sid = e.get("conversation_id")
        elif e.get("event") == "result" and isinstance(e.get("result"), dict):
            last = e["result"]
    err = os.path.join(os.path.dirname(out), os.path.basename(out).replace("out-", "err-").replace(".jsonl", ".txt"))
    if last is None:
        # agy can fail before it prints a result: its error line is then all there is.
        line = failure(err)
        said = "%s %s" % (line.get("short_error"), line.get("status")) if line else None
        limit = bool(LIMIT.search(said or ""))
        tail = open(err, encoding="utf-8", errors="replace").read().strip()[-600:] if os.path.exists(err) else ""
        return {"ended": False, "reply": said or tail or None, "error": bool(line) or None, "limit": limit,
                "reset_at": plan_reset(model) if limit else None, "session": sid, "turns": None, "stop": None}
    reply, failed = last.get("response") or "", None
    if last.get("status") != "SUCCESS":
        failed = last.get("error") or reply or "agy ended with status %s" % last.get("status")
    elif not reply.strip():
        denied = ", ".join("%s (%s)" % (d.get("action"), d.get("display_name"))
                           for d in last.get("denied_actions") or [] if isinstance(d, dict))
        said = open(err, encoding="utf-8", errors="replace").read().strip() if os.path.exists(err) else ""
        failed = "agy ended without a reply%s%s" % (
            "; it refused a tool permission: " + denied if denied else "", ": " + said[-600:] if said else "")
    line = failure(err) if failed else None
    limit = bool(line and LIMIT.search("%s %s" % (line.get("short_error"), line.get("status"))))
    stopped = last.get("finished_reason") == "interrupted"
    return {"ended": True, "reply": None if stopped else failed or reply, "error": bool(failed), "limit": limit,
            "reset_at": plan_reset(model) if limit else None,
            "session": sid or last.get("conversation_id"), "turns": last.get("num_turns"),
            "stop": last.get("finished_reason") or ("failed" if failed else None)}


def read(e):
    """What one line of output says, in the words of claude.Live.read."""
    step = e.get("step_update") or {}
    kind, info = step.get("step_type"), step.get("tool_info") or {}
    sid = "%s-%s" % (step.get("conversation_id"), step.get("step_index"))
    if kind == "agent_response" and step.get("text_delta"):
        return [("text", sid, step["text_delta"])]
    if kind == "tool" and step.get("tool_name") == TOOL and step.get("state") == "ACTIVE":
        return [("call", sid, info.get("parameters") or {})]
    if kind == "tool" and step.get("tool_name") == TOOL:
        return [("result", sid, HEADER.sub("", str(info.get("output") or "")))]
    return []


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


def window(model):
    """The model's context window, as `agy acp` reports it; `agy -p` does not."""
    return 1000000 if str(model).startswith("claude") else 1048576


def turns(session):
    """The model's calls in the transcript."""
    return len(calls(session))


def user_turns(session):
    """Persisted user prompts in the transcript."""
    return sum(1 for e in ctx.jsonl(session) if e.get("type") == "USER_INPUT")


def cost(outs, sessions):
    return limits.plan_cost(usage, sessions)


def started(out):
    """The conversation id agy printed in its first output line, or None before it has."""
    sid = next((e.get("conversation_id") for e in ctx.jsonl(out) if e.get("event") == "init"), None)
    return sid if isinstance(sid, str) and SESSION_ID.fullmatch(sid) else None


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
            m = REQUEST.search(content)
            out.append({"id": rid, "role": "user", "content": m.group(1) if m else content})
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
