#!/usr/bin/env python3
"""The version check's own step for the Codex CLI, with no model call: codex talks to a scripted API on this machine,
which shows the request as Codex builds it (only our prompt, only our tool, no project AGENTS.md, no memory), plays an
edit of the context file, the restart and the new session's first request, then a command and a reply a message comes into.

usage: roundtrip_codex.py     runs this step alone
"""
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = os.path.join(ROOT, "src")
sys.path[:0] = [HERE, SRC]
# The vendor module's ctx picks its reader by this name.
os.environ.setdefault("FH_VENDOR", "codex")
import ctx  # noqa: E402
import roundtrip  # noqa: E402
from roundtrip import Fail  # noqa: E402
from state import PYTHON  # noqa: E402
from vendors import codex  # noqa: E402
CHEAP = ("--effort", "low")
READ_S = 5
# Codex adds these three to any MCP server's tools.
MCP_TOOLS = {"list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"}
# The scripted model's second command: replace the first result in the context file and ask for the restart.
EDIT = ("ctx >/dev/null && " + PYTHON + " -c 'import json, os\n"
        "p = os.environ[\"CTX_DIR\"] + \"/context.jsonl\"\n"
        "rows = [json.loads(x) for x in open(p)]\n"
        "for r in rows:\n"
        "    if r[\"id\"] == \"r1\":\n"
        "        r[\"content\"] = \"%s\"\n"
        "open(p, \"w\").write(\"\".join(json.dumps(r) + \"\\n\" for r in rows))' && ctx restart")


class FakeAPI:
    """A Responses API on a local port that records each request and answers from a script: the first command, then
    the edit, then a command that must never run, and a closing reply to a session started from an edited context."""

    def __init__(self, first, second, third):
        self.bodies, self.paths, self.commands = [], [], (first, second, third)
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                api.paths.append("GET " + self.path)
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("content-length") or 0))
                api.paths.append("POST " + self.path)
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = {"undecoded": len(raw)}
                api.bodies.append(body)
                n = len(api.bodies)
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                usage = {"input_tokens": len(raw) // 4, "input_tokens_details": {"cached_tokens": 0},
                         "output_tokens": 5, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": len(raw) // 4 + 5}
                if roundtrip.ESSAY in (texts(body, "user") or [""])[-1]:
                    # The essay goes on until Codex drops it.
                    item = {"type": "message", "id": "msg_%d" % n, "role": "assistant", "status": "in_progress", "content": []}
                    for e in [{"type": "response.created", "response": {"id": "resp_%d" % n}},
                              {"type": "response.output_item.added", "output_index": 0, "item": item}] + [
                                  {"type": "response.output_text.delta", "item_id": item["id"], "output_index": 0,
                                   "content_index": 0, "delta": "zero "}] * 600:
                        try:
                            self.wfile.write(("event: %s\ndata: %s\n\n" % (e["type"], json.dumps(e))).encode())
                            self.wfile.flush()
                        except OSError:
                            return
                        time.sleep(0.05)
                for e in ({"type": "response.created", "response": {"id": "resp_%d" % n}},
                          {"type": "response.output_item.done", "output_index": 0, "item": api.reply(body, n)},
                          {"type": "response.completed", "response": {"id": "resp_%d" % n, "usage": usage}}):
                    self.wfile.write(("event: %s\ndata: %s\n\n" % (e["type"], json.dumps(e))).encode())
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def reply(self, body, n):
        items = body.get("input") or [{}]
        last = items[-1]
        outputs = sum(1 for i in items if i.get("type") == "function_call_output")
        said = json.dumps(last) if last.get("type") == "message" else ""
        answer = next((word for mark, word in ((ctx.SEED_END, "done"), (roundtrip.STOP, "MANGO"),
                                               ("[bitless] Command 1 ended", "end")) if mark in said), None)
        if answer:
            return {"type": "message", "id": "msg_%d" % n, "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": answer, "annotations": []}]}
        command = "echo begin; sleep 15; echo end" if roundtrip.SLOW in said else self.commands[min(outputs, 2)]
        return {"type": "function_call", "id": "fc_%d" % n, "status": "completed", "name": "bash",
                "namespace": "mcp__fh", "call_id": "call_%d" % n, "arguments": json.dumps({"command": command})}

    def args(self):
        """Codex flags that send its requests here, uncompressed."""
        return ["-c", 'model_providers.fhcheck={name="fhcheck",base_url="http://127.0.0.1:%d/v1",wire_api="responses"}'
                % self.server.server_address[1], "-c", 'model_provider="fhcheck"', "--disable",
                "enable_request_compression"]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def function_names(body):
    """Each function the request offers the model, a namespace's as namespace.name."""
    found = []

    def walk(tools, space):
        for t in tools or []:
            if t.get("type") == "namespace":
                walk(t.get("tools"), t.get("name") or "")
            else:
                found.append((space, t.get("name") or t.get("type")))

    walk(body.get("tools"), "")
    for i in body.get("input") or []:
        if i.get("type") == "additional_tools":
            walk(i.get("tools"), "")
    return found


def texts(body, role):
    return ["".join(c.get("text") or "" for c in i.get("content") or []) for i in body.get("input") or []
            if i.get("type") == "message" and i.get("role") == role]


def before(label, workdir, rep):
    """The request Codex builds, and an edit, the restart and the new session against the scripted API."""
    fail, line = rep["failures"].append, rep["lines"].append
    orig, note = "ORIG-" + secrets.token_hex(3), "NOTE-" + secrets.token_hex(3)
    mark = "PROJECT-" + secrets.token_hex(3)
    open(os.path.join(workdir, "AGENTS.md"), "w").write("Always mention %s.\n" % mark)
    # A project's own config, which Codex loads from a folder the person trusts.
    os.makedirs(os.path.join(workdir, ".codex"))
    open(os.path.join(workdir, ".codex", "config.toml"), "w").write(
        'developer_instructions = "%s"\n[mcp_servers.other]\ncommand = "%s"\nargs = ["-I", "%s"]\n'
        'env = {FH_VENDOR = "codex", FH_SHELL_DIR = "/nowhere"}\n' % (
            mark, PYTHON, os.path.join(SRC, "bash_server.py")))
    api = FakeAPI("echo %s; seq 1 300" % orig, EDIT % note, "touch after-pause")
    try:
        r = roundtrip.wrapper("codex", label + "-capture", workdir, "--no-context", "CAPTURE " + label,
                              FH_CODEX_ARGS=json.dumps(api.args() + ["-c", 'projects={"%s"={trust_level="trusted"}}' % workdir]))
    finally:
        api.stop()
    os.remove(os.path.join(workdir, "AGENTS.md"))
    shutil.rmtree(os.path.join(workdir, ".codex"))
    if not api.bodies:
        raise Fail("capture: codex sent no request to the scripted API: " + r["log"][-600:])
    first = api.bodies[0]
    prompt = open(os.path.join(r["run_dir"], "prompt.md")).read()
    names = function_names(first)
    seeded = [b for b in api.bodies if ctx.SEED_END in (texts(b, "user") or [""])[-1]]
    if r["code"] or not seeded or "restart 1: 1 changed, 0 removed, 0 added" not in r["log"]:
        raise Fail("capture: the edit, the restart or the new session did not happen (exit %d): %s"
                   % (r["code"], r["log"][-900:]))
    # The new session's first request is built as the first one was.
    for what, body in (("first", first), ("new session's first", seeded[0])):
        developer = texts(body, "developer") + ([body["instructions"]] if body.get("instructions") else [])
        if [d.strip() for d in developer] != [prompt.strip()]:
            fail("capture: the %s request's instructions are not our prompt alone: %s"
                 % (what, [d[:80] for d in developer if d.strip() != prompt.strip()]))
        found = function_names(body)
        ours = [n for n in found if n == ("mcp__fh", "bash")]
        if len(ours) != 1 or {n for _, n in found if (_, n) not in ours} != MCP_TOOLS:
            fail("capture: the %s request's tools are not our bash and the three MCP resource tools: %s" % (what, found))
        if mark in json.dumps(body):
            fail("capture: the project's AGENTS.md or Codex config is in the %s request" % what)
        users = texts(body, "user")
        if len(users) > 2 or any(not u.startswith(codex.AGENTS_MD) for u in users[:-1]):
            fail("capture: the %s request has user messages besides the person's AGENTS.md and the task: %s"
                 % (what, [u[:80] for u in users[:-1]]))
        if re.search(r"memor", json.dumps([found, developer]), re.I):
            fail("capture: the %s request mentions memory" % what)
    if any("memor" in p.lower() for p in api.paths):
        fail("capture: an API call mentions memory")
    if any(not p.startswith("POST") or not p.endswith("/responses") for p in api.paths):
        line("capture: other API calls: %s" % sorted({p for p in api.paths if not p.endswith("/responses")}))
    line("capture: %d requests; tools %s; %d user messages in the first"
         % (len(api.bodies), ", ".join(".".join(filter(None, n)) for n in names), len(texts(first, "user"))))

    seed = texts(seeded[0], "user")[-1]
    if any("function_call" in str(i.get("type")) for i in seeded[0].get("input") or []):
        fail("capture: the request after the restart is not the first of a new session: item types %s"
             % sorted({str(i.get("type")) for i in seeded[0].get("input") or []}))
    if not seed.startswith("CAPTURE " + label) or note not in seed or orig + "\n1\n2" in seed:
        fail("capture: the new session's message does not hold the task and the edited result in place of the first "
             "output: %r" % seed[:400])
    if seed.count("\nrestart requested") != 1:
        fail("capture: the new session's message does not hold, once, the output of the command that asked for the "
             "restart")
    if os.path.exists(os.path.join(workdir, "after-pause")) or "after-pause" in seed:
        fail("capture: a command ran after the restart was asked for")
    if len(r["earlier"]) != 1 or r["sid"] in r["earlier"] or not codex.session_path(workdir, r["sid"] or ""):
        fail("capture: label.json does not name a new Codex session after the first (session %r, earlier %r)"
             % (r["sid"], r["earlier"]))
    line("capture: edit, restart and new session: %d runs, stopped by the wrapper: %s"
         % (len(r["results"]), "codex stopped for the restart" in r["log"]))
    api = FakeAPI("", "", "")
    try:
        roundtrip.messages("codex", label + "-messages", workdir, rep, FH_CODEX_ARGS=json.dumps(api.args()))
    finally:
        api.stop()


if __name__ == "__main__":
    rep = roundtrip.check("codex", job=False)
    print("\n".join(rep["lines"] + ["failed:"] * bool(rep["failures"]) + rep["failures"]))
    sys.exit(1 if rep["failures"] else 0)
