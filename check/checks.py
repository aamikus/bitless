#!/usr/bin/env python3
"""Offline checks of the wrapper's own logic, for work on bitless itself: no model calls.

usage: checks.py     runs offline() and prints the failures
"""
import base64
import contextlib
import ctypes
import fcntl
import glob
import hashlib
import http.server
import io
import json
import os
import random
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
sys.path[:0] = [os.path.join(ROOT, "check"), SRC]
os.environ.setdefault("FH_VENDOR", "claude")
import acp  # noqa: E402
import context  # noqa: E402
import ctx  # noqa: E402
import image  # noqa: E402
import limits  # noqa: E402
import machine  # noqa: E402
import mcp_signin  # noqa: E402
import spawn  # noqa: E402
import state  # noqa: E402
import view  # noqa: E402
from vendors import agy, claude, codex  # noqa: E402

PY = [state.PYTHON, "-I"]
FAILS = []
TRIES = 3
SID = "11111111-2222-3333-4444-555555555555"
# One conversation for every vendor; the second result holds a separator that only str.splitlines() splits at.
STEPS = [("user", "the task"), ("call", "echo one", "call_1"),
         ("result", "one\n[exit code 0]\n[bitless] r1 ~1 tok | context 1K | 0.1 min", "call_1"),
         ("call", "echo two", "call_2"), ("result", "a\x85b\n[exit code 0]\n[bitless] r2 ~1 tok | 0.1 min", "call_2"),
         ("say", "done")]
ROWS = [({"user": "user", "result": "tool_result"}.get(k, "assistant"), "$ " * (k == "call") + t) for k, t, *_ in STEPS]
# Each vendor's line for its own compaction, and the rows that then stand for what came before it.
PACKED = {
    "claude": ({"type": "user", "uuid": "sum", "parentUuid": None, "isCompactSummary": True,
                "message": {"role": "user", "content": "SUMMARY"}}, [("user", "SUMMARY")]),
    "codex": ({"type": "compacted", "payload": {"replacement_history": [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "the task"}]},
        {"type": "compaction", "id": "cmp_1"}]}}, [("user", "the task"), ("system", codex.SUMMARY)]),
    "agy": ({"step_index": 9, "type": "CHECKPOINT", "content": "SUMMARY"}, [("system", "SUMMARY")])}


def expect(ok, what, *got):
    if not ok:
        FAILS.append(what + "".join(": " + str(g)[-600:] for g in got))


def tried(part):
    """The failures of one part's last try; what is really broken fails each time, a wait cut short by a busy machine
    does not."""
    for _ in range(TRIES):
        del FAILS[:]
        try:
            with tempfile.TemporaryDirectory(prefix="fh-checks-") as tmp:
                part(tmp)
        except Exception:  # noqa: BLE001
            FAILS.append("%s crashed: %s" % (part.__name__, traceback.format_exc()[-600:]))
        if not FAILS:
            break
    return list(FAILS)


def offline():
    import live
    found = []
    # The homes made here are the checks' own: a login folder named outside would take their place.
    with unittest.mock.patch.dict(os.environ):
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        # Started from a run's shell, the checks would write to that run's folders.
        for name in [k for k in os.environ if k.startswith(("FH_", "CTX_")) and k != "FH_VENDOR"]:
            del os.environ[name]
        # Some checks have a home of their own; the runs they start are looked for here.
        os.environ["FH_STATE"] = state.STATE
        for part in (block, person_and_project, cli, client_prompts, refusals, acp_edges, acp_ends, shell_tool,
                     vendor_errors, label_refusals, leftovers, subrun, subrun_client, sessions, session_facts, claude_launch, codex_launch, agy_launch, agy_talk,
                     commands, slow_claude, signin, mcp_signins, signin_refusals, keychain,
                     linux_machine, overloaded, linux_pictures, picture_refusals, context_command, mcp_tools,
                     mcp_configs, unlucky, acp_races, signin_file, tidied, fitted, pictures, no_tool, usage_limits,
                     costs, retries, plans, editing, stopped_early, driver, live.shell, live.patience, live.left, live.typed, live.killed, live.stalled,
                     live.overload, live.memory, live.resumed, live.careless, live.seen, live.talk, live.first, live.client, live.forked, live.shared, live.kept,
                     live.followed, live.guarded, live.capped, live.gate, live.nested):
            found += tried(part)
    return found


def slow_claude(tmp):
    """A Claude Code that does not answer in time is not waited for, and not killed."""
    cli, done = os.path.join(tmp, "claude"), os.path.join(tmp, "done")
    open(cli, "w").write("#!/bin/sh\necho '{\"n\": 1}'\nsleep 2\necho '{\"n\": 2}'\ntouch %s\n" % done)
    os.chmod(cli, 0o755)
    with unittest.mock.patch.dict(os.environ, PATH=tmp + ":" + os.environ["PATH"]):
        got = claude.answers()
        os.remove(done)
        t0 = time.time()
        with unittest.mock.patch.object(claude, "ANSWER_S", 0.2), contextlib.suppress(subprocess.TimeoutExpired):
            claude.answers()
        took = time.time() - t0
    end = time.time() + 20
    while not os.path.exists(done) and time.time() < end:
        time.sleep(0.1)
    expect(got == [{"n": 1}, {"n": 2}] and took < 1.5 and os.path.exists(done), "claude: its answer is lost, or a slow one "
           "is waited for or killed", got, took)


def signin(tmp):
    """agy's env keeps the SSH session's variables and nothing else of the caller's."""
    run = types.SimpleNamespace(run_dir=tmp, model=None, effort=None, sid=None, fork=None, server_env={})
    with_ssh = dict(os.environ, SSH_CONNECTION="a", SSH_CLIENT="b", FH_STRAY="c")
    real, agy.os.environ = agy.os.environ, with_ssh
    try:
        env = agy.command(run, False)[1]
    finally:
        agy.os.environ = real
    expect(env.get("SSH_CONNECTION") == "a" and env.get("SSH_CLIENT") == "b" and "FH_STRAY" not in env,
           "agy sign-in: a run started over SSH does not pass the session's variables to agy, or passes others", env)


def tidied(tmp):
    """Runs that nothing touched for long are deleted, but not one that works, and only once a day."""
    runs = os.path.join(tmp, "tidy", "runs")
    for name in ("old", "working", "new"):
        os.makedirs(os.path.join(runs, name, "cmd"))
        for path in ("lock", "cmd/1.out"):
            open(os.path.join(runs, name, path), "w").close()
            os.utime(os.path.join(runs, name, path), (0, 0))
    open(os.path.join(runs, "new", "cmd", "2.out"), "w").close()
    with unittest.mock.patch.object(state, "STATE", os.path.dirname(runs)), \
            unittest.mock.patch.object(state, "RUNS", runs), open(os.path.join(runs, "working", "lock")) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state.tidy()
        left = sorted(os.listdir(runs))
        fcntl.flock(lock, fcntl.LOCK_UN)
        state.tidy()
        expect(left == sorted(os.listdir(runs)) == ["new", "working"], "tidy: an old run stays, or one that works or is new "
               "goes", left, os.listdir(runs))


def png(w, h, pixels, note=b""):
    """A PNG of RGB pixels, with a comment after its header."""
    rows = b"".join(b"\0" + pixels[i:i + 3 * w] for i in range(0, len(pixels), 3 * w))
    return b"\x89PNG\r\n\x1a\n" + b"".join(
        struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d)) for k, d in (
            (b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)), (b"tEXt", b"Comment\0" + note),
            (b"IDAT", zlib.compress(rows)), (b"IEND", b"")))


def fitted(tmp):
    """`view` scales a picture down that is too large for the API, and leaves the others and their folder as they are."""
    if not (view.SIPS or any(map(shutil.which, ("magick", "convert", "vips", "ffmpeg")))):
        return
    queue = os.path.join(tmp, "fitted.d", "queue")
    os.makedirs(os.path.dirname(queue))

    def look(path):
        """What `view` printed, and the kind and the file of each picture it sent."""
        p = subprocess.run([sys.executable, "-I", os.path.join(SRC, "view.py"), path], capture_output=True, text=True,
                           env=dict(os.environ, FH_VIEW_QUEUE=queue))
        sent = [line.split("\t") for line in open(queue).read().splitlines()] if os.path.exists(queue) else []
        for i, (_, data) in enumerate(sent):
            sent[i][1] = os.path.join(tmp, "part-%d" % i)
            open(sent[i][1], "wb").write(base64.b64decode(data))
        if sent:
            os.remove(queue)
        return p.stdout + p.stderr, sent

    # A name that a program can take for a pattern or an option.
    long = os.path.join(tmp, "-a %d [0]:b.png")
    open(long, "wb").write(png(2000, 100, b"\x10\x80\xf0" * 200000))
    said, sent = look(long)
    got = [(m, view.size_of(f)) for m, f in sent]
    expect("2000x100, scaled to fit 1568 px" in said and got == [("image/png", (1568, 78))],
           "view: a picture over the API's size is not scaled down", said, got)
    wide = os.path.join(tmp, "wide.webp")
    # 2000x40, in one colour.
    open(wide, "wb").write(base64.b64decode("UklGRiYAAABXRUJQVlA4TBoAAAAvz8cJAAdQs840s/8BAUnS//9hRP8z/vN/iA=="))
    said, sent = look(wide)
    got = [(m, view.size_of(f)) for m, f in sent]
    expect(got == [("image/png" if view.SIPS else "image/webp", (1568, 31))], "view: a large webp is not scaled down", said, got)
    # Noise that stays over the API's bytes as a PNG, under a name without an ending.
    bare = os.path.join(tmp, "noise")
    open(bare, "wb").write(png(1500, 1500, random.Random(1).randbytes(1500 * 1500 * 3)))
    said, sent = look(bare)
    expect([m for m, _ in sent] == ["image/jpeg"] and os.path.getsize(sent[0][1]) <= view.MAX_BYTES
           and not os.listdir(os.path.dirname(queue)) and not os.path.exists(os.path.join(tmp, "fitted.jpg")),
           "view: a large picture without an ending in its name is not sent as a JPEG, or leaves a file behind", said,
           os.listdir(tmp))
    for kind, head in (("png", b"\x89PNG\r\n\x1a\n"), ("jpeg", b"\xff\xd8\xff\xe0")):
        open(bare, "wb").write(head + b"\0" * 40)
        said, sent = look(bare)
        expect("is damaged" in said and "Traceback" not in said and not sent, "view: a damaged %s is sent, or not told" % kind, said)


def no_tool(tmp):
    """On Linux without a program that changes pictures: the size of each kind, one that needs no change, and the
    package that one which does is told to need."""
    # Each 5 wide and 3 high.
    for kind, head in (("png", png(5, 3, b"\0" * 45)), ("gif", b"GIF89a\5\0\3\0"),
                       ("jpeg", b"\xff\xd8\xff\xe0\0\4ab\xff\xff\xc4\0\2\xff\xc2\0\x0b\x08\0\3\0\5\1\1\x11\0"),
                       ("webp", b"RIFF\0\0\0\0WEBPVP8 \0\0\0\0\0\0\0\x9d\1\x2a\5\0\3\0"),
                       ("webp", b"RIFF\0\0\0\0WEBPVP8L\0\0\0\0\x2f\4\x80\0\0"),
                       ("webp", b"RIFF\0\0\0\0WEBPVP8X\0\0\0\0\0\0\0\0\4\0\0\2\0\0")):
        expect(view.mime_of(head) == "image/" + kind and view.size_in(head) == (5, 3),
               "view: the size a %s names is misread" % kind, view.size_in(head))
    queue, small, large = (os.path.join(tmp, n) for n in ("queue", "small.png", "large.png"))
    open(small, "wb").write(png(5, 3, b"\0" * 45))
    open(large, "wb").write(png(2000, 1, b"\0" * 6000))
    told = []
    with unittest.mock.patch.object(view, "SIPS", False), \
            unittest.mock.patch.dict(os.environ, PATH=tmp, FH_VIEW_QUEUE=queue), \
            contextlib.redirect_stdout(io.StringIO()) as said:
        view.main([small])
        for change in (lambda: view.main([large]), lambda: view.change(small, os.path.join(tmp, "small.jpg"), "jpeg")):
            try:
                change()
            except view.NoTool as exc:
                told.append(str(exc))
    expect("small.png (5x3)" in said.getvalue() and open(queue).read().count("image/png") == 1 and len(told) == 2
           and "its package is imagemagick" in told[0], "view: without a program for it, a picture that needs no change "
           "does not go through, or one that does is not told what to install", said.getvalue(), told)


# A CLI that saves a picture where the real one does, or ends with the next of the failures in mode.json.
PAINTER = "#!" + state.PYTHON + """ -I
import json, os, shutil, sys
home, mode = os.environ["HOME"], json.load(open(os.path.join(os.environ["HOME"], "mode.json")))
json.dump(sys.argv, open(os.path.join(home, "argv.json"), "w"))
open(os.path.join(home, "refs"), "w").write(" ".join("%s:%d" % (f, os.path.getsize(f)) for f in sorted(os.listdir("."))))
if mode["failures"][:1] == ["mute"]:
    sys.exit(4)
if mode["failures"][:1] == ["crash"]:
    sys.exit("no sign-in")
codex, sid = sys.argv[0].endswith("codex"), "s%d" % os.getpid()
failure = mode["failures"].pop(0) if mode["failures"] else None
json.dump(mode, open(os.path.join(home, "mode.json"), "w"))
if not failure:
    folder = os.path.join(home, ".codex/generated_images" if codex else ".gemini/antigravity-cli/brain", sid)
    os.makedirs(folder)
    shutil.copy(os.path.join(home, "made.png"), folder)
if codex:
    lines = [{"type": "thread.started", "thread_id": sid},
             {"type": "item.completed", "item": {"type": "agent_message", "text": failure or "done"}}]
else:
    lines = [{"event": "init", "conversation_id": sid},
             {"event": "step_update", "step_update": {"tool_info": {"error": {"message": failure}} if failure else {}}},
             {"event": "result", "result": {"response": "sorry" if failure else "done"}}]
print("\\n".join(map(json.dumps, lines)))
"""


def pictures(tmp):
    """`image` brings the picture a CLI made to --out in the format of its name, or says why there is none."""
    home, waits = os.path.join(tmp, "pictures"), []
    os.makedirs(os.path.join(home, "bin"))
    for name in ("agy", "codex"):
        open(os.path.join(home, "bin", name), "w").write(PAINTER)
        os.chmod(os.path.join(home, "bin", name), 0o755)
    ref = os.path.join(home, "made.png")
    open(ref, "wb").write(png(8, 8, b"\xff\0\0" * 64))

    def run(vendor, *args, failures=(), **env):
        json.dump({"failures": list(failures)}, open(os.path.join(home, "mode.json"), "w"))
        env = dict({"HOME": home, "PATH": os.path.join(home, "bin") + ":/usr/bin:/bin", "FH_VENDOR": vendor}, **env)
        said = io.StringIO()
        with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch.object(image.time, "sleep", waits.append), \
                contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            try:
                image.main(list(args))
            except SystemExit as exc:
                return "failed: %s %s" % (exc, said.getvalue())
        return said.getvalue()

    for vendor, used in (("claude", "agy"), ("codex", "codex"), ("agy", "agy")):
        out = os.path.join(home, vendor)
        said = run(vendor, "- a dot", "--out=" + out + ".png") if vendor == "agy" else run(
            vendor, "a dot", "--out", out + ".png", "--ref", ref)
        argv = json.load(open(os.path.join(home, "argv.json")))
        expect("8x8), made by " + used in said and image.kind_of(out + ".png") == "png"
               and ("ref-1.png" in " ".join(argv)) == (vendor != "agy") and "a dot" in argv[-1],
               "image (%s): no picture from %s, or not told what was asked" % (vendor, used), said, argv)
        seen = open(os.path.join(home, "refs")).read()
        expect(seen == ("ref-1.png:%d" % os.path.getsize(ref) if vendor != "agy" else ""), "image (%s): the pictures to go by "
               "are" % vendor, seen)
        said = run(vendor, "a dot", "--out", out + ".jpg")
        # Without a program to convert it, the picture is kept as it was made.
        kept = "imagemagick" in said and not view.SIPS and image.kind_of(out + ".jpg.png") == "png" and out + ".jpg.png" in said
        expect(kept or image.kind_of(out + ".jpg") == "jpeg", "image (%s): a .jpg holds another format" % vendor, said)
        said = run(vendor, "a dot", "--out", out + "-no.png", failures=["against the rules"])
        expect("failed: image: against the rules" in said and not os.path.exists(out + "-no.png"),
               "image (%s): a refusal is not told" % vendor, said)
    said = run("agy", "a dot", "--out", os.path.join(home, "late.png"), failures=["No capacity available"])
    expect("made by agy" in said and "busy; trying again in 10 s" in said and waits == [image.WAITS_S[0]], "image: a busy model is not asked again", said, waits)
    said = run("agy", "a dot", "--out", os.path.join(home, "never.png"), failures=["No capacity available"] * 3)
    expect("failed: image: No capacity" in said and len(waits) == 3, "image: a busy model is asked for ever", said, waits)
    for how, told in (("crash", "failed: image: no sign-in"), ("mute", "failed: image: no picture and no reason, exit code 4")):
        said = run("agy", "a dot", "--out", os.path.join(home, "never.png"), failures=[how])
        expect(said.strip() == told, "image: a CLI that ends without an answer is told as", said)
    said = run("agy", "a dot")
    expect("--out" in said and "Traceback" not in said, "image: without --out it says", said)
    shutil.copy(os.path.join(home, "bin", "codex"), os.path.join(home, "bin", "claude"))
    said = run("claude", "a dot", "--out", os.path.join(home, "other.png"), "--vendor", "claude")
    expect("claude has no image tool" in said, "image: a vendor without an image tool is not refused", said)
    os.remove(os.path.join(home, "bin", "agy"))
    said = run("claude", "a dot", "--out", os.path.join(home, "other.png"))
    expect("made by codex" in said, "image: with one vendor's CLI missing, the other does not make the picture", said)
    said = run("claude", "a dot", "--out", os.path.join(home, "sandbox.png"), FH_SHELL_CLEAN="1")
    expect("--sandbox" in said, "image: the sandbox is not named as the reason", said)


class McpServer(http.server.BaseHTTPRequestHandler):
    """An MCP server and its sign-in in one: each refresh token works once, and `valid` is the one good access token."""
    valid, refresh, challenge, n, seen, posts, done = None, None, None, 0, [], [], threading.Event()

    def do_GET(self):
        base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.answer(200 if "/.well-known/" in self.path else 404, {
            "resource": base + "/mcp", "authorization_servers": [base], "scopes_supported": ["read"], "issuer": base,
            "authorization_endpoint": base + "/authorize?tenant=1", "token_endpoint": base + "/token",
            "registration_endpoint": base + "/register", "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["client_secret_post"]})

    def do_POST(self):
        cls, body = McpServer, self.rfile.read(int(self.headers["Content-Length"])).decode()
        if self.path == "/moved":
            return self.answer(302, {}, {"Location": "/mcp"})
        if self.path == "/short":
            self.send_response(200)
            self.send_header("Content-Length", "99")
            return self.end_headers()
        if self.path == "/broken":
            return self.answer(500, {})
        if self.path == "/events":
            return self.stream(json.loads(body))
        if self.path == "/register":
            if self.headers.get("Content-Type") != "application/json":
                return self.answer(415, {})
            return self.answer(201, {"client_id": "client", "client_secret": "secret"})
        if self.path == "/token":
            form = dict(urllib.parse.parse_qsl(body))
            proof = base64.urlsafe_b64encode(hashlib.sha256(form.get("code_verifier", "").encode()).digest()).decode()
            good = (form.get("code") == "code" and proof.rstrip("=") == cls.challenge
                    if form["grant_type"] == "authorization_code" else form["refresh_token"] == cls.refresh)
            if not good or form.get("client_secret") != "secret" or not form.get("resource", "").endswith("/mcp"):
                return self.answer(400, {"error": "invalid_grant"})
            cls.n += 1
            cls.valid, cls.refresh = "access%d" % cls.n, "refresh%d" % cls.n
            return self.answer(200, {"access_token": cls.valid, "refresh_token": cls.refresh, "expires_in": 3600})
        cls.seen.append(self.headers.get("Authorization"))
        if cls.seen[-1] not in ("Bearer %s" % cls.valid, "Bearer own"):
            return self.answer(401, {}, {"WWW-Authenticate": "Bearer"})
        asked = json.loads(body)
        self.answer(200, {"jsonrpc": "2.0", "id": asked.get("id"), "result": {"tools": [{"name": "ping"}]}})

    def stream(self, asked):
        """An answer as events: a comment, a question that has the answer's id, an answer on two lines."""
        McpServer.posts.append([asked.get("method"), self.headers.get("Mcp-Session-Id"), self.headers.get("MCP-Protocol-Version")])
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Mcp-Session-Id", "s1")
        self.end_headers()
        if "id" in asked and "method" in asked:
            self.wfile.write(b': hi\r\n\r\nevent: message\r\ndata: {"id": %d, "method": "ping"}\r\n\r\ndata: no json\r\n\r\n'
                             b'data: {"id": %d,\r\ndata:"result": {"protocolVersion": "P", "tools": [{"name": "ping"}]}}\r\n'
                             % (asked["id"], asked["id"]))
            # The first answer ends with the stream; a later one leaves it open.
            if asked["method"] != "initialize":
                self.wfile.write(b"\r\n")
                self.wfile.flush()
                McpServer.done.wait(20)

    def answer(self, status, said, headers={}):
        text = json.dumps(said).encode()
        self.send_response(status)
        for k, v in dict(headers, **{"Content-Type": "application/json", "Content-Length": str(len(text))}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(text)

    def log_message(self, *args):
        pass


def mcp_signins(tmp):
    """`mcp login` and what follows it, with the keychain and the browser stood in for."""
    client, signin, kept = context.mcp_client, context.mcp_client.mcp_signin, {}
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), McpServer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    spec = {"type": "http", "url": "http://127.0.0.1:%d/mcp" % server.server_address[1]}
    turned_away = []

    def browser(page, code="code"):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(page).query))
        McpServer.challenge = q["code_challenge"]
        for given in ("forged", q["state"]):
            try:
                urllib.request.urlopen(q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": code, "state": given}))
            except urllib.error.HTTPError as exc:
                turned_away.append((given, exc.code))

    def mcp(*args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = client.main(list(args))
        return code, out.getvalue()

    with unittest.mock.patch.object(signin, "load", lambda a: kept.get(a)), \
            unittest.mock.patch.object(signin, "save", kept.__setitem__), \
            unittest.mock.patch.object(signin, "STATE", tmp + "/not/yet"), \
            unittest.mock.patch.object(signin, "open_browser", browser), \
            unittest.mock.patch.object(client, "servers", lambda cwd=None: {
                "oauth": spec, "own": dict(spec, headers={"Authorization": "Bearer own"})}):
        code, out = mcp("tools", "oauth")
        expect(code == 1 and "`mcp login oauth`" in out, "mcp: a server that asks for a sign-in does not say how", out)
        code, out = mcp("login", "oauth")
        expect(code == 0 and "signed in, 1 tools" in out and turned_away == [("forged", 404)],
               "mcp login: the sign-in failed, or took an answer with another state", out, turned_away)
        acct = next(iter(kept), None)
        if acct:
            kept[acct]["expires_at"] = 1
            before, why = McpServer.n, client.probe(spec)
            expect(why is None and McpServer.n == before, "mcp: a probe renewed a sign-in, or took it for a missing one", why)
            expect(mcp("tools", "oauth") == (0, "ping  \n") and kept[acct]["refresh_token"] == McpServer.refresh,
                   "mcp: an ended sign-in was not renewed, or its new refresh token not kept", kept)
            McpServer.valid = "revoked"
            expect(mcp("tools", "oauth")[0] == 0, "mcp: a sign-in the server refused was not renewed")
            McpServer.valid = McpServer.refresh = "revoked"
            code, out = mcp("tools", "oauth")
            expect(code == 1 and "`mcp login oauth`" in out and not kept[acct],
                   "mcp: a sign-in that cannot be renewed does not ask for a new one", out, kept)
        del McpServer.seen[:]
        expect(mcp("tools", "own")[0] == 0 and set(McpServer.seen) == {"Bearer own"},
               "mcp: the config's own Authorization header was not used alone", McpServer.seen)
        code, out = mcp("login", "own")
        expect(code == 1 and "signs in with the Authorization header of its config" in out, "mcp login: a server with a header "
               "of its own gives", code, out)
        del McpServer.seen[:]
        why = client.probe(dict(spec, url=spec["url"][:-len("mcp")] + "moved", headers={"Authorization": "Bearer own"}))
        expect("redirects to" in str(why) and not McpServer.seen, "mcp: a redirect takes the config's headers along", why,
               McpServer.seen)
        for url, told in ((spec["url"][:-len("mcp")] + "short", "could not reach"), ("${FH_UNSET}/mcp", "not an http address")):
            why = client.probe(dict(spec, url=url))
            expect(told in str(why), "mcp: a server whose answer is cut short, or whose address is none, gives", url, why)
        for path, told in (("wrong", "the server refused the Authorization header of its config (HTTP 401)"),
                           ("broken", "the server answered HTTP 500")):
            why = client.probe(dict(spec, url=spec["url"][:-len("mcp")] + path, headers={"Authorization": "Bearer wrong"}))
            expect(why == told, "mcp: a server that refuses gives", path, why)
        start = time.time()
        with client.Client(dict(spec, url=spec["url"][:-len("mcp")] + "events")) as events:
            got = events.tools()
        McpServer.done.set()
        expect(got == [{"name": "ping"}] and time.time() - start < 10 and McpServer.posts == [
            ["initialize", None, None], [None, "s1", None], ["notifications/initialized", "s1", "P"], ["tools/list", "s1", "P"],
            [None, "s1", "P"]], "mcp: a server that answers with events gives, and hears", got, McpServer.posts)
    server.shutdown()
    server.server_close()


def signin_refusals(tmp):
    """`mcp login` on servers whose sign-in it must not follow, and what it sends to one it does."""
    signin = context.mcp_client.mcp_signin
    base, asked, kept, pages = "https://host", [], {}, []
    good = {"issuer": base, "authorization_endpoint": base + "/authorize", "token_endpoint": base + "/token",
            "registration_endpoint": base + "/register", "code_challenge_methods_supported": ["S256"],
            "scopes_supported": ["offline_access"], "authorization_response_iss_parameter_supported": True}
    usual = {"status": 401, "about": {"authorization_servers": [base]}, "server": good, "client": {"client_id": "me", "client_secret": "a/b"},
             "answer": {"code": "c", "iss": base}}

    def attempt(**changed):
        case = dict(usual, **changed)

        def fetch(url, form=None, body=None, headers=None):
            asked.append((url, form, body, headers))
            if url == base + "/mcp":
                return case["status"], {}, {"WWW-Authenticate": case.get("asks", 'Bearer scope="read write"')}
            if url == base + "/register":
                return case.get("code", 201), case["client"], {}
            if url == base + "/token":
                return 200, {"access_token": "t"}, {}
            return 200, case["about"] if "protected-resource" in url else case["server"], {}

        def browser(page):
            pages.append(dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(page).query)))
            if case["answer"]:
                urllib.request.urlopen(pages[-1]["redirect_uri"] + "?" + urllib.parse.urlencode(dict(case["answer"], state=pages[-1]["state"])))

        with unittest.mock.patch.object(signin, "fetch", fetch), unittest.mock.patch.object(signin, "open_browser", browser), \
                unittest.mock.patch.object(signin, "save", kept.__setitem__), unittest.mock.patch.object(signin, "WAIT_S", 0.5):
            try:
                signin.login(base + "/mcp", {}, {}, lambda said: None)
            except signin.SigninError as exc:
                return str(exc)

    for told, changed in (("it asks for no sign-in (HTTP 200)", {"status": 200}),
                          ("its metadata is for another server, https://evil/mcp", {"about": {"resource": "https://evil/mcp"}}),
                          ("no sign-in is described at https://host", {"server": dict(good, issuer="https://evil")}),
                          ("its sign-in does not support PKCE", {"server": dict(good, code_challenge_methods_supported=["plain"])}),
                          ("its sign-in takes only clients it knows", {"server": dict(good, registration_endpoint=None)}),
                          ("its sign-in did not take bitless as a client (HTTP 201)", {"client": {}}),
                          ("its sign-in did not take bitless as a client (HTTP 403)", {"code": 403}),
                          ("its sign-in page is not a web address", {"server": dict(good, authorization_endpoint="file:///x")}),
                          ("nobody signed in within 0 minutes", {"answer": None}),
                          ("the answer came from another sign-in than the one asked", {"answer": {"code": "c", "iss": "https://evil"}}),
                          ("the answer came from another sign-in than the one asked", {"answer": {"code": "c"}}),
                          ("the sign-in was refused (denied)", {"answer": {"error": "denied", "iss": base}})):
        said = attempt(**changed)
        expect(str(said).startswith(told) and not kept, "mcp login: %s gives" % changed, said, kept)
    said = attempt()
    _, form, _, headers = asked[-1]
    expect(said is None and list(kept.values())[0]["access_token"] == "t" and pages[-1]["scope"] == "read write offline_access"
           and form["code"] == "c" and headers["Authorization"] == "Basic " + base64.b64encode(b"me:a%2Fb").decode(),
           "mcp login: a client with a secret signs in with", said, pages[-1], form, headers)
    said = attempt(asks="Bearer", about=dict(usual["about"], scopes_supported=["all"]),
                   client=dict(usual["client"], token_endpoint_auth_method="client_secret_post"))
    _, form, _, headers = asked[-1]
    expect(said is None and pages[-1]["scope"] == "all offline_access" and form["client_secret"] == "a/b" and not headers,
           "mcp login: the scopes a server lists, or the way it wants the secret, is not taken", said, pages[-1], form, headers)
    for url, told in (("http://host/x", "not https"), ("ftp://localhost/x", "not https")):
        try:
            said = signin.fetch(url)
        except signin.SigninError as exc:
            said = str(exc)
        expect(told in str(said), "mcp login: a request to %s gives" % url, said)
    # Only an answer that the refresh token is over gives a sign-in up, and one that another run renewed is used as it is.
    now = time.time()
    held = {"method": "none", "client_id": "me", "token_endpoint": base + "/token", "access_token": "old", "refresh_token": "r",
            "resource": base + "/mcp"}
    for saved, status, said, want in (
            (dict(held, expires_at=now + 30), 200, {"access_token": "new", "expires_in": "3600"}, ("new", "r", 1)),
            (held, 200, {"access_token": "new", "refresh_token": "r2"}, ("new", "r2", 1)),
            (dict(held, access_token="theirs", expires_at=now + 600), 200, {"access_token": "new"}, ("theirs", "r", 0)),
            (dict(held, access_token="theirs", expires_at=now - 1), 200, {"access_token": "new"}, ("new", "r", 1)),
            (held, 400, {"error": "invalid_grant"}, (None, None, 1)), (held, 500, {}, ("old", "r", 1)),
            (held, 200, {}, ("old", "r", 1)), (dict(held, refresh_token=None), 200, {}, (None, None, 0))):
        kept, asked = {"a b": saved}, []
        with unittest.mock.patch.object(signin, "fetch", lambda url, form=None, **_: asked.append(form) or (status, said, {})), \
                unittest.mock.patch.object(signin, "load", kept.get), unittest.mock.patch.object(signin, "STATE", tmp), \
                unittest.mock.patch.object(signin, "save", kept.__setitem__), contextlib.suppress(signin.SigninError):
            signin.renew("a b", "old")
        left = kept["a b"] or {}
        expect((left.get("access_token"), left.get("refresh_token"), len(asked)) == want,
               "mcp: a sign-in to renew, answered with HTTP %d %s, is kept as" % (status, said), left, asked)
    expect([signin.ended({"expires_at": at}) for at in (None, now + 30, now + 90)] == [False, True, False],
           "mcp: a sign-in that is about to end is used, or a good one renewed")


# An MCP server on stdio that also says what is no message, asks its client things and pages its tools.
STDIO_SERVER = r"""
import json, os, sys, time
def say(**m): print(json.dumps(dict({"jsonrpc": "2.0"}, **m)), flush=True)
print("starting\n\n[1]", flush=True)
for line in sys.stdin:
    m = json.loads(line)
    open(sys.argv[1], "a").write(line)
    p, i = m.get("params") or {}, m.get("id")
    if m.get("method") == "initialize":
        say(id="p", method="ping"), say(id="r", method="roots/list"), say(method="notifications/message"), say(id=99, result={})
        say(id=i, result={"protocolVersion": "2025-06-18"})
    elif m.get("method") == "tools/list":
        tool = {"name": "two", "inputSchema": {"type": "object"}} if p.get("cursor") else {
            "name": "one", "description": " First line.\nSecond line."}
        say(id=i, result={"tools": [tool, {"no": "name"}], "nextCursor": None if p.get("cursor") else "2"})
    elif m.get("method") == "tools/call":
        if p["name"] == "dies":
            sys.exit("out of luck")
        if p["name"] == "refuses":
            say(id=i, error={"code": 1, "message": "not today"})
        elif p["name"] == "hangs":
            open(sys.argv[1], "w").write(str(os.getpid()))
            time.sleep(60)
        else:
            say(id=i, result={"echo": {"content": [{"type": "text", "text": json.dumps([p["arguments"], os.environ["GIVEN"]])}]},
                              "fails": {"content": [{"type": "text", "text": "bad"}], "isError": True},
                              "none": {"content": [], "structuredContent": {"a": "\u00e9"}},
                              "all": {"content": ["odd", {"type": "image", "mimeType": "image/svg+xml", "data": "aGk="},
                                                  {"type": "audio", "mimeType": "audio/../x", "data": "aGk="},
                                                  {"type": "resource", "resource": {"uri": "a:1", "text": "held"}},
                                                  {"type": "resource", "resource": {"uri": "a:2", "blob": "aGk="}},
                                                  {"type": "resource_link", "uri": "a:3"}, {"type": "new", "x": 1}]}}[p["name"]])
"""


def mcp_tools(tmp):
    """`mcp list`, `tools` and `call` on a server that runs on this machine."""
    client, program, heard = context.mcp_client, os.path.join(tmp, "server.py"), os.path.join(tmp, "heard")
    open(program, "w").write(STDIO_SERVER)
    known = {"local": {"command": state.PYTHON, "args": ["${FH_CHECK_PROGRAM}", heard], "env": {"GIVEN": "${FH_CHECK_GIVEN:-usual}"}},
             "gone": {"command": tmp + "/none"}, "old": {"type": "sse", "url": "http://127.0.0.1:1/sse?key=secret"}}

    def mcp(*args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), unittest.mock.patch.object(sys, "stdin", io.StringIO(stdin)):
            code = client.main(list(args))
        return code, out.getvalue(), err.getvalue()

    with unittest.mock.patch.object(client, "servers", lambda cwd=None: known), \
            unittest.mock.patch.object(client, "TIMEOUT_S", 10), \
            unittest.mock.patch.dict(os.environ, FH_CHECK_PROGRAM=program, FH_MCP_SAVE=os.path.join(tmp, "saved")):
        for args, want in ((("tools", "local"), (0, "one  First line.\ntwo  \n", "")),
                           (("tools", "local", "one"), (0, "one\nFirst line.\nSecond line.\n\nInput schema:\n{}\n", "")),
                           (("tools", "local", "three"), (1, "", "local has no tool 'three'; it has: one, two.\n")),
                           (("call", "local", "echo"), (0, '[{}, "usual"]\n', "")),
                           (("call", "local", "echo", '{"a": 1}'), (0, '[{"a": 1}, "usual"]\n', "")),
                           (("call", "local", "fails"), (1, "bad\n", "")),
                           (("call", "local", "none"), (0, '{\n "a": "é"\n}\n', "")),
                           (("call", "local", "refuses"), (1, "", "local: not today\n")),
                           (("tools", "gone"), (1, "", "gone: could not start `%s/none` (No such file or directory)\n" % tmp)),
                           (("tools", "old"), (1, "", "old: the old SSE transport is not supported; only stdio and streamable HTTP\n")),
                           (("login", "local"), (1, "local: runs on this machine and has no sign-in\n", "")),
                           (("tools", "nosuch"), (2, "", "No MCP server is called 'nosuch'; there are: local, gone, old.\n")),
                           (("call", "local", "echo", "[1]"), (2, "", 'The arguments must be a JSON object, e.g. \'{"path": "README.md"}\'.\n'))):
            got = mcp(*args)
            expect(got == want, "mcp: `mcp %s` gives" % " ".join(args), got)
        got = mcp("call", "local", "echo", "-", stdin='{"b": 2}')
        expect(got[:2] == (0, '[{"b": 2}, "usual"]\n'), "mcp: arguments on stdin give", got)
        for args in ((), ("nosuch",), ("tools",), ("call", "local"), ("call", "local", "echo", "{")):
            got = mcp(*args)
            expect(got[0] == 2 and not got[1] and got[2].startswith(("usage: mcp list", "The arguments are not valid JSON")),
                   "mcp: `mcp %s` is not refused" % " ".join(args), got)
        got = mcp("list")
        expect(got[0] == 0 and got[1].splitlines()[1:] == ["gone  stdio %s/none" % tmp, "old  sse http://127.0.0.1:1/sse  -- "
               "the old SSE transport is not supported; only stdio and streamable HTTP"], "mcp: the list is", got)
        answers = [json.loads(x) for x in open(heard).read().splitlines()[:3]]
        expect(answers[1:] == [{"jsonrpc": "2.0", "id": "p", "result": {}},
                               {"jsonrpc": "2.0", "id": "r", "error": {"code": -32601, "message": "not supported by this client"}}],
               "mcp: a server's own questions are answered with", answers)
        code, out, _ = mcp("call", "local", "all")
        saved = re.findall(r"saved to (\S+?)(?:;|\])", out)
        expect(code == 0 and [os.path.splitext(f)[1] for f in saved] == [".svg", ".bin"] and all(
            os.path.dirname(f) == os.path.join(tmp, "saved") and open(f).read() == "hi" for f in saved)
               and out.splitlines()[2:] == ["held", "[resource a:2]", "[resource a:3]", '{"type": "new", "x": 1}'],
               "mcp: a result's pictures, sounds and resources come as", out)
        got = mcp("call", "local", "dies")
        expect(got[0] == 1 and "the server stopped; it said:\n" in got[2] and "out of luck" in got[2],
               "mcp: a server that ends in a call gives", got)
        with unittest.mock.patch.object(client, "TIMEOUT_S", 1):
            got = mcp("call", "local", "hangs")
        expect(got[0] == 1 and "no answer from the server in 1 seconds" in got[2], "mcp: a server that never answers gives", got)
        time.sleep(0.2)
        with contextlib.suppress(ChildProcessError):
            expect(os.waitpid(int(open(heard).read()), os.WNOHANG)[0],
                   "mcp: a server that does not end with its input is left running")


def mcp_configs(tmp):
    """Config files in odd shapes, and what of a server's address is shown."""
    client, path = context.mcp_client, os.path.join(tmp, "odd.json")
    good = {"s": {"command": "true"}}
    for held, want in (("", {}), ("[]", {}), ('{"mcpServers": ["s"]}', {}), ('{"mcpServers": null}', {}),
                       (json.dumps({"mcpServers": good}), good)):
        open(path, "w").write(held)
        expect(client.servers_in(path) == want, "mcp: a config that holds %r is read as" % held, client.servers_in(path))
    for url, want in (("https://me:secret@host:8443/mcp?key=secret#secret", "https://host:8443/mcp"),
                      ("http://localhost:${PORT}/mcp", "http://localhost:${PORT}/mcp")):
        expect(client.redact(url) == want, "mcp: an address is shown as", client.redact(url))
    # Each server is named in every place from some point on, so its command tells which place won.
    home, repo, other, run = (os.path.join(os.path.realpath(tmp), n) for n in ("home", "repo", "other", "run.json"))
    inner = os.path.join(repo, "in")
    for folder in (home + "/.agents", inner, other):
        os.makedirs(folder)
    places = [home + "/.agents/mcp.json", None, repo + "/.mcp.json", inner + "/.mcp.json", None, None, other + "/.mcp.json", run]
    held = [{"s%d" % n: {"command": str(place)} for n in range(place, 8)} for place in range(8)]
    held[0].update(odd="x", none={"type": "http"})
    for path, found in zip(places, held):
        if path:
            json.dump({"mcpServers": found}, open(path, "w"))
    json.dump({"mcpServers": held[1], "projects": {repo: {"mcpServers": held[4]}, inner: {"mcpServers": held[5]}}},
              open(home + "/.claude.json", "w"))
    with unittest.mock.patch.dict(os.environ, HOME=home, FH_MCP_FILE=run, FH_MCP_PROJECTS=other, FH_WORKDIR=inner), \
            unittest.mock.patch.object(client, "_git_root", lambda folder: repo if folder.startswith(repo) else None):
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        for cwd in (inner, None):
            got = client.servers(cwd)
            expect([got.pop("s%d" % n, {}).get("command") for n in range(8)] == list("01234567") and not got, "mcp: the servers of all places together are", got)
        del os.environ["FH_MCP_FILE"], os.environ["FH_MCP_PROJECTS"]
        got = client.servers(repo)
        expect(got["s7"]["command"] == "4" and got["s3"]["command"] == "2", "mcp: the servers of one folder are", got)


def signin_file(tmp):
    """Where there is no keychain a sign-in is a file for this user alone, and gone when it is removed."""
    signin, acct = context.mcp_client.mcp_signin, "host/mcp 0123456789ab"
    with unittest.mock.patch.object(signin, "KEYCHAIN", False), unittest.mock.patch.object(signin, "STATE", tmp):
        none = signin.load(acct)
        for token in ("one", "two"):
            signin.save(acct, {"access_token": token})
        kept, files = signin.load(acct), {f: os.stat(os.path.join(tmp, f)).st_mode & 0o777 for f in os.listdir(tmp)}
        signin.save(acct, None)
        signin.save(acct, None)
        expect(none is None and kept == {"access_token": "two"} and files == {"mcp-0123456789ab.json": 0o600}
               and not os.listdir(tmp), "mcp: a sign-in in a file is not kept, not for this user alone, or not removed",
               none, kept, files, os.listdir(tmp))


def block(tmp):
    """The first message's block: one copy of an instruction file reached twice, and only reachable MCP servers."""
    a, b, c = (os.path.join(tmp, n) for n in ("user.md", "AGENTS.md", "copy.md"))
    open(a, "w").write("RULE-ALPHA\n")
    os.symlink(a, b)
    open(c, "w").write("RULE-ALPHA\n")
    held = context.front_matter("---\nname: 'go'\ndescription: On the words \"go\"\n---\nbody: no\n")
    expect(held == {"name": "go", "description": 'On the words "go"'}, "skills: a skill's own words lose their quotes", held)
    for name, text in (("folded", "---\n# mine\ndescription: >-\n  Two\n  lines\nother\n---\n"), ("plain", "No front matter."),
                       ("own", "---\ndisable-model-invocation: true\n---\n"), ("empty", None)):
        os.makedirs(os.path.join(tmp, "skills", name))
        if text:
            open(os.path.join(tmp, "skills", name, "SKILL.md"), "w").write(text)
    held = {name: row[1] for name, row in context.skills([tmp + "/none", tmp + "/skills"]).items()}
    expect(held == {"folded": "Two lines", "plain": ""}, "skills: a folder of them is read as", held)
    saved = context.user_files, context.project_files, context.skills, context.mcp_client.servers
    try:
        context.user_files, context.project_files = (lambda *_: [a]), (lambda cwd: [b, c])
        context.skills = lambda dirs: {}
        context.mcp_client.servers = lambda cwd: {"local": {"command": "true"},
                                                  "gone": {"type": "http", "url": "http://127.0.0.1:9/mcp"}}
        text = context.block(tmp)
    finally:
        context.user_files, context.project_files, context.skills, context.mcp_client.servers = saved
    expect(text.count("RULE-ALPHA") == 1 and "- local" in text and "- gone" not in text,
           "context block: an instruction file twice, or the wrong MCP servers", text[-300:])


def cli(tmp):
    """The wrapper's command line up to the point a run would start."""
    def wrapper(*args, message=("x",), fds=(), **env):
        # No vendor's CLI is on this PATH, so nothing past the refusals under test can start one.
        p = subprocess.run(PY + [os.path.join(SRC, "wrapper.py")] + ["run", "--dir", tmp] + list(args) + list(message), pass_fds=fds,
                           capture_output=True, text=True, env=dict(os.environ, PATH="/usr/bin:/bin", **env))
        return p.returncode, p.stdout + p.stderr

    code, out = wrapper("--session", "fh-check")
    expect(code == 2 and "--vendor" in out, "vendor: a run without --vendor was not refused", code, out)
    code, out = wrapper("--vendor", "claude", "--session", "fh-check", message=())
    expect(code == 2 and "the text is missing" in out, "a run without a task was not refused at once", code, out)
    code, out = wrapper("--vendor", "claude", "--session", "fh-check", message=(" \n",))
    expect(code == 2 and "the text is missing" in out, "a run with an empty task was not refused", code, out)
    for name in ("", ".", "../fh-check", "fh-check/..", "fh-check//a", "/fh-check"):
        code, out = wrapper("--vendor", "claude", "--session", name)
        expect(code == 2 and "a session's name cannot" in out, "label: %r, which leads out of its own folder, was not refused" % name,
               code, out)
    for tool in ("ask", "limits"):
        p = subprocess.run([state.PYTHON, os.path.join(SRC, tool + ".py"), "--vendor", "nosuch"], capture_output=True, text=True,
                           input="x")
        expect(p.returncode == 2 and "invalid choice: 'nosuch'" in p.stderr, "%s: an unknown vendor was not refused" % tool, p.stderr)
    run_dir = os.path.join(state.RUNS, "fh-check-%d" % os.getpid())
    os.makedirs(run_dir)
    try:
        code, out = wrapper("--vendor", "claude", "--skip-version-check", "--session", os.path.basename(run_dir), "--dir", tmp + "/gone")
        expect(code == 1 and out == "there is no folder %s/gone\n" % os.path.realpath(tmp)
               and not os.path.exists(os.path.join(run_dir, "label.json")),
               "a run in a folder that is gone was not refused, or keeps the label", code, out)
        shutil.rmtree(run_dir)
        os.makedirs(run_dir)
        # A sub-run whose folder leads out of its parent's by the time its wrapper looks.
        r, w = os.pipe()
        os.write(w, json.dumps({"within": os.path.join(os.path.realpath(tmp), "parent")}).encode() + b"\n")
        code, out = wrapper("--vendor", "claude", "--skip-version-check", "--inherit", str(r), "--session", os.path.basename(run_dir),
                            fds=(r,))
        os.close(r), os.close(w)
        expect(code == 1 and "is not inside" in out and os.listdir(run_dir) == [], "sub-run: one whose folder is outside "
               "the folder of the run that started it is not refused", code, out)
        for owner, vendor, resume, told in (("other", "agy", (), "runs on other"),
                                            ("agy", "agy", ("--vendor-session", SID), "agy has no session"),
                                            ("claude", "claude", ("--vendor-session", SID), "claude has no session")):
            kept = {"vendor": owner, "session": "known"}
            json.dump(kept, open(os.path.join(run_dir, "label.json"), "w"))
            code, out = wrapper("--vendor", vendor, "--skip-version-check", *resume, "--session", os.path.basename(run_dir), HOME=tmp)
            expect(code == 1 and told in out and json.load(open(os.path.join(run_dir, "label.json"))) == kept
                   and (resume or not os.path.exists(os.path.join(run_dir, "log.txt"))),
                   "label: another vendor's label was not refused before the run, or a resume of a session the vendor "
                   "does not have changed the label (%s)" % told, code, out)
        # The label restarted once before: its first status line after a resume counts that session too.
        home, paths = os.environ["HOME"], []
        os.environ["HOME"] = tmp
        try:
            for sid in ("first", SID):
                paths.append(claude.session_path(os.path.realpath(tmp), sid))
                os.makedirs(os.path.dirname(paths[-1]), exist_ok=True)
                open(paths[-1], "w").write(jsonl(session("claude", STEPS)))
        finally:
            os.environ["HOME"] = home
        json.dump({"vendor": "claude", "session": SID, "earlier": ["first"]},
                  open(os.path.join(run_dir, "label.json"), "w"))
        code, out = wrapper("--vendor", "claude", "--skip-version-check", "--vendor-session", SID, "--session", os.path.basename(run_dir),
                            HOME=tmp)
        config = os.path.join(run_dir, "mcp-config.json")
        env = json.load(open(config))["mcpServers"]["fh"]["env"] if os.path.exists(config) else {}
        expect(env.get("FH_EARLIER") == paths[0], "resume: the status line does not count the label's earlier session",
               env.get("FH_EARLIER"), out)
        # The folder's AGENTS.md may now be a sandboxed shell's link: a resume takes the block saved before, or none.
        os.remove(os.path.join(run_dir, "label.json"))
        if spawn.NO_RULES:
            for flag in ("--sandbox", "--hide"):
                code, out = wrapper("--vendor", "claude", flag, os.devnull, "--session", "fh-check")
                expect(code == 1 and out.count("\n") == 1 and flag in out, "%s is not refused where it cannot work" % flag,
                       code, out)
            return
        saved = os.path.join(tmp, ".gemini", "antigravity-cli", "brain", SID, ".system_generated", "logs")
        os.makedirs(saved)
        open(os.path.join(saved, "transcript_full.jsonl"), "w").write(jsonl(session("agy", STEPS)))
        for block in ("", "SAVED-BLOCK"):
            if block:
                open(os.path.join(run_dir, "context.txt"), "w").write(block)
            code, out = wrapper("--vendor", "agy", "--skip-version-check", "--sandbox", os.devnull, "--vendor-session", SID,
                                "--session", os.path.basename(run_dir), HOME=tmp)
            agent = "".join(open(f).read() for f in glob.glob(run_dir + "/.agents/agents/*"))
            expect(agent and block in agent and "RULE-ALPHA" not in agent, "sandbox: a resumed agy run's prompt holds "
                   "what its folder names now, or not the block saved before", agent[-300:], out)
    finally:
        shutil.rmtree(run_dir)


def person_and_project(tmp):
    """Which instruction files and skills a run gets: the person's, then the project's from the repository's root down."""
    home = os.path.realpath(tmp)
    repo, deep = os.path.join(home, "code", "repo"), os.path.join(home, "code", "repo", "a", "b")

    def write(path, text):
        os.makedirs(os.path.dirname(os.path.join(home, path)), exist_ok=True)
        with open(os.path.join(home, path), "w") as f:
            f.write(text)

    def skill(path, what):
        write(path + "/SKILL.md", "---\ndescription: %s\n---\n" % what)

    def given(cwd, **asked):
        said = context.block(cwd, **asked)
        files = re.findall(r'<(user|project)_instructions path="%s/([^"]*)">\n(.*?)\n</' % re.escape(home), said, re.S)
        return files, re.findall(r"(?m)^- (.*)$", said.partition("<skills>")[2].partition("</skills>")[0]), said

    write(".agents/AGENTS.md", "MINE\n@more.md\n@gone.md\n@more.md is named\n")
    write(".agents/more.md", "\nMORE\n\n")
    write("code/AGENTS.md", "ABOVE THE REPOSITORY")
    write("code/repo/AGENTS.md", "ROOT")
    write("code/repo/CLAUDE.md", "ROOT, FOR CLAUDE CODE")
    write("code/repo/a/CLAUDE.md", "MIDDLE")
    write("code/repo/a/b/AGENTS.md", "x" * context.MAX_CHARS + "CUT")
    write("profile/CLAUDE.md", "PROFILE")
    write("sent.md", "MIDDLE\n")
    write("plain/in/AGENTS.md", "PLAIN")
    write("plain/AGENTS.md", "OUTSIDE")
    subprocess.run(["git", "init", "-q", repo], check=True)
    skill(".agents/skills/both", "the first")
    skill(".agents/skills/hers", "hers")
    skill(".claude/skills/both", "the second")
    skill(".claude/skills/same", "one file")
    skill(".claude/skills/taken", "the person's")
    skill("code/repo/.claude/skills/taken", "the project's")
    skill("code/repo/a/b/.agents/skills/deep", "of the folder")
    skill("profile/skills/profiled", "of the profile")
    os.symlink(os.path.join(home, ".claude", "skills", "same"), os.path.join(repo, ".claude", "skills", "same"))
    mine = ("user", ".agents/AGENTS.md", "MINE\nMORE\n@gone.md\n@more.md is named")
    with unittest.mock.patch.object(context, "HOME", home), unittest.mock.patch.dict(os.environ, HOME=home), \
            unittest.mock.patch.object(context.mcp_client, "servers", lambda cwd: {}):
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        files, listed, said = given(deep)
        cut = files.pop()
        expect(files == [mine, ("project", "code/repo/AGENTS.md", "ROOT"), ("project", "code/repo/a/CLAUDE.md", "MIDDLE")],
               "instructions: not the person's and then the project's from its repository's root down", files)
        expect(cut[2] == "x" * context.MAX_CHARS + "\n…[truncated; full file: %s/AGENTS.md]" % deep,
               "instructions: a long file is not cut, or its place is not told", cut[2][-90:])
        expect(listed == ["both: the second", "hers: hers (%s/.agents/skills/hers/SKILL.md)" % home, "same: one file",
                          "taken: the project's (%s/.claude/skills/taken/SKILL.md)" % repo,
                          "deep: of the folder (%s/.agents/skills/deep/SKILL.md)" % deep]
               and "read %s/.claude/skills/<name>/SKILL.md" % home in said,
               "skills: the wrong one of a name, or not the path it is read from", listed)
        files, listed, _ = given(repo + "/a", profile="~/profile", sent="~/sent.md")
        expect([row[1] for row in files] == ["profile/CLAUDE.md", "code/repo/AGENTS.md"] and listed[0] == "profiled: of the "
               "profile" and not any("hers" in row for row in listed),
               "profile: the person's own files stay, or a file that the vendor sends itself comes twice", files, listed)
        files, listed, _ = given(home + "/plain/in", own=())
        expect(files == [mine, ("project", "plain/in/AGENTS.md", "PLAIN")] and len(listed) == 4,
               "instructions: a folder in no repository gets those above it", files, listed)
        files, listed, _ = given(repo, folder=False)
        expect(files == [mine] and "taken: the person's" in listed, "context block: the folder is not left out", files, listed)
    with unittest.mock.patch.object(context, "HOME", home + "/none"), \
            unittest.mock.patch.dict(os.environ, HOME=home + "/none"):
        expect(context.block(home, folder=False) == "", "context block: one that holds nothing is sent")


def subrun_client(tmp):
    """`bitless run` and `send` in a run's shell, with a program that says what it got in the wrapper's place."""
    tmp = os.path.realpath(tmp)
    queue, run_dir, work, program = (os.path.join(tmp, n) for n in ("queue", "run", "work", "program"))
    for d in (run_dir, work + "/in"):
        os.makedirs(d)
    open(program, "w").write("#!%s\n" % state.PYTHON + """
import json, os, signal, sys, time
argv = sys.argv[1:]
given = json.loads(os.fdopen(int(argv[argv.index("--inherit") + 1])).readline())
print(argv[2], argv[argv.index("--session") + 1], argv[argv.index("--dir") + 1] if "--dir" in argv else None, given["message"], flush=True)
if given["message"] == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    print("ready", flush=True)
if given["message"] in ("stubborn", "long"):
    time.sleep(60)
sys.exit(3)
""")
    os.chmod(program, 0o755)
    broker = spawn.Broker(queue, "fh-check", run_dir, work, "claude", {"model": None, "effort": None})
    env = dict(os.environ, FH_SPAWN_QUEUE=queue)

    def start(*args, **kw):
        return subprocess.Popen([os.path.join(ROOT, "src", "bin", "bitless")] + list(args), env=env, cwd=work, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True, **kw)

    def until(done):
        end = time.time() + 15
        while not done() and time.time() < end:
            time.sleep(0.05)

    def alive(pid):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, 0)
            return True

    def printed():
        return "".join(open(f).read() for f in glob.glob(queue + "/*.out"))

    with unittest.mock.patch.object(spawn.state, "PYTHON", program), unittest.mock.patch.object(spawn, "STOP_S", 1):
        broker.start()
        try:
            for args, want in ((("run", "--session", "a", "do é"), "run fh-check/sub/a %s do é\n" % work),
                               (("run", "--session", "b", "--dir", "in", "x"), "run fh-check/sub/b %s/in x\n" % work),
                               (("run", "--session", "c", "--file", "-"), "run fh-check/sub/c %s from stdin\n" % work)):
                run = start(*args, stdin=subprocess.PIPE)
                got = run.communicate("from stdin", timeout=20)[0], run.returncode
                expect(got == (want, 3), "sub-run: `bitless %s` prints and exits with" % " ".join(args), got)
            for args in (("run", "--session", "d", "x", "--file", "-"), ("run", "--session", "d"),
                         ("send", "--session", "a", "x", "--vendor", "codex"), ("send", "--session", "a", "x", "--dir", "in")):
                run = start(*args, stdin=subprocess.DEVNULL)
                got = run.communicate(timeout=20)[0], run.returncode
                expect(got[1] == 2 and got[0].startswith("usage: bitless"), "sub-run: `bitless %s` is not refused" % " ".join(args), got)
            json.dump({"vendor": "claude"}, open(os.path.join(run_dir, "sub", "a", "label.json"), "w"))
            run = start("send", "--session", "a", "more")
            got = run.communicate(timeout=20)[0], run.returncode
            expect(got == ("send fh-check/sub/a None more\n", 3), "sub-run: `bitless send` prints and exits with", got)
            held, going = broker.ended()
            expect([d[:2] for d in held] == [("a", 3), ("b", 3), ("c", 3), ("a", 3)] and not going and not glob.glob(queue + "/*.up"),
                   "sub-run: the ends to tell the model of are", held, going)
            waits = start("run", "--session", "long", "long")
            until(lambda: "sub/long" in printed())
            os.killpg(waits.pid, signal.SIGTERM)
            said = waits.communicate(timeout=20)[0]
            expect(waits.returncode == 130 and "stopped waiting; run long keeps going" in said and len(broker.pids()) == 1
                   and broker.ended()[1] == ["long"], "sub-run: one whose command is stopped does not go on, or this is not told",
                   waits.returncode, said, broker.ended())
            stays = start("run", "--session", "stays", "stubborn")
            until(lambda: "ready" in printed())
            pids = broker.pids()
        finally:
            broker.stop()
        said = stays.communicate(timeout=20)[0]
        gone = [not alive(pid) for pid in pids]
        expect(gone == [True, True] and stays.returncode == 128 + signal.SIGKILL and [d[:2] for d in broker.ended()[0]] == [
            ("long", 128 + signal.SIGTERM), ("stays", 128 + signal.SIGKILL)], "sub-run: a stop leaves one at work, or tells "
            "its end wrong", gone, stays.returncode, said)
    log = [json.loads(line) for line in open(run_dir + "/children.jsonl")]
    expect([e["event"] for e in log] == ["start", "end"] * 3 + ["message", "end", "start", "start", "end", "end"],
           "sub-run: the log of them is", log)


def client_prompts(tmp):
    """What an ACP client's prompt comes to: its files, its instructions, and bb's skill list with each folder named once."""
    import acp
    got = acp.content([{"type": "text", "text": "Look"}, {"type": "resource_link", "uri": "file:///a%20b.txt"},
                       {"type": "resource_link", "uri": "https://x/y"}, {"type": "image", "data": ""},
                       {"type": "resource", "resource": {"uri": "u:1", "text": "held"}}, {"type": "resource", "resource": {"uri": "u:2"}}])
    expect(got == ("Look\n\nAttached: /a b.txt\n\nAttached: https://x/y\n\nAttached: u:1\nheld\n\nAttached: u:2\n(not text)", None),
           "acp: a prompt's blocks come to", got)
    head = "bb skills are reusable instruction folders. Read one.\n\nAvailable bb skills:\n"
    rows = "- a: Does a. (SKILL.md: /s/a/SKILL.md)\n- thread-list: Lists. (SKILL.md: /s/thread-list/SKILL.md)\n"
    got = acp.content([{"type": "text", "text": "<system_instructions>\nBe kind.\n%s%s</system_instructions>" % (head, rows)}])
    expect(got == ("", "Be kind.\nbb skills: when the task matches one, first read /s/<name>/SKILL.md.\n- a: Does a.\n"
                       "- also there: thread-list\n"), "acp: a client's instructions come to", got)
    odd = head + "- a: no path\n"
    expect(acp.shorter(odd) == odd, "acp: a skill list in another form is changed", acp.shorter(odd))


def refusals(tmp):
    """Arguments that cannot go together, each refused before anything starts."""
    def tool(name, *args, **env):
        # None of the variables a run gives its shell.
        env = dict({k: os.environ[k] for k in ("HOME", "FH_STATE", "TMPDIR") if k in os.environ}, PATH="/usr/bin:/bin", **env)
        p = subprocess.run([state.PYTHON, os.path.join(SRC, name + ".py")] + list(args), capture_output=True, text=True, cwd=tmp,
                           stdin=subprocess.DEVNULL, env=env)
        return p.returncode, p.stdout + p.stderr

    text, name = os.path.join(tmp, "text"), "fh-check-none-%d" % os.getpid()
    open(text, "w").write("x")
    start = ("run", "--vendor", "claude", "--session", name)
    for args, code, told in (
            (("send", "--session", name, "x"), 2, "there is no session " + name),
            (("send", "--session", name, "--dir", tmp, "x"), 2, "--dir and --vendor-session go with run"),
            (start + ("--file", text, "x"), 2, "the text is given twice"),
            (start + ("--max-limit-wait", "soon", "x"), 2, "invalid --max-limit-wait 'soon'"),
            (start + ("--sandbox", os.devnull, "--hide", os.devnull, "x"), 2, "pick one")):
        got = tool("wrapper", *args)
        expect(got[0] == code and told in got[1] and "Traceback" not in got[1] and not os.path.exists(os.path.join(state.RUNS, name)),
               "`bitless %s` is not refused, or leaves a run's folder" % " ".join(args), got)
    asked = "run", "--session", "a"
    for args, code, told in ((asked, 2, "give the text once"), (asked + ("--file", text, "x"), 2, "give the text once"),
                             (("send", "--session", "a", "--model", "m", "x"), 2, "keeps its folder, vendor and model"),
                             (asked + ("x",), 1, "not inside a run")):
        got = tool("spawn", *args)
        expect(got[0] == code and told in got[1], "sub-run: `bitless %s` is not refused" % " ".join(args), got)
    for name, args, env, told in (("ctx", (), {}, "not available in this run"), ("ctx", (), {"CTX_DIR": tmp}, "session file not found"),
                                  ("view", (text,), {}, "not inside a run")):
        got = tool(name, *args, FH_VENDOR="claude", **env)
        expect(got[0] == 1 and told in got[1], "%s: outside a run it says" % name, got)
    for args, told in (((tmp + "/none.png",), "No such file"), ((text,), "is not a png, jpeg, gif or webp image"), ((), "usage: view")):
        got = tool("view", *args, FH_VIEW_QUEUE=os.path.join(tmp, "queue"))
        expect(got[0] == 1 and told in got[1] and not os.path.exists(os.path.join(tmp, "queue")), "view: %s gives" % (args,), got)


def acp_edges(tmp):
    """What a client can get wrong, or a damaged run folder, ends in one answer each; the server goes on."""
    runs, cli = os.path.join(tmp, "runs"), {"models": [("m1", "One")], "efforts": ["low"], "model": None, "effort": None}
    for name, text in (("good", json.dumps({"vendor": "claude", "workdir": tmp})), ("half", '{"vendor": "cla'), ("list", "[]")):
        os.makedirs(os.path.join(runs, name))
        open(os.path.join(runs, name, "label.json"), "w").write(text)
    asked = [("session/new", {"cwd": "relative"}), ("session/new", {"cwd": tmp + "/none"}), ("session/new", {"cwd": tmp}),
             ("session/list", {}), ("session/load", {"sessionId": "half"}), ("session/fork", {"sessionId": "none"}),
             ("session/fork", {"sessionId": "good"}), ("session/prompt", {"sessionId": "none"}), ("session/nosuch", {}),
             ("session/list", [1]), ("session/resume", {"sessionId": "good", "cwd": tmp}),
             ("session/set_config_option", {"sessionId": "good", "configId": "nosuch"}),
             ("session/set_config_option", {"sessionId": "good", "configId": "model", "value": "m1"}),
             ("session/set_config_option", {"sessionId": "good", "configId": "model", "value": "default"}),
             ("session/cancel", {"sessionId": "good"}), ("_session/steering", {"sessionId": "good", "prompt": []}),
             ("session/prompt", {"sessionId": "good", "prompt": [{"type": "text", "text": "hi"}]})]
    lines = b"".join(json.dumps({"id": n, "method": m, "params": p}).encode() + b"\n" for n, (m, p) in enumerate(asked))
    out = io.StringIO()
    typed = io.TextIOWrapper(io.BytesIO(b'{"id": "\xff\n' + lines), encoding="utf-8")
    with unittest.mock.patch.object(acp, "RUNS", runs), unittest.mock.patch.object(claude, "choices", lambda: cli), \
            unittest.mock.patch.object(claude, "forks", lambda: True), unittest.mock.patch.object(sys, "stdin", typed), \
            unittest.mock.patch.object(sys, "stdout", out), \
            unittest.mock.patch.object(acp.subprocess, "Popen", side_effect=OSError("no more processes")):
        acp.Server(["--vendor", "claude", "--model", "own"]).serve()
    said = [json.loads(line) for line in out.getvalue().splitlines()]
    got = {m["id"]: m for m in said if m.get("id") is not None}
    expect(said[0].get("error", {}).get("code") == acp.NOT_JSON, "acp: bytes that are no text end the server or get no answer", said[:1])
    for n, code, told in ((0, acp.BAD_PARAMS, "cwd is not a folder"), (1, acp.BAD_PARAMS, "cwd is not a folder"),
                          (4, acp.NOT_FOUND, "half not found"), (5, acp.NOT_FOUND, "none not found"),
                          (6, acp.FAILED, "no conversation to fork yet"), (7, acp.NOT_FOUND, "none not found"),
                          (8, acp.NO_METHOD, "session/nosuch"), (9, acp.FAILED, ""), (11, acp.BAD_PARAMS, "no option nosuch"),
                          (16, acp.FAILED, "no more processes")):
        error = got.get(n, {}).get("error") or {}
        expect(error.get("code") == code and told in error.get("message", ""), "acp: %s %s gets" % asked[n], got.get(n))
    model = {n: (got.get(n, {}).get("result") or {}).get("configOptions", [{}])[0] for n in (2, 12, 13)}
    expect([model[n].get("currentValue") for n in (2, 12, 13)] == ["own", "m1", "default"]
           and model[2].get("options") == [{"value": "own", "name": "own"}, {"value": "m1", "name": "One"}],
           "acp: the model picker shows", model)
    expect([s["sessionId"] for s in (got.get(3, {}).get("result") or {}).get("sessions", [])] == ["good"],
           "acp: one damaged run hides the others from the list", got.get(3))
    expect(got.get(14, {}).get("result", 0) is None and got.get(15, {}).get("result", {}).get("outcome") == "promptRequired"
           and not os.listdir(os.path.join(runs, "good", "inbox")),
           "acp: a stop or a message without a running turn, or a prompt whose run did not start stays in the inbox", got.get(14), got.get(15))


def acp_ends(tmp):
    """What a client is told when a run ends in an unusual way."""
    server, sent = object.__new__(acp.Server), []
    server.send, server.vendor, server.choice = sent.append, "claude", {"model": None, "effort": None}
    run_dir = os.path.join(tmp, "s")
    os.makedirs(os.path.join(run_dir, "inbox"))
    with unittest.mock.patch.object(acp, "RUNS", tmp), unittest.mock.patch.object(acp.threading, "Thread"):
        session = acp.Session(server, "s", tmp, None)
    for code, log, limit, unread, cancelled, want in (
            (0, "", None, (), None, {"stopReason": "end_turn"}),
            (acp.STOPPED, "", None, (), None, {"stopReason": "cancelled"}),
            (None, "", None, (), 1, {"stopReason": "cancelled"}),
            (1, "it broke\n", None, (), None, "bitless ended: it broke"),
            (0, "dropped", None, ("m",), None, "bitless ended: dropped"),
            (acp.LIMIT, "x\nlast line\n", None, (), None, "last line"),
            (acp.LIMIT, "", None, (), None, "Usage limit reached"),
            (acp.LIMIT, "last line", "{", (), None, "last line"),
            (acp.LIMIT, "last line", '{"pid": 1, "message": "of an earlier run"}', (), None, "last line"),
            (acp.LIMIT, "last line", '{"pid": 7, "message": "until 5pm"}', (), None, "until 5pm")):
        open(session.log, "w").write(log)
        path = os.path.join(run_dir, "limit.json")
        if limit:
            open(path, "w").write(limit)
        session.child = types.SimpleNamespace(pid=7, returncode=code, poll=lambda: code)  # noqa: B023
        session.prompt, session.unread, session.cancelled = "p", set(unread), cancelled
        session.look()
        got = sent.pop() if sent else {}
        expect(session.prompt is None and got.get("id") == "p" and (got.get("result") or (got.get("error") or {}).get("message")) == want,
               "acp: a run that ends with %s, %r and %s tells the client" % (code, log, limit), got)
    # A look that fails still answers the prompt.
    session.prompt = "p"
    with unittest.mock.patch.object(session, "look", side_effect=ValueError("odd")), unittest.mock.patch.object(
            acp.time, "sleep", side_effect=[None, KeyboardInterrupt]), contextlib.suppress(KeyboardInterrupt):
        session.follow()
    expect(session.prompt is None and "odd" in str(sent), "acp: a prompt stays without an answer when its run cannot be read", sent)
    # The first line of a tried-out CLI version is shown, once.
    del sent[:]
    open(session.log, "w").write("version check: 1.2 is new\nmore\n")
    session.child = types.SimpleNamespace(pid=7, returncode=None, poll=lambda: None)
    session.prompt, session.cancelled = "p", None
    session.look()
    session.look()
    expect([m["params"]["update"]["content"]["text"] for m in sent] == ["version check: 1.2 is new\n"],
           "acp: the version check is shown as", sent)


def shell_tool(tmp):
    """The model's one tool as its CLI calls it: what is no call for it, and a call the shell never gets."""
    env = dict(os.environ, FH_VENDOR="claude", FH_SHELL_DIR=os.path.join(tmp, "none"), FH_DESCRIBE="1")
    call = {"method": "tools/call", "params": {"name": "bash"}}
    asked = [{"id": 1, "method": "initialize", "params": {"protocolVersion": "v"}}, {"method": "notifications/initialized"},
             {"id": 2, "method": "ping"}, {"id": 3, "method": "nosuch"}, {"id": 4, "method": "tools/list"},
             {"id": 5, "method": "tools/call", "params": {"name": "other"}}, dict(call, id=6)]
    asked += [dict(call, id=n, params={"name": "bash", "arguments": {"command": "echo x", "timeout_s": t}})
              for n, t in enumerate((0, 86401, True, "5"), 7)]
    # The shell that is gone is waited for; a clock that jumps ends the wait at once.
    late = "import sys, time; sys.path.insert(0, %r); import bash_server; bash_server.SHELL_WAIT_S = 0.3; bash_server.main()" % SRC
    # One that the CLI gave up on is not run: before it began, and while it waits for a shell. A line can be any JSON.
    given = [{"id": n, "method": "tools/call", "params": {"name": "bash", "arguments": {"command": "true"}}} for n in (1, 2, 3)] + [
        [], {"method": "notifications/cancelled", "params": {"requestId": 1}}, {"method": "notifications/cancelled", "params": {"requestId": 2}}]
    said = subprocess.run([state.PYTHON, "-c", late], input=jsonl(given), capture_output=True, text=True, cwd=tmp, env=dict(
        os.environ, FH_VENDOR="claude", FH_SHELL_DIR=os.path.join(tmp, "no-shell"))).stdout
    said = {m["id"]: m["result"]["content"][0]["text"] for m in map(json.loads, said.splitlines())}
    expect(2 not in said and "the call was dropped" in said.get(1, "the call was dropped") and "is gone" in said[3],
           "shell tool: a call that was dropped is run", said)
    p = subprocess.run([state.PYTHON, "-c", late], capture_output=True, text=True, env=env, cwd=tmp,
                       input="\n\nnot json\n" + "\n".join(map(json.dumps, asked + [
                           dict(call, id=11, params={"name": "bash", "arguments": {"command": "echo x"}}),
                           dict(call, id=12, params={"name": "bash", "arguments": {"command": " "}})])))
    said = {m["id"]: m for m in map(json.loads, p.stdout.splitlines())}
    text = {n: m["result"]["content"][0]["text"] for n, m in said.items() if "content" in m.get("result", {})}
    tool = said.get(4, {}).get("result", {}).get("tools", [{}])[0].get("inputSchema", {})
    expect(sorted(said) == list(range(1, 13)) and said[1]["result"]["protocolVersion"] == "v" and said[2]["result"] == {}
           and said[3]["error"]["code"] == -32601 and tool.get("required") == ["description", "command"]
           and list(tool["properties"]) == ["description", "command", "timeout_s"], "shell tool: its answers", said, p.stderr[-500:])
    expect(text[5] == "unknown tool" and all("command must be a non-empty string" in text[n] for n in (6, 12))
           and all("timeout_s must be between" in text[n] for n in range(7, 11)) and "the command was not run" in text[11],
           "shell tool: a call it cannot run gives", text)


def vendor_errors(tmp):
    """What a vendor's CLI answers when it fails, or in a form that is not expected."""
    cli = "#!%s -I\nimport json, sys\nfor line in sys.stdin:\n    m = json.loads(line)\n    if m.get('id') == %r:\n" \
          "        print(json.dumps({'id': m['id'], 'method': 'its own request'}))\n" \
          "        print(json.dumps({'id': m['id'], 'error': {'message': 'broke'}}), flush=True)\n" \
          "    elif 'id' in m:\n        print(json.dumps({'id': m['id'], 'result': {}}), flush=True)\n"
    for name, step, call in (("codex", "account/read", lambda: ask_codex("account/read")),
                             ("agy", "session/fork", lambda: agy.fork("s", tmp))):
        path = os.path.join(tmp, name)
        open(path, "w").write(cli % (state.PYTHON, step))
        os.chmod(path, 0o755)
        told = None
        with unittest.mock.patch.dict(os.environ, PATH=tmp + ":" + os.environ["PATH"]):
            try:
                call()
            except RuntimeError as e:
                told = str(e)
        expect(told == "%s: %s: broke" % (name, step), "%s: a request that it refuses gives" % name, told)
    later, past = "2099-01-02T00:00:00Z", "2001-01-01T00:00:00Z"
    rows = ["Gemini\tDaily\t0%\t" + later, "Gemini\tHourly\t0%\t" + past, "Claude\tDaily\t40%\t" + later,
            "Claude\tDaily\t0%\tsoon", "a line"]
    for out, model, want in ((rows, "gemini-4", 2099), (rows, "claude-5", None), (rows, None, 2099), (rows, "other", 2099), ([], None, None)):
        with unittest.mock.patch.object(agy.subprocess, "run", return_value=types.SimpleNamespace(stdout="\n".join(out))):
            at = agy.plan_reset(model)
        expect((at and (at + timedelta(days=2)).year) == want, "agy: the reset of %s in its usage" % model, at)
    with unittest.mock.patch.object(agy.subprocess, "run", side_effect=OSError):
        expect(agy.plan_reset() is None, "agy: a usage that cannot be read gives a reset")
    blocks = [{"type": "text", "text": "a"}]
    whole, half = ([{"type": "text", "text": t}] for t in (json.dumps({"content": blocks}, separators=(",", ":")), '{"content":[{'))
    expect((codex.unpacked(whole), codex.unpacked(half), codex.unpacked(None)) == (blocks, half, None), "codex: a large result is read as",
           codex.unpacked(whole), codex.unpacked(half))
    expect(codex.price("nosuch", {}) is None, "codex: a model without a price costs", codex.price("nosuch", {}))


def ask_codex(method):
    with codex.served() as ask:
        return ask(method)


def label_refusals(tmp):
    """A message to a run whose label cannot take it is refused, and does not stay in its inbox for a later run."""
    name, gone = "fh-check-label-%d" % os.getpid(), os.path.join(os.path.realpath(tmp), "gone")
    run_dir, rules = os.path.join(state.RUNS, name), {"sandbox_rules": "(version 1)", "hide_rules": None}
    try:
        open(os.path.join(tmp, "rules"), "w").write("(version 1)(allow default)")
        for known, flags, told in (
                ({"workdir": gone}, [], "there is no folder " + gone),
                ({"workdir": tmp, "settings": rules}, ["--sandbox", os.path.join(tmp, "rules")],
                 spawn.NO_RULES or "ran under other --sandbox or --hide rules"),
                ({"workdir": tmp, "session": SID}, [], "claude has no session %s for" % SID)):
            os.makedirs(run_dir, exist_ok=True)
            json.dump(dict({"vendor": "claude"}, **known), open(os.path.join(run_dir, "label.json"), "w"))
            p = subprocess.run([state.PYTHON, os.path.join(SRC, "wrapper.py"), "send", "--session", name, "--skip-version-check"] + flags + ["x"],
                               capture_output=True, text=True, stdin=subprocess.DEVNULL, env=dict(os.environ, HOME=tmp))
            left = os.listdir(os.path.join(run_dir, "inbox")) if os.path.isdir(os.path.join(run_dir, "inbox")) else []
            expect(p.returncode == 1 and told in p.stderr and "Traceback" not in p.stderr and not left,
                   "bitless send: to a label with %s it says" % known, p.returncode, p.stderr[-400:], left)
        p = subprocess.run([state.PYTHON, os.path.join(SRC, "wrapper.py"), "resume", "--session", name, "x"], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, env=dict(os.environ, HOME=tmp))
        expect(p.returncode == 2 and "resume takes no text" in p.stderr, "bitless resume: with a text it says", p.stderr[-300:])
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def leftovers(tmp):
    """Answers that are rare: broken, empty or cut short ones, each read or refused in words."""
    import mcp_client
    import shelld
    patch = unittest.mock.patch.object

    def told(call, *kinds):
        try:
            return call()
        except kinds as e:
            return "%s: %s" % (type(e).__name__, e)

    # Codex's picture, its requests and its calls.
    with unittest.mock.patch.dict(os.environ, HOME=tmp):
        for line, said in (('{"type": "error", "message": "no plan"}', "no plan"),
                           ('{"type": "turn.failed", "error": {"message": "too much"}}', "too much"), ('{"type": "err', None)):
            got = codex.image_result('{"type": "thread.started", "thread_id": "t"}\n' + line)
            expect(got == (None, said), "image: without a picture, %s from Codex says" % line, got)
    live, sent = object.__new__(codex.Live), []
    live.send = sent.append
    expect(live.read({"id": 7, "method": "approval/ask"}) == [] and sent[0]["id"] == 7 and sent[0]["error"]["code"] == -32601,
           "codex: a request of its own is answered with", sent)
    # Claude's streamed pieces and a reset of a kind it does not know.
    live = object.__new__(claude.Live)
    live.message = None
    got = [live.read({"type": "stream_event", "event": e}) for e in (
        {"type": "message_start", "message": {"id": "m1"}}, {"delta": {"text": "a"}}, {"delta": {"thinking": "b"}}, {})]
    expect(got == [[], [("text", "m1", "a")], [("thought", "m1", "b")], []], "claude: the streamed pieces are read as", got)
    # MCP and its sign-in.
    server = mcp_client.Stdio({"command": "/usr/bin/true", "args": []})
    server.proc.wait()
    got = told(lambda: [server.send({"id": n}) for n in range(3)], mcp_client.McpError)
    expect("the server stopped" in str(got), "mcp: a message to a server that has ended gives", got)
    server.close()
    got = told(lambda: mcp_client.Http.receive(types.SimpleNamespace(inbox=[]), 1), mcp_client.McpError)
    expect("did not hold the reply" in str(got), "mcp: an answer without the reply gives", got)
    with patch(mcp_signin.urllib.request, "urlopen", side_effect=OSError("no route")):
        got = told(lambda: mcp_signin.fetch("https://x.test/a"), mcp_signin.SigninError)
        expect("could not reach x.test (no route)" in str(got), "mcp login: a server out of reach gives", got)
    with patch(mcp_signin, "fetch", lambda url: (404, {"a": 1}, {})):
        expect(mcp_signin._first(["a", "b"]) == {}, "mcp login: pages that are not there are taken")
    with patch(mcp_signin.sys, "platform", "linux"), patch(mcp_signin.shutil, "which", lambda name: "/bin/" + name):
        for env, opens in (({}, None), ({"DISPLAY": ":0"}, "/bin/xdg-open"), ({"WAYLAND_DISPLAY": "w"}, "/bin/xdg-open")):
            with unittest.mock.patch.dict(os.environ, env, clear=True):
                expect(mcp_signin.opener() == opens, "mcp login: on Linux with %s it opens addresses with" % env, mcp_signin.opener())
    # Limits, a skill's head, pictures.
    expect(limits.parse_wait(None) is None and limits.parse_wait(timedelta(1)) == timedelta(1), "limits: a wait that is read already changes")
    got = limits.named_reset(re.compile(r"(?P<mon>\w+) (?P<day>\d+) (?P<h>\d+)(?P<m>)(?P<ap>pm)"), "Feb 31 3pm")
    expect(got is None, "limits: a day that does not exist is read as", got)
    got = context.front_matter("---\n# note: x\nname: a\nno pair\n---\nbody: b")
    expect(got == {"name": "a"}, "skills: a head with a comment and a line without a value is read as", got)
    got = [context.front_matter(text) for text in ("", "name: a\n---\n")]
    expect(got == [{}, {}], "skills: an empty file, or one without a head, is read as", got)
    cut = png(4, 4, bytes(64))[:18]
    open(tmp + "/cut.png", "wb").write(cut)
    with patch(view, "SIPS", False):
        expect(view.size_of(tmp + "/cut.png") is None, "view: a picture cut short has the size", view.size_of(tmp + "/cut.png"))
    # A long output cut by bytes, never inside a letter.
    text = "\u20ac" * 5000
    with patch(shelld, "MAX_BYTES", 1000):
        got = shelld.truncate_middle(text, "/o")
        lost = re.search(r"\[(\d+) bytes truncated; full output in /o\]", got)
        kept = len(re.sub(r"\n\u2026.*\u2026\n", "", got).encode())
        expect(len(got.encode()) <= 1000 and "\ufffd" not in got and lost and int(lost.group(1)) + kept == 15000,
               "shell: an output of 15000 bytes cut to 1000 comes to", len(got.encode()), got[330:420])
    # The shell's own command line, and what is no command of ctx.
    here, state_dir = os.path.join(SRC, "shelld.py"), tmp + "/shell"
    os.makedirs(state_dir)
    env = dict(os.environ, HOME=tmp, FH_SHELL_CLEAN="1")
    daemon = subprocess.Popen(PY + [here, "serve", state_dir, tmp], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        end = time.time() + 10
        while not shelld.is_up(state_dir) and time.time() < end:
            time.sleep(0.05)
        ask = lambda *a: subprocess.run(PY + [here, *a], capture_output=True, text=True, env=env, timeout=30)  # noqa: E731
        got = json.loads(ask("run", state_dir, "echo hi").stdout or "{}")
        expect("hi" in str(got), "shell: a command from the command line gives", got)
        expect(ask("interrupt", state_dir).returncode == 0 and ask("stop", state_dir).returncode == 0 and daemon.wait(10) is not None,
               "shell: it does not end when the command line stops it")
        expect("Traceback" not in ask().stderr and ask().returncode == 1, "shell: without arguments it says", ask().stderr[-300:])
    finally:
        if daemon.poll() is None:
            daemon.kill()
    open(tmp + "/session", "w").close()
    p = subprocess.run(PY + [os.path.join(SRC, "ctx.py"), "what"], capture_output=True, text=True, env=dict(env, CTX_DIR=tmp, CTX_SESSION=tmp + "/session"))
    expect(p.returncode == 1 and "usage: ctx" in p.stderr, "ctx what: it says", p.stderr[-300:])


def unlucky(tmp):
    """Work that fails halfway: a file, a process or a program that is gone by the time it is needed."""
    import mcp_client
    import shelld
    patch, tmp = unittest.mock.patch.object, os.path.realpath(tmp)

    # A picture that the plan was spent on, and no program to convert it.
    made, out = os.path.join(tmp, "made.png"), os.path.join(tmp, "a.jpg")
    open(made, "wb").write(png(4, 4, bytes(48)))
    open(os.path.join(tmp, "a.png"), "w").write("the person's own")
    with patch(image, "make", lambda *a: made), patch(image, "makers", lambda: ["codex"]), \
            patch(image, "change", side_effect=view.NoTool("needs a program")):
        said = exits(lambda: image.main(["x", "--out", out, "--vendor", "codex"]))
    kept = re.search(r"the picture is (\S+); to convert it needs a program", str(said))
    expect(kept and image.kind_of(kept.group(1)) == "png" and open(os.path.join(tmp, "a.png")).read() == "the person's own",
           "image: a picture that cannot be converted is lost, or takes the place of another", said)
    # A large picture that no program can change.
    broken = os.path.join(tmp, "broken.png")
    open(broken, "wb").write(png(4000, 4, bytes(48000)))
    open(os.path.join(tmp, "sips"), "w").write('#!/bin/sh\ncase "$*" in *--out*) exit 1;; esac\nexec /usr/bin/sips "$@"\n')
    os.chmod(os.path.join(tmp, "sips"), 0o755)
    p = subprocess.run(PY + [os.path.join(SRC, "view.py"), broken], capture_output=True, text=True,
                       env=dict(os.environ, FH_VIEW_QUEUE=os.path.join(tmp, "queue"), FH_VENDOR="claude", PATH=tmp))
    expect(p.returncode == 1 and p.stderr.startswith("view: the picture is too large, and to scale or convert it "),
           "view: a large picture that cannot be read gives", p)
    # The server of the one tool: a status line without the context editor, one whose session cannot be read, and a call
    # that comes while the run restarts.
    session_file = os.path.join(tmp, "session.jsonl")
    open(session_file, "w").write("".join(json.dumps(r) + "\n" for r in session("claude", [("user", "a", None), ("say", "b", None)])))
    script = """
import json, sys
sys.path.insert(0, %r)
import bash_server as b
said = [b.footer(3, 40)]
b.CTX = True
b.ctx.live = lambda *a: 1 / 0
said.append(b.footer(3, 40))
b.ctx.PAUSED = b.__file__
said.append(b.handle({"method": "tools/call", "params": {"name": "bash", "arguments": {"command": "touch ran"}}}) is b.HOLD)
# A dropped call restarts nothing, and its pictures go nowhere.
b.ctx.PAUSED, b.ctx.RESTART, b.VIEW_QUEUE = "paused-1", "restart-1", "queue-1"


def run(*a):
    open("restart-1", "w").close()
    open("queue-1", "w").write("image/png\\tx\\n")
    return 1, "out"


b.run_bash = run
for dropped in ((), {7}):
    b.dropped = dropped
    got = b.handle({"id": 7, "method": "tools/call", "params": {"name": "bash", "arguments": {"command": "x"}}})
    said.append([got is b.HOLD, b.os.path.exists("paused-1"), b.os.path.exists("restart-1"), len(got["content"]) if got is not b.HOLD else 0])
    for f in ("paused-1", "restart-1"):
        b.os.path.exists(f) and b.os.remove(f)
print(json.dumps(said))
""" % SRC
    p = subprocess.run([state.PYTHON, "-c", script], capture_output=True, text=True, cwd=tmp, env=dict(
        os.environ, FH_VENDOR="claude", FH_SHELL_DIR=tmp, FH_TRANSCRIPT=session_file, FH_CTX=""))
    got = json.loads(p.stdout or "[]")
    expect(got[3:] == [[True, True, True, 0], [False, False, False, 1]], "shell tool: a dropped call restarts the conversation, or gives "
           "its picture to another one", got[3:], p.stderr[-500:])
    expect(got[0].startswith("[bitless] call 3 | context 1.0K") and "over 2K: ?" in got[1] and got[2]
           and not os.path.exists(os.path.join(tmp, "ran")), "shell tool: its status line, and a call during a restart", got, p.stderr[-500:])
    # A sub-run that ends before it reads its settings, and an answer whose file somebody made first.
    queue, run_dir = os.path.join(tmp, "queue.d"), os.path.join(tmp, "run")
    os.makedirs(queue)
    os.makedirs(run_dir)
    broker = spawn.Broker(queue, "fh-check", run_dir, tmp, "claude", {"model": None, "effort": None})
    json.dump({"label": "gone", "folder": tmp, "message": "x" * 100000}, open(os.path.join(queue, "1.req"), "w"))
    with patch(spawn.subprocess, "Popen", lambda *a, **kw: types.SimpleNamespace(returncode=-9)):
        broker.take("1")
    broker.reap("1")
    expect(open(os.path.join(queue, "1.exit")).read() == "137\n" and not broker.children, "sub-run: one killed at its start ends with",
           os.listdir(queue))
    os.symlink(os.path.join(tmp, "elsewhere"), os.path.join(queue, ".2.exit"))
    broker.finish("2", 0)
    expect(not os.path.exists(os.path.join(tmp, "elsewhere")), "sub-run: an exit code is written through a link")
    # A bash that is gone, with its terminal.
    bash = object.__new__(shelld.Bash)
    bash.fd, bash.pid = os.open(os.devnull, os.O_RDWR), subprocess.Popen(["/usr/bin/true"], stdout=subprocess.DEVNULL).pid
    os.waitpid(bash.pid, 0)
    expect(bash.foreground() is None and not bash.alive() and bash.interrupt(os.path.join(tmp, "mark"), 0.1) is False,
           "shell: a bash that is gone is interrupted, or stops the daemon")
    os.close(bash.fd)
    # MCP.
    expect(mcp_client.probe({"command": "x"}) is None, "mcp: a server of this machine is started to look at it")
    with patch(mcp_client, "Client", side_effect=ValueError("odd")):
        got = mcp_client.probe({"url": "http://127.0.0.1:1/"})
        expect(got == "could not start (odd)", "mcp: a server that fails in a new way gives", got)
    p = subprocess.run(PY + [os.path.join(SRC, "mcp_client.py"), "nosuch"], capture_output=True, text=True)
    expect(p.returncode == 2 and p.stderr.startswith("usage: mcp list"), "mcp: a command it does not have gives", p)
    for body in (b"<html>", b"[1]"):
        page = unittest.mock.MagicMock(status=200, headers={}, **{"read.return_value": body})
        with patch(mcp_signin.urllib.request, "urlopen", return_value=page):
            got = mcp_signin.fetch("https://x.test/a")
            expect(got == (200, {}, {}), "mcp login: a page that is no JSON object is read as", got)
    for program, want in (("/bin/open", [["/bin/open", "https://x"]]), (None, [])):
        opened = []
        with patch(mcp_signin, "opener", lambda: program), patch(  # noqa: B023
                mcp_signin.subprocess, "Popen", lambda argv, **kw: opened.append(argv)):  # noqa: B023
            mcp_signin.open_browser("https://x")
        expect(opened == want, "mcp login: with %s the browser gets" % program, opened)
    # A call of Codex whose arguments cannot be read is shown as it is.
    call = {"type": "response_item", "payload": {"type": "function_call", "name": "bash", "call_id": "c", "arguments": "{half"}}
    rows = export("codex", os.path.join(tmp, "codex"), [("user", "a", None), ("raw", call, None), ("result", "r", "c"), ("say", "b", None)])
    expect("{half" in str(rows), "ctx (codex): a call with broken arguments becomes", rows)
    # The version an update left in place, and one it removed.
    program = os.path.join(tmp, ".local/share/claude/versions/1.2")
    os.makedirs(os.path.dirname(program))
    open(program, "w").close()
    os.chmod(program, 0o755)
    with unittest.mock.patch.dict(os.environ, HOME=tmp):
        got = claude.installed("1.2"), claude.installed("1.3")
    expect(got == (program, None), "claude: the installed versions are", got)


def acp_races(tmp):
    """Two things at once in the ACP server: a second prompt, a run that starts or goes while a client looks at it."""
    runs, sent = os.path.join(tmp, "runs"), []
    patch = unittest.mock.patch.object

    def refused(call):
        try:
            return "done: %s" % (call(),)
        except acp.Error as e:
            return "%s %s" % (e.body["code"], e)

    for name in ("a", "b"):
        os.makedirs(os.path.join(runs, name, "inbox"))
        json.dump({"vendor": "claude", "workdir": tmp}, open(os.path.join(runs, name, "label.json"), "w"))
    text = [{"type": "text", "text": "hi"}]
    with patch(acp, "RUNS", runs), patch(acp.threading, "Thread"), patch(claude, "choices", lambda: {
            "models": [], "efforts": [], "model": None, "effort": None}):
        server = acp.Server(["--vendor", "claude"])
        server.send = sent.append
        s = server.sessions["a"] = acp.Session(server, "a", tmp, None)
        s.prompt = 1
        expect(str(acp.BUSY) in refused(lambda: s.ask(2, text)) and s.prompt == 1 and not os.listdir(os.path.join(runs, "a", "inbox")),
               "acp: a second prompt while one is answered")
        json.dump({"vendor": "claude", "workdir": "/elsewhere"}, open(os.path.join(runs, "a", "label.json"), "w"))
        got = [refused(lambda: s.steer(text))]
        s.prompt = None
        got.append(refused(lambda: s.ask(2, text)))
        expect(all("is gone or runs in another folder now" in g for g in got) and not os.listdir(os.path.join(runs, "a", "inbox")),
               "acp: a message to a session that another run took over", got)
        # A message that came as the run was ending starts the next one.
        s.child, s.prompt, starts = types.SimpleNamespace(pid=7, returncode=0, poll=lambda: 0), 3, []
        path = spawn.post(os.path.join(runs, "a", "inbox"), "late", None)
        s.unread = {spawn.message_id(path)}
        with patch(s, "start", lambda: starts.append(1)):
            s.look()
        expect(starts == [1] and s.prompt == 3, "acp: a message that came as the run was ending", starts, s.prompt, sent)
        # One that could not start leaves nothing that the next prompt would wait for.
        s.prompt, held = None, os.listdir(os.path.join(runs, "a", "inbox"))
        with patch(s, "start", unittest.mock.Mock(side_effect=OSError("no more processes"))), patch(s, "moved", lambda: False):
            with contextlib.suppress(OSError):
                s.ask(4, text)
        expect((s.prompt, s.unread, os.listdir(os.path.join(runs, "a", "inbox"))) == (None, set(), held),
               "acp: after a run that could not start", s.prompt, s.unread)
        # The shell is gone when its output is asked for.
        s.calls, s.looked = ["c"], 0
        expect(refused(s.output) == "done: None" and not s.shown, "acp: the output of a shell that is gone")
        with patch(claude, "forks", lambda: False):
            got = refused(lambda: server.fork({"sessionId": "b"}, 4))
            expect("cannot fork a session" in got, "acp: a fork that the CLI cannot do", got)
        with open(os.path.join(runs, "b", "lock"), "w") as held, patch(acp, "working", lambda path: False):
            fcntl.flock(held, fcntl.LOCK_EX)
            got = refused(lambda: server.delete({"sessionId": "b"}, 5))
            expect("run b is working" in got and os.path.exists(os.path.join(runs, "b", "label.json")),
                   "acp: a run that starts as its session is deleted", got)
        times = os.path.getmtime
        with patch(acp.os.path, "getmtime", lambda p: times(p + "/gone" if "/a/" in p else p)):
            got = server.list({}, 6)
            expect([x["sessionId"] for x in got["sessions"]] == ["b"], "acp: a run that is deleted while they are listed", got)
        for flag in ("--sandbox", "--hide"):
            with patch(spawn, "NO_RULES", "only on macOS"):
                got = exits(lambda: acp.Server(["--vendor", "claude", flag, "/none"]))  # noqa: B023
                expect("only on macOS" in str(got), "acp: %s where there is none" % flag, got)


def subrun(tmp):
    """The broker's command for a sub-run: another vendor's run gets the parent's settings, but not its model, and an
    effort that vendor has."""
    started = []
    queue, run_dir, work = (os.path.join(os.path.realpath(tmp), n) for n in ("queue", "run", "work"))
    for d in (queue, run_dir, work):
        os.makedirs(d)
    broker = spawn.Broker(queue, "fh-check", run_dir, work, "claude",
                          {"model": "opus", "effort": "max", "profile": "/p", "no_ctx": False})
    popen = spawn.subprocess.Popen
    spawn.subprocess.Popen = lambda argv, **kw: started.append((argv, os.dup(kw["pass_fds"][0])))
    try:
        asked = (None, None), ("nosuch", None), ("codex", None), ("agy", None), ("agy", "m")
        for n, (vendor, model) in enumerate(asked):
            json.dump({"label": "s%d" % n, "folder": work, "message": "x", "model": model, "vendor": vendor},
                      open(os.path.join(queue, "%d.req" % n), "w"))
            broker.take("%d" % n)
        # A message to the first of them, then to a run there is none of.
        json.dump({"vendor": "claude"}, open(os.path.join(run_dir, "sub", "s0", "label.json"), "w"))
        for n, label in ((7, "s0"), (8, "other")):
            json.dump({"label": label, "message": "y"}, open(os.path.join(queue, "%d.req" % n), "w"))
            broker.take("%d" % n)
    finally:
        spawn.subprocess.Popen = popen
    json.dump({"label": "unborn", "folder": work, "message": "x"}, open(os.path.join(queue, "9.req"), "w"))
    with unittest.mock.patch.object(spawn.subprocess, "Popen", side_effect=OSError("no more processes")):
        broker.take("9")
    unborn = [open(os.path.join(queue, "9." + x)).read() for x in ("exit", "out")]
    expect(unborn == ["1\n", "bitless: the run did not start (no more processes)\n"] and "9" not in broker.children,
           "sub-run: one whose process does not start ends with", unborn)
    os.symlink(tmp + "/none", os.path.join(queue, "19.out"))
    for n, (told, asked) in enumerate((("a name is letters", {"label": "../x"}), ("the text is empty", {"message": " "}),
                                       ("'-m x' is not a model name", {"model": "-m x"}), ("already used in this run", {"label": "s0"}),
                                       ("is not a folder inside", {"folder": tmp}), ("is not a folder inside", {"folder": work + "/none"}),
                                       ("keeps its vendor and model", {"label": "s0", "folder": None, "model": "m"}),
                                       ("not an object", []), ("cannot write the output file", {})), 11):
        with open(os.path.join(queue, "%d.req" % n), "w") as f:
            json.dump(dict({"label": "new", "folder": work, "message": "x"}, **asked) if asked != [] else [], f)
        broker.take("%d" % n)
        ended = [open(os.path.join(queue, "%d.%s" % (n, x)), errors="replace").read() if os.path.exists(os.path.join(queue, "%d.%s" % (n, x)))
                 else None for x in ("exit", "out")]
        expect(ended[0] == "1\n" and (n == 19 or told in ended[1]) and not os.path.exists(os.path.join(run_dir, "sub", "new")),
               "sub-run: a request to refuse (%s) ends with" % told, ended)
    refused = open(os.path.join(queue, "1.out")).read() if os.path.exists(os.path.join(queue, "1.out")) else ""
    sent = [(argv, json.loads(os.fdopen(fd).readline())) for argv, fd in started]
    argv, settings = sent.pop()
    expect(argv[3:] == ["send", "--session", "fh-check/sub/s0", "--inherit", argv[7], "--skip-version-check"]
           and settings == {"message": "y", "within": work}
           and "no run other yet" in open(os.path.join(queue, "8.out")).read(), "sub-run: a message to a started run "
           "does not go to its label alone, or one to an unknown label starts something", argv, settings)
    took = [(argv[argv.index("--vendor") + 1], "--skip-version-check" in argv, s["model"], s["effort"], s["profile"])
            for argv, s in sent]
    expect(took == [("claude", True, "opus", "max", "/p"), ("codex", False, None, "max", "/p"),
                     ("agy", False, None, "xhigh", "/p"), ("agy", False, "m", None, "/p")]
           and "is not a vendor" in refused, "sub-run: the vendor, the skipped version check, model, effort and "
           "profile of a run on the parent's vendor and on the others, or an unknown vendor's refusal", took, refused)
    # Runs that end while the model works: one it waited for, one whose end it does not know, one without output, and one
    # whose output the shell replaced with a pipe; and two that end alike, of which it waited for the second.
    alike = "same end" * spawn.TAIL_CHARS
    for rid, text in (("a", "waited for"), ("b", "not seen"), ("c", ""), ("e", "E" + alike), ("f", "F" + alike)):
        open(os.path.join(queue, rid + ".out"), "w").write(text + "\n")
    os.mkfifo(os.path.join(queue, "d.out"))
    broker.children = {rid: {"proc": types.SimpleNamespace(returncode=0, poll=lambda: 0), "label": rid,
                             "pipe": open(os.devnull)} for rid in "abcdef"}
    reaping = threading.Thread(target=lambda: [broker.reap(rid) for rid in "abcdef"], daemon=True)
    reaping.start()
    reaping.join(5)
    broker.seen("[exit code 0]")
    broker.seen("waited for\n[exit code 0]")
    broker.seen("%s\n[exit code 0]" % alike)
    broker.seen("F%s\n[exit code 0]" % alike)
    told = not reaping.is_alive() and broker.ended()
    expect(told == ([("b", 0, "not seen\n"), ("c", 0, "\n"), ("d", 0, "(its output is gone)"), ("e", 0, "E%s\n" % alike)],
                    []), "sub-run: the model is not told of each end it has not seen, once", told)
    # Requests that no client makes: a folder, one too deep to read, a name that is none.
    os.mkdir(os.path.join(queue, "g.req"))
    open(os.path.join(queue, "h.req"), "w").write("[" * 100000)
    open(os.path.join(queue, "i.req"), "w").write('{"label": "i", "message": "x", "folder": "\\ud800"}')
    broker.start()
    until = time.time() + 5
    while broker.ended()[1] and time.time() < until:
        time.sleep(0.1)
    answered = [os.path.exists(os.path.join(queue, rid + ".exit")) for rid in "ghi"]
    expect(all(answered) and broker.is_alive() and not broker.ended()[1], "sub-run: a request that cannot be read ends the "
           "broker, or keeps the run waiting", answered, broker.ended())
    # A client that has yet to ask is waited for, but not without end, and one that is gone is not.
    gone = subprocess.Popen(["/usr/bin/true"])
    gone.wait()
    for pid in (os.getpid(), gone.pid):
        open(os.path.join(queue, "%d.up" % pid), "w").close()
    waits = broker.ended()
    with unittest.mock.patch.object(spawn, "START_S", -1):
        late = broker.ended()
    expect(waits == ([], ["(starting)"]) and len(late[0]) == 1 and "has not started within" in late[0][0][2] and not late[1]
           and broker.ended() == ([], []), "sub-run: one that has yet to start is told as", waits, late)
    broker.stop()
    # The stop of a run answers what it had not started yet, and ends a run of its own that ignores the signal.
    broker = spawn.Broker(queue, "fh-check", run_dir, work, "claude", {})
    json.dump({"label": "late", "folder": work, "message": "x"}, open(os.path.join(queue, "j.req"), "w"))
    deaf = subprocess.Popen(["/bin/sh", "-c", "trap '' TERM; echo on; while :; do sleep 0.1; done"], stdout=subprocess.PIPE)
    deaf.stdout.readline()
    broker.children = {"k": {"proc": deaf, "label": "k", "pipe": open(os.devnull)}}
    with unittest.mock.patch.object(spawn, "STOP_S", 0.3):
        broker.stop()
    code = deaf.poll()
    deaf.kill()
    deaf.stdout.close()
    got = [open(os.path.join(queue, name)).read().strip() for name in ("j.exit", "j.out", "k.exit")]
    expect(code == -signal.SIGKILL and got[0] == "1" and "stopped by the user" in got[1] and got[2] == "137",
           "sub-run: a stop leaves a request without an answer, or a deaf run alive", code, got)


def session(vendor, steps, sid="aaaa", stamp=None):
    """A vendor's session file as dicts, for steps of (kind, text, call): kind is user, call, result, say or raw."""
    lines, at, used = [], {}, {"input_tokens": 1000, "output_tokens": 10}
    for kind, text, call in ((s + (None,))[:3] for s in steps):
        k, model = len(lines), kind in ("call", "say")
        if kind == "raw":
            lines.append(text)
        elif vendor == "claude":
            said = {"type": "tool_use", "id": call, "input": {"command": text}} if kind == "call" else {
                "type": "text", "text": text}
            body = {"role": "user", "content": text if kind == "user" else [
                {"type": "tool_result", "tool_use_id": call, "content": text}]}
            if model:
                # Claude Code writes one API message as a line per block, all with the message's id.
                mid = lines[-1]["message"]["id"] if lines[-1]["type"] == "assistant" else "%s-m%d" % (sid, k)
                body = {"id": mid, "role": "assistant", "model": "claude-haiku-4-5", "content": [said], "usage": used}
            # A result hangs off the line of its own call, which with parallel calls is not the line before it.
            parent = at.get(call) if kind == "result" else lines[-1]["uuid"] if lines else None
            lines.append({"type": "assistant" if model else "user", "uuid": "%06d-%s" % (k, sid), "parentUuid": parent,
                          "message": body})
            if stamp:
                lines[-1]["timestamp"] = stamp
            at.update({call: lines[-1]["uuid"]} if kind == "call" else {})
        elif vendor == "codex":
            part = {"type": "output_text" if kind == "say" else "input_text", "text": text}
            item = {"type": "message", "id": "msg_%06d" % k, "role": "user" if kind == "user" else "assistant",
                    "content": [part]}
            if kind == "call":
                item = {"type": "function_call", "id": "fc_%06d" % k, "name": "bash", "namespace": "mcp__fh",
                        "call_id": call, "arguments": json.dumps({"command": text})}
            elif kind == "result":
                item = {"type": "function_call_output", "id": "fco_%06d" % k, "call_id": call, "output": [part]}
            lines.append({"type": "response_item", "payload": item})
            if model:
                lines.append({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}})
                lines.append({"type": "token_usage_record", "payload": {"usage": used}})
        else:
            step = {"user": {"type": "USER_INPUT", "content": "<USER_REQUEST>\n%s\n</USER_REQUEST>" % text},
                    "call": dict(used, type="PLANNER_RESPONSE", model="gemini-4-hydrogen-low", content="",
                                 tool_calls=[{"name": "bash", "args": {"command": text, "toolSummary": "x"}}]),
                    "result": {"type": "GENERIC", "content": "Created At: 2026\nCompleted At: 2026\n%s" % text},
                    "say": dict(used, type="PLANNER_RESPONSE", model="gemini-4-hydrogen-low", content=text)}[kind]
            lines.append(dict(step, step_index=k))
    return lines


def jsonl(rows):
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


def ctx_run(vendor, folder, *args):
    """ctx.py as the model's shell runs it, on the session file in the folder: its exit code and what it printed."""
    p = subprocess.run(PY + [os.path.join(SRC, "ctx.py")] + list(args), capture_output=True, text=True,
                       env=dict(os.environ, FH_VENDOR=vendor, CTX_DIR=folder,
                                CTX_SESSION=os.path.join(folder, "session.jsonl")))
    return p.returncode, p.stdout + p.stderr


def export(vendor, folder, steps, sid="aaaa"):
    """The rows `ctx` writes for a session of these steps, or what it printed when it refused."""
    os.makedirs(folder, exist_ok=True)
    for name in set(os.listdir(folder)) - {"seed.json", "paused.json"}:
        os.remove(os.path.join(folder, name))
    open(os.path.join(folder, "session.jsonl"), "w", encoding="utf-8", errors="backslashreplace").write(
        jsonl(session(vendor, steps, sid)))
    code, out = ctx_run(vendor, folder)
    return out if code else [json.loads(x) for x in open(os.path.join(folder, "context.jsonl"), encoding="utf-8")]


def shape(rows):
    return [(r["role"], r["content"]) for r in rows] if isinstance(rows, list) else rows


def sessions(tmp):
    """Each vendor's session file as rows, with a call still running and after the vendor's compaction; then Claude
    Code's parallel calls, the second attaching an image."""
    for name in PACKED:
        folder = os.path.join(tmp, name + "-rows")
        rows = export(name, folder, STEPS)
        expect(shape(rows) == ROWS and [r["id"] for r in rows if r["role"] == "tool_result"] == ["r1", "r2"]
               and len({r["id"] for r in rows}) == 6, name + " rows: a session's lines are not read as its rows", rows)
        running = export(name, folder, STEPS[:5] + [("call", "sleep 9", "call_3")])
        expect(shape(running) == ROWS[:5], name + " rows: the message whose call is still running is exported", running)
        packed = export(name, folder, STEPS + [("raw", PACKED[name][0]), ("say", "after")])
        expect(shape(packed) == PACKED[name][1] + [("assistant", "after")],
               name + " rows: after a compaction the rows are not what the vendor kept and what came after", packed)
        # The CLI was stopped in the middle of a character.
        path = os.path.join(folder, "cut.jsonl")
        open(path, "wb").write(jsonl(session(name, STEPS)).encode() + b'{"type": "\xe2\x82')
        vendor = {"claude": claude, "codex": codex, "agy": agy}[name]
        expect(len(vendor.rows(path)) == 6 and vendor.usage(path) and vendor.turns(path)
               and not vendor.result(path)["ended"], name + " rows: a session file that ends in half a character")
        told = "fix the </USER_REQUEST> tag"
        expect(shape(export(name, folder, [("user", told), ("say", "done")]))[:1] == [("user", told)],
               name + " rows: a message that holds agy's closing tag is cut there")
        # An output with a number of its own.
        own = export(name, folder, STEPS[:2] + [("result", "[r0]\n[bitless] r7 ~1 tok | context 1", "call_1"),
                                                ("say", "done")])
        expect([r["id"] for r in own if r["role"] == "tool_result"] == ["r7"],
               name + " rows: a result's id is not the number in its status line", own)
    got = [ctx.flat([{"type": "text", "text": "seen"}, {"type": "image"}]), ctx.flat(None)]
    expect(got == ["seen\n[image]", ""], "ctx: a picture without its file, or a message without content, is", got)
    expect(len(ctx.largest([{"id": "r%d" % n, "tokens": 12345} for n in range(1000, 1040)])) < 120,
           "status line: the list of large results has no cap")
    image = [{"type": "text", "text": "attached /p.png (9x9)"}, {"type": "image", "source": {}}]
    both = export("claude", folder, [STEPS[0], ("say", "two at once"), ("call", "echo one", "A"),
                                     ("call", "view p.png", "B"), ("result", "one", "A"), ("result", image, "B")])
    expect(shape(both)[1:] == [("assistant", "two at once\n$ echo one\n$ view p.png"), ("tool_result", "one"),
                               ("tool_result", "attached /p.png (9x9)\n[image: /p.png]")],
           "claude rows: one message with two calls, the second attaching an image, is not read as its rows", both)


def session_facts(tmp):
    """What each vendor's own files say of a run: its turns, tokens and cost, how it ended, and the person's servers."""
    def put(name, rows):
        open(os.path.join(tmp, name), "w").write(jsonl(rows))
        return os.path.join(tmp, name)

    for vendor, name, holds, prompts in ((claude, "claude", 1010, 3), (codex, "codex", 1010, 3), (agy, "agy", 1000, 1)):
        path = put(name + "-facts.jsonl", session(name, STEPS))
        now, both = vendor.usage(path), vendor.usage(path, [path])
        expect((vendor.turns(path), vendor.user_turns(path)) == (3, prompts), name + " session: its turns are miscounted",
               vendor.turns(path), vendor.user_turns(path))
        expect((now[0], now[2], both[0], both[2]) == (holds, (3000, 0, 30), holds, (6000, 0, 60)),
               name + " usage: the context, or the totals with an earlier session, are miscounted", now, both)
        expect(vendor.usage(put("none.jsonl", [])) is None, name + " usage: a session without a model call has some")
    # A cache write that lasts an hour costs more than a five-minute one, and all three kinds of input fill the context.
    mixed = {"input_tokens": 1000, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 300,
             "cache_creation": {"ephemeral_1h_input_tokens": 100}, "output_tokens": 10}
    message = {"id": "m1", "model": "claude-opus-5", "usage": mixed}
    got = claude.usage(put("mixed.jsonl", [{"type": "assistant", "message": message}]))
    expect(round(claude.price(message) * 1e6) == 6040 and (got[0], got[2]) == (1510, (1500, 200, 10)),
           "claude usage: cached input is mispriced or left out", claude.price(message), got)
    path = put("agy-cached.jsonl", [{"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 1000,
                                     "cache_read_tokens": 500, "output_tokens": 10}])
    expect(agy.usage(path)[::2] == (1500, (1500, 500, 10)), "agy usage: cached input is left out", agy.usage(path))
    path = put("codex-plan.jsonl", session("codex", STEPS) + [{"type": "event_msg", "payload": {
        "type": "token_count", "rate_limits": {"primary": {"used_percent": 25.0, "window_minutes": 300}}}}])
    expect("plan 5h 25%" in codex.usage(path)[1], "codex usage: the plan's share is not told", codex.usage(path))
    # A message that came while a command ran.
    sent = {"type": "attachment", "uuid": "queued", "parentUuid": "000002-aaaa",
            "attachment": {"type": "queued_command", "prompt": "stop that"}}
    rows = export("claude", os.path.join(tmp, "queued"), STEPS[:3] + [("raw", sent)] + STEPS[3:])
    expect(shape(rows) == ROWS[:3] + [("user", "stop that")] + ROWS[3:],
           "claude rows: a message sent while a command ran is lost", rows)
    home = os.path.join(tmp, "servers-home")
    os.makedirs(home)
    with unittest.mock.patch.dict(os.environ, HOME=home):
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        expect(claude.own_servers() == {}, "claude servers: without Claude Code's file there are some")
        json.dump({"mcpServers": {"everywhere": {"url": "u"}}, "projects": {"/p": {"mcpServers": {"here": {"url": "v"}}}}},
                  open(os.path.join(home, ".claude.json"), "w"))
        got = [list(claude.own_servers(folder)) for folder in (None, "/p", "/other")]
    expect(got == [["everywhere"], ["here"], []], "claude servers: those of everywhere and of one project are mixed", got)


def claude_launch(tmp):
    """The switches Claude Code starts with: none of its own instructions, notes or tools, whatever its caller has set."""
    run = types.SimpleNamespace(run_dir=tmp, model="opus", effort="high", confined=False, server_env={}, prompt="P", fork=None,
                                sid=SID)
    switches = dict({"CLAUDE_CODE_DISABLE_" + name: "1" for name in (
        "CLAUDE_MDS", "AUTO_MEMORY", "FEATURE_FLAGS", "ATTACHMENTS", "GIT_INSTRUCTIONS")}, CLAUDE_CODE_AUTO_COMPACT_WINDOW="1000000")
    outer = dict({name: "0" for name in switches}, DISABLE_AUTO_COMPACT="1", CLAUDE_CODE_OTHER="kept", SECRET="s")
    with unittest.mock.patch.dict(os.environ, outer):
        argv, env = claude.command(run, False)
        run.fork = "other"
        starts = [argv[-2:], claude.command(run, False)[0][-5:], claude.command(run, True)[0][-2:]]
    expect({k: env.get(k) for k in switches} == switches and env["CLAUDE_CODE_OTHER"] == "kept"
           and not {"DISABLE_AUTO_COMPACT", "SECRET"} & set(env), "claude launch: its caller's switches win, or leak", env)
    expect(argv[argv.index("--tools") + 1] == "" and argv[argv.index("--system-prompt") + 1] == "P"
           and {"--strict-mcp-config", "--disable-slash-commands"} <= set(argv), "claude launch: its own prompt or tools", argv)
    expect(starts == [["--session-id", SID], ["--resume", "other", "--fork-session", "--session-id", SID], ["--resume", SID]],
           "claude launch: a new session, a fork or a resume starts as", starts)


def exits(call):
    """What a call that ends the program says."""
    try:
        call()
    except SystemExit as e:
        return e.code


def codex_launch(tmp):
    """What Codex starts with: the run's prompt in place of its own for every model, and none of the person's settings."""
    listed = [{"slug": "b", "display_name": "B", "visibility": "list", "priority": 2, "base_instructions": "own"},
              {"slug": "a", "visibility": "list", "priority": 1, "default_reasoning_level": "low", "base_instructions": "own",
               "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}]},
              {"slug": "hidden", "visibility": "hide", "priority": 0, "tool_mode": "own"}]
    run = types.SimpleNamespace(run_dir=tmp, workdir="/w", sid=None, fork=None, model="hidden", effort=None, prompt="P \u20ac",
                                server_env={"A": "\U0001f600"})
    answer = types.SimpleNamespace(stdout=json.dumps({"models": listed}), stderr="why")
    kept = os.path.join(tmp, "codex-models-9.json")
    with unittest.mock.patch.object(codex, "STATE", tmp), unittest.mock.patch.object(
            codex, "version", lambda: "9"), unittest.mock.patch.object(codex.subprocess, "run", lambda *a, **kw: answer):
        expect(codex.models() == listed, "codex models: Codex's list is read as", codex.models())
        os.utime(kept, (0, 0))
        for answer.stdout in ("no JSON", '{"models": []}', "[]"):
            expect(codex.models() == listed, "codex models: %s in place of a list loses the one kept" % answer.stdout)
        os.remove(kept)
        told = exits(codex.models)
        expect("no model list" in str(told) and "why" in str(told), "codex models: without any list it ends with", told)
    with unittest.mock.patch.object(codex, "models", lambda: listed):
        expect(codex.choices() == {"models": [("a", "a"), ("b", "B")], "model": "a", "efforts": ["low", "high"], "effort": "low"},
               "codex models: a client can pick from", codex.choices())
        codex.setup(run)
        catalog = json.load(open(os.path.join(tmp, "model-catalog.json")))["models"]
        expect(open(os.path.join(tmp, "prompt.md")).read() == run.prompt and [m["slug"] for m in catalog] == ["b", "a", "hidden"]
               and all(m["base_instructions"] == run.prompt and m["tool_mode"] == "direct" for m in catalog),
               "codex launch: the run's prompt does not replace each model's own", catalog)
        with unittest.mock.patch.dict(os.environ, SECRET="s"):
            argv, env = codex.command(run, False)
        for part in ("model_instructions_file=" + json.dumps(tmp + "/prompt.md"),
                     "model_catalog_json=" + json.dumps(tmp + "/model-catalog.json")):
            expect(part in argv, "codex launch: it does not get " + part, argv)
        expect(any(x.startswith("mcp_servers.fh={") and 'env={A="\U0001f600"}' in x for x in argv)
               and "SECRET" not in env, "codex launch: its shell's settings, or its environment", argv, env)
        run.model = "nosuch"
        told = exits(lambda: codex.setup(run))
        expect("nosuch is not in Codex's model list (b, a, hidden)" in str(told), "codex launch: an unknown model gives", told)
        # The thread opens without the person's servers, on the default model and its effort, and then gets the task.
        run.model, sent = None, []
        live = codex.Live(run, sent.append, False)
        live.begin("go", "m1")
        for n, result in ((1, {}), (2, {"config": {"mcp_servers": {"own": {}, "fh": {}}}}), (3, {"thread": {"id": SID}})):
            live.read({"id": n, "result": result})
        opened, turn = sent[3]["params"], sent[4]["params"]
        expect([m["method"] for m in sent] == ["initialize", "initialized", "config/read", "thread/start", "turn/start"]
               and opened["config"] == {"mcp_servers.own.enabled": False, "developer_instructions": "", "notify": []}
               and opened["model"] == "a" and (turn["threadId"], turn["effort"]) == (SID, "low")
               and turn["input"][0]["text"] == "go", "codex launch: its thread and first turn start as", sent)
        said = [{"type": "text", "text": "out"}]
        for e, want in (
                (("item/agentMessage/delta", {"itemId": "i1", "delta": "he"}), [("text", "i1", "he")]),
                (("item/completed", {"item": {"type": "agentMessage", "id": "i1", "text": "hello"}}), []),
                (("item/completed", {"item": {"type": "agentMessage", "id": "i2", "text": "whole"}}), [("text", "i2", "whole")]),
                (("item/reasoning/summaryPartAdded", {"itemId": "i3", "summaryIndex": 0}), []),
                (("item/reasoning/summaryPartAdded", {"itemId": "i3", "summaryIndex": 1}), [("thought", "i3", "\n\n")]),
                (("item/reasoning/summaryTextDelta", {"itemId": "i3", "delta": "hm"}), [("thought", "i3", "hm")]),
                (("item/started", {"item": {"type": "mcpToolCall", "id": "c", "arguments": {"command": "ls"}}}),
                 [("call", "c", {"command": "ls"})]),
                (("item/completed", {"item": {"type": "mcpToolCall", "id": "c", "result": {"content": said}}}),
                 [("result", "c", "out")]),
                (("item/completed", {"item": {"type": "mcpToolCall", "id": "c", "error": {"message": "broke"}}}),
                 [("result", "c", "broke")]),
                (("item/started", {"item": {"type": "userMessage", "clientId": "m1"}}), [("read", "m1")]),
                (("thread/started", {}), []), (("turn/completed", {"turn": {"status": "completed"}}), [("end", False)]),
                (("turn/completed", {"turn": {"status": "interrupted"}}), [("end", True)])):
            got = live.read({"method": e[0], "params": e[1]})
            expect(got == want, "codex stream: %s %s is read as" % e, got)


def agy_launch(tmp):
    """What Antigravity starts with: an agent of its own for each run, and the effort only beside its default model."""
    run = types.SimpleNamespace(run_dir=tmp, model=None, effort="high", prompt="PROMPT", server_env={"A": "b"}, sid=SID, fork=None)
    agy.setup(run)
    name = agy.agent_name(run)
    agent = open(os.path.join(tmp, ".agents", "agents", name + ".md")).read()
    expect(agent.endswith("---\nPROMPT") and "excludeDefaultComponents: true\ninheritCustomizations: false\n" in agent
           and name != agy.agent_name(types.SimpleNamespace(run_dir=tmp + "2")),
           "agy launch: its agent is not the run's prompt and shell alone", name, agent)
    with unittest.mock.patch.dict(os.environ, SECRET="s"):
        argv, env = agy.command(run, False)
    expect(argv[:2] == ["agy", "acp"] and argv[argv.index("--agent") + 1] == name and argv[argv.index("--add-dir") + 1] == tmp
           and "SECRET" not in env, "agy launch: it is started with", argv, env)
    for resume, fork, model, effort, asked in (
            (False, None, None, None, [("session/new", None)]), (True, None, None, None, [("session/resume", SID)]),
            (False, "copy", None, None, [("session/resume", "copy")]),
            (False, None, None, "low", [("session/new", None), ("session/set_model", "gemini-4-neon-low")]),
            (True, None, "m-low", "high", [("session/resume", SID), ("session/set_model", "m-low")])):
        talk = AgyTalk(tmp, resume=resume, fork=fork, model=model, effort=effort, server_env={"A": "b"})
        got = [(m["method"], m["params"].get("modelId", m["params"].get("sessionId"))) for m in talk.sent[1:-1]]
        expect(got == asked and talk.sent[-1]["method"] == "session/prompt", "agy launch: with %s it asks for" % (
            (resume, fork, model, effort),), got, talk.sent[-1])
        server, = talk.sent[1]["params"]["mcpServers"]
        expect(talk.sent[1]["params"]["cwd"] == tmp and {"name": "A", "value": "b"} in server["env"]
               and server["args"][-1].endswith("bash_server.py"), "agy launch: its shell or its folder is not the run's", talk.sent[1])


class AgyTalk:
    """agy.Live and what it sends to a CLI that answers as the check says; the transcript is a list of messages."""

    def __init__(self, tmp, resume=False, fork=None, text="go", **more):
        self.sent, self.saved = [], []
        run = types.SimpleNamespace(**dict(dict(run_dir=tmp, sid=SID if resume else None, fork=fork, model=None, effort=None,
                                                server_env={}), **more))
        self.live = agy.Live(run, self.sent.append, resume)
        self.live.begin(text, "first")
        while self.sent[-1]["method"] != "session/prompt":
            self.answer(sessionId=fork or SID, models={"currentModelId": "gemini-4-neon-high"})

    def hear(self, e):
        steps = [{"content": "a message", "media": [{}] * (x == "pictures")} for x in self.saved]
        with unittest.mock.patch.object(agy, "prompts", return_value=steps):
            return self.live.read(e)

    def answer(self, message=None, **result):
        """The answer to a request that was sent, the last one unless named."""
        return self.hear(dict({"id": (message or self.sent[-1])["id"]}, **{"result": result} if "error" not in result else result))

    def update(self, kind, **more):
        return self.hear({"method": "session/update", "params": {"update": dict(more, sessionUpdate=kind)}})

    def news(self):
        """What was sent since the last look: the method, and a prompt's text or an answer's choice."""
        self.prompts, got = [m for m in self.sent if m.get("method") == "session/prompt"], []
        for m in self.sent:
            prompt = "".join(b.get("text", "[image]") for b in m["params"]["prompt"]) if m in self.prompts else None
            got.append(prompt or m.get("method") or m.get("result") or m.get("error"))
        del self.sent[:]
        return got


def agy_talk(tmp):
    """The driver's side of `agy acp`: what it makes of agy's output, and when a message goes to a working model."""
    call = {"toolCallId": "c", "name": agy.TOOL, "rawInput": {"command": "ls"}}
    talk = AgyTalk(tmp, text="/usage\0")
    expect(talk.news()[-1] == " /usage", "agy talk: a message with a null, or one that agy takes for a command of its own")
    first, = talk.prompts
    expect(talk.hear({}) == [], "agy talk: a message counts as read before agy saved it")
    talk.saved.append(1)
    expect(talk.hear({}) == [("read", "first")] and talk.hear({}) == [], "agy talk: a saved message is not read, once")
    for kind, more, want in (
            ("agent_message_chunk", dict(messageId="step-1", content={"type": "text", "text": "hi"}), [("text", SID + "-step-1", "hi")]),
            ("agent_thought_chunk", dict(messageId="step-2", content={"type": "text", "text": "hm"}), [("thought", SID + "-step-2", "hm")]),
            ("agent_thought_chunk", dict(messageId="step-3", content={"type": "text", "text": "hm"}), [("thought", SID + "-step-3", "hm")]),
            ("agent_message_chunk", dict(messageId="step-3", content={"type": "text", "text": "\n\u26a0 broke\n"}), []),
            ("agent_message_chunk", dict(messageId="step-3", content={"type": "text", "text": "\n\u26a0 x\n"}),
             [("text", SID + "-step-3", "\n\u26a0 x\n")]),
            ("agent_message_chunk", dict(messageId="step-3", content={"type": "image"}), []), ("plan", {}, []),
            ("tool_call", dict(call, name="other"), []), ("tool_call_update", dict(call, status="completed"), []),
            ("tool_call", call, [("call", "c", {"command": "ls"})]), ("tool_call_update", dict(call, status="pending"), []),
            ("tool_call_update", dict(call, status="completed", rawOutput="out"), [("result", "c", "out")]),
            ("tool_call", call, [("call", "c", {"command": "ls"})]), ("tool_call_update", dict(call, status="failed"), [("result", "c", "")]),
            ("usage_update", dict(used=1, size=7), [])):
        got = talk.update(kind, **more)
        expect(got == want, "agy talk: %s %s is read as" % (kind, more), got)
    expect(talk.live.window == 7 and not talk.news(), "agy talk: the model's window is unknown, or something was sent", talk.live.window)
    kinds = [{"optionId": "y", "kind": "allow_once"}, {"optionId": "n", "kind": "reject_once"}]
    for tool, options, want in ((agy.TOOL, kinds, {"outcome": "selected", "optionId": "y"}), ("other", kinds, {"outcome": "selected", "optionId": "n"}),
                                ("other", kinds[:1], {"outcome": "cancelled"})):
        talk.hear({"id": "p", "method": "session/request_permission", "params": {"toolCall": {"name": tool}, "options": options}})
        expect(talk.news() == [{"outcome": want}], "agy talk: permission for %s" % tool)
    talk.hear({"id": "p", "method": "fs/read_text_file"})
    expect(talk.news()[0]["code"] == -32601, "agy talk: a request it does not know gets no refusal")

    # While a command runs agy takes one message at a time, and answers the prompt before it.
    talk.update("tool_call", **call)
    talk.live.say("one", "m1")
    talk.live.say("two", "m2")
    expect(talk.news() == ["one"], "agy talk: a message during a command is not sent, or two at once")
    one, = talk.prompts
    expect(talk.answer(first, stopReason="end_turn") == [] and talk.live.partial({"id": first["id"], "result": {}}) and talk.news() == ["two"], "agy talk: the second message is not sent "
           "once agy has the first, or the turn ends there")
    two, = talk.prompts
    talk.live.say("three", "m3")
    expect(talk.answer(two, error={"message": "no"}) == [] and not talk.news(), "agy talk: after a refused message, it or a later one "
           "is sent before the prompt in progress has ended")
    talk.saved.append(1)
    expect(talk.update("tool_call_update", status="completed", rawOutput="out", toolCallId="c") == [("read", "m1"), ("result", "c", "out")],
           "agy talk: a message is not read with the command's result")
    # While the model thinks, the step is dropped for one.
    expect(talk.news() == ["session/cancel"], "agy talk: a message to a thinking model does not drop the step")
    talk.live.say("four", "m4")
    expect(talk.answer(one, stopReason="cancelled") == [("cut",)] and talk.news() == ["two"], "agy talk: the refused message does not "
           "come first after the dropped step")
    two, = talk.prompts
    # Refused with nothing in progress: the wrapper gives both again, in their order.
    refused = talk.answer(two, error={"message": "no"})
    expect(refused == [("end", False)] and not talk.news() and not talk.live.unsaved, "agy talk: a message that is refused at the "
           "start of a turn counts as given, or a later one goes ahead of it", refused, talk.live.unsaved)
    talk.live.begin("three", "m3")
    talk.live.say("four", "m4")
    expect(talk.news() == ["three"], "agy talk: a step is dropped before agy saved its message, which agy ignores")
    three, = talk.prompts
    talk.saved.append(1)
    expect(talk.hear({}) == [("read", "m3")] and talk.news() == ["session/cancel"], "agy talk: a message waits for the reply")
    talk.hear({})
    late = [talk.news()]
    with unittest.mock.patch.object(agy, "CANCEL_S", 0):
        talk.hear({})
    expect(late + [talk.news()] == [[], ["session/cancel"]], "agy talk: a cancel that agy overlooked is not sent again, or at once")
    # A call that came as the step was dropped has no other end.
    talk.update("tool_call", **dict(call, toolCallId="late"))
    expect(talk.answer(three, stopReason="end_turn") == [("result", "late", ""), ("cut",)] and talk.news() == ["four"], "agy talk: a message that met the "
           "turn's end is lost")
    four, = talk.prompts
    talk.saved.append(1)
    expect(talk.answer(four, stopReason="end_turn") == [("read", "m4"), ("end", False)]
           and not talk.live.partial({"id": four["id"], "result": {}}), "agy talk: the end")
    # One that fails after its message was saved ends the turn; the wrapper has the one that waits.
    talk.live.begin("five", "m5")
    talk.saved.append(1)
    talk.hear({})
    talk.live.say("six", "m6")
    expect(talk.answer(talk.sent[0], error={"message": "quota"}) == [("end", False)] and talk.news() == ["five", "session/cancel"],
           "agy talk: a failure is lost for the message that waits")
    talk.live.begin("seven", "m7")
    talk.saved.append(1)
    talk.hear({})
    talk.live.say("eight", "m8")
    talk.update("agent_message_chunk", messageId="step-9", content={"type": "text", "text": "\n\u26a0 quota\n"})
    expect(talk.answer(talk.sent[0], stopReason="end_turn") == [("end", False)] and talk.news() == ["seven", "session/cancel"],
           "agy talk: a failed model call is lost for the message that waits")
    # A stop, and a failure.
    talk.live.begin("again", "m5")
    talk.live.interrupt()
    expect(talk.news() == ["again", "session/cancel"] and talk.answer(talk.prompts[0], stopReason="cancelled") == [("end", True)],
           "agy talk: a stop")
    talk.live.begin("again", "m5b")
    talk.update("tool_call", **call)
    talk.live.interrupt()
    open(os.path.join(tmp, "pictures.json"), "w").write("[]")
    talk.hear({})
    again = [m for m in talk.sent if m.get("method") == "session/prompt"][0]
    talk.live.say("late", "m5c")
    expect(talk.answer(again, stopReason="cancelled") == [("end", True)] and talk.news() == ["again", "session/cancel"]
           and not os.path.exists(os.path.join(tmp, "pictures.json")), "agy talk: a stop starts another prompt, for pictures or a message")
    talk.live.begin("again", "m6")
    talk.news()
    expect(talk.answer(talk.prompts[0], error={"message": "no"}) == [("end", False)], "agy talk: a refused prompt does not end the turn")
    early = AgyTalk.__new__(AgyTalk)
    early.sent, early.saved = [], []
    early.live = agy.Live(types.SimpleNamespace(run_dir=tmp, sid=None, fork=None, model=None, effort=None, server_env={}), early.sent.append, False)
    early.live.begin("x", "m")
    early.live.interrupt()
    early.answer()
    early.answer(sessionId=SID)
    expect([m["method"] for m in early.sent] == ["initialize", "session/new"], "agy talk: a task stopped before its conversation "
           "was open is started", early.sent)
    early.live = agy.Live(early.live.run, early.sent.append, False)
    expect(early.answer(error={"message": "signed out"}) == [("end", False)], "agy talk: a failed start does not end the turn")

    # A result's pictures go ahead of it, and it waits until agy has them.
    talk = AgyTalk(tmp)
    talk.news()
    first, = talk.prompts
    talk.update("tool_call", **call)
    path, told = os.path.join(tmp, "pictures.json"), []
    no = lambda: False
    with unittest.mock.patch.dict(os.environ, FH_PICTURES=path):
        waits = threading.Thread(target=lambda: told.append(agy.hand_over([{"type": "image", "data": "x"}], time.time(), no)))
        waits.start()
        until = time.time() + 5
        while not os.path.exists(path) and time.time() < until:
            time.sleep(0.01)
        talk.hear({})
        talk.hear({})
        expect(talk.news() == [agy.PICTURES + "[image]"] and waits.is_alive(), "agy pictures: they are not sent, once, or the result "
               "does not wait for them", told)
        one, = talk.prompts
        talk.saved.append(1)
        talk.answer(first, stopReason="end_turn")
        waits.join(5)
        expect(told == [""] and not os.path.exists(path), "agy pictures: the result waits on, or says", told)
        # Those of a call made beside it, which agy waits for before it saves any.
        open(path, "w").write("[]")
        talk.hear({})
        expect(talk.news() == [agy.PICTURES], "agy pictures: a second call's wait for the first's to be saved")
        talk.answer(one, stopReason="end_turn")
        expect(not os.path.exists(path + agy.TAKEN), "agy pictures: a second call's hold its result")
        talk.saved.append("pictures")
        expect(talk.hear({}) == [], "agy pictures: they count as a message")
        # The others are never saved: a message after them is not taken for them, and still drops a step.
        talk.live.say(agy.PICTURES, "m9")
        talk.answer(talk.prompts[0], stopReason="end_turn")
        talk.saved.append(1)
        got = talk.hear({})
        talk.update("tool_call_update", status="completed", rawOutput="out", toolCallId="c")
        talk.live.say("next", "m10")
        expect(talk.news() == [agy.PICTURES, "session/cancel"] and got == [("read", "m9")], "agy pictures: a message after lost ones is "
               "not told as read, or waits for the reply", got)

        # Given up on by the bash server: in time, before and after the wrapper took them, and for a dropped call.
        for taken, called, wait, dropped in ((False, 0, 0.2, no), (True, 0, 0.2, no), (False, 0, 20, lambda: True),
                                             (False, agy.CALL_S + agy.PICTURES_S + 5, 20, no)):
            t0 = time.time()
            with unittest.mock.patch.object(agy, "PICTURES_S", wait):
                threading.Timer(0.1, talk.live.take_pictures).start() if taken else None
                told = agy.hand_over([], t0 - called, dropped)
            expect("run view again" in told and time.time() - t0 < 1 and not talk.live.take_pictures()
                   and not os.path.exists(path + agy.TAKEN), "agy pictures: those that agy does not take hold the result, or are sent "
                   "after it", taken, called, told)
        # Refused ones are told so, and the next ones are sent.
        talk = AgyTalk(tmp)
        talk.news()
        talk.update("tool_call", **call)
        open(path, "w").write("[]")
        talk.hear({})
        talk.news()
        talk.answer(talk.prompts[0], error={"message": "no"})
        expect(os.path.exists(path + agy.REFUSED) and not talk.news(), "agy pictures: refused ones are not told, or sent again")
        with unittest.mock.patch.object(agy, "PICTURES_S", 0.1):
            agy.hand_over([], time.time(), no)
        open(path, "w").write("[]")
        talk.hear({})
        expect(talk.news() == [agy.PICTURES] and not os.path.exists(path + agy.REFUSED), "agy pictures: after refused ones none are sent")
    open(path, "w").close()
    AgyTalk(tmp)
    expect(not os.path.exists(path), "agy pictures: a turn finds those of the one before")
    steps = session("agy", [("user", "look"), ("call", "view a.png b.png", "c1"), ("result", "attached /a.png (5x3)\nattached /b.png (5x3)", "c1"),
                            ("raw", {"type": "USER_INPUT", "step_index": 3, "media": [{}, {}],
                                     "content": "<USER_REQUEST>\n%s\n</USER_REQUEST>" % agy.PICTURES}), ("say", "seen")])
    path = os.path.join(tmp, "pictures.jsonl")
    open(path, "w").write(jsonl(steps))
    rows = agy.rows(path)
    expect([r["role"] for r in rows] == ["user", "assistant", "tool_result", "assistant"]
           and rows[2]["content"].endswith("(5x3)\n[image: /a.png]\n[image: /b.png]") and agy.user_turns(path) == 1,
           "agy pictures: `ctx` does not show them with their command's result", rows)
    open(path, "w").write(jsonl(steps[3:]))
    expect([r["role"] for r in agy.rows(path)] == ["user", "assistant"], "agy pictures: those whose result was summed up", agy.rows(path))


# What each vendor's CLI answers without a run; its arguments, folder and input go to a file.
ANSWERER = "#!" + state.PYTHON + """ -I
import json, os, sys
name, a, home = os.path.basename(sys.argv[0]), sys.argv[1:], os.environ["HOME"]
if "initialize" in ("" if sys.stdin.isatty() else sys.stdin.read()):
    print(json.dumps({"type": "control_response", "response": {"response": {"models": [
        {"value": "default", "displayName": "D"}, {"value": "opus", "displayName": "Opus 9"}]}}}))
elif a == ["--version"]:
    print({"claude": "2.1.9 (Claude Code)", "codex": "codex-cli 0.9.1", "agy": "agy 1.5.2"}[name])
elif a in (["login", "status"], ["models"]):
    out = os.path.exists(os.path.join(home, "out"))
    print({"codex": "Not logged in", "agy": "Please sign in"}[name] if out else "Logged in" if name == "codex" else "g-3\\tG 3")
elif a == ["debug", "models"]:
    print(json.dumps({"models": [{"slug": "m-2", "visibility": "list", "display_name": "M 2", "default_reasoning_level": "low",
                                  "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}]},
                                 {"slug": "own", "visibility": "hide"}]}))
else:
    json.dump({"argv": a, "cwd": os.getcwd(), "env": sorted(os.environ)}, open(os.path.join(home, "asked"), "w"))
    print("ANSWER")
"""


def commands(tmp):
    """`bitless models` and `bitless ask` on each vendor, its version, and whether somebody is signed in."""
    env = dict(os.environ, HOME=tmp, FH_STATE=tmp + "/state", PATH=tmp + ":/usr/bin:/bin", STRAY="1")
    env.pop("FH_VENDOR", None)
    bitless = os.path.join(SRC, "bin", "bitless")

    def told(*args, said=""):
        p = subprocess.run([bitless] + list(args), env=env, input=said, capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr[-600:]

    for vendor, module, number, listed in (("claude", claude, "2.1.9", "opus\tOpus 9 (default)"), ("codex", codex, "0.9.1", "m-2\tM 2 (default)"),
                                           ("agy", agy, "1.5.2", "g-3\tG 3")):
        cli, asked = os.path.join(tmp, vendor), os.path.join(tmp, "asked")
        open(cli, "w").write(ANSWERER)
        os.chmod(cli, 0o755)
        code, said, err = told("models", "--vendor", vendor)
        expect(code == 0 and said.splitlines()[0] == listed and "own" not in said and "D" not in said.split()
               and ("--effort: low, high\n" in said) == (vendor == "codex"), "models: %s's are listed as" % vendor, code, said, err)
        code, said, err = told("ask", "--vendor", vendor, "--model", "m-2", said="- what\0 is it?")
        got = json.load(open(asked)) if os.path.exists(asked) else {"argv": [""], "cwd": "", "env": []}
        expect((code, said) == (0, "ANSWER\n") and got["argv"][-1] in ("- what is it?", "--print=- what is it?")
               and got["cwd"] == os.path.realpath(tempfile.gettempdir()) and "STRAY" not in got["env"],
               "ask: %s gets the prompt, folder or environment" % vendor, code, said, err, got)
        # Tools and the person's settings stay out of it.
        for flag in {"claude": ("--tools", "--no-session-persistence"), "codex": ("--ephemeral", "read-only"), "agy": ("fh-ask",)}[vendor]:
            expect(flag in got["argv"], "ask: %s runs without %s" % (vendor, flag), got["argv"])
        with unittest.mock.patch.dict(os.environ, HOME=tmp, PATH=env["PATH"]):
            found = [module.version()]
            if vendor != "claude":
                for left_out in (False, True):
                    if left_out:
                        open(os.path.join(tmp, "out"), "w").close()
                    found.append(module.signed_out())
                os.remove(os.path.join(tmp, "out"))
        expect(found == [number] + [None, vendor + " login"] * (vendor != "claude"), "%s: its version, and signed in or out, are read as"
               % vendor, found)
    code, said, err = told("ask", said="x")
    expect(code == 2 and "--vendor" in err, "ask: without a vendor outside a run it is not refused", code, said, err)


def keychain(tmp):
    """The sign-in in the macOS keychain: added, changed, read back and removed; a refusal is told."""
    held, status, freed = {}, [0], []

    class Security:
        def SecKeychainFindGenericPassword(self, _, n, service, m, name, size, data, item):
            if status[0] or name not in held:
                return status[0] or mcp_signin.NOT_FOUND
            self.found = ctypes.create_string_buffer(held[name], len(held[name]))
            size._obj.value, data._obj.value, item._obj.value = len(held[name]), ctypes.addressof(self.found), list(held).index(name) + 1
            return 0

        def SecKeychainItemFreeContent(self, _, data):
            freed.append(data)

        def SecKeychainAddGenericPassword(self, _, n, service, m, name, size, value, item):
            held[name] = value[:size]
            return 0

        def SecKeychainItemModifyAttributesAndData(self, item, _, size, value):
            held[list(held)[item.value - 1]] = value[:size]
            return 0

        def SecKeychainItemDelete(self, item):
            del held[list(held)[item.value - 1]]
            return 0

    with unittest.mock.patch.object(mcp_signin, "KEYCHAIN", True), unittest.mock.patch.object(mcp_signin, "_keychain", Security):
        got = [mcp_signin.load("a")]
        for name, saved in (("a", {"n": 1}), ("b", {"n": 2}), ("a", {"n": "\u00e9"}), ("b", None), ("c", None)):
            mcp_signin.save(name, saved)
            got.append([mcp_signin.load(x) for x in "ab"])
        held[b"a"] = b"not json"
        got.append(mcp_signin.load("a"))
        held.pop(b"b", None)
        Security.SecKeychainAddGenericPassword, add = lambda self, *a: -25308, Security.SecKeychainAddGenericPassword
        try:
            mcp_signin.save("b", {})
        except mcp_signin.SigninError as e:
            got.append(str(e))
        Security.SecKeychainAddGenericPassword = add
        status[0], told = -128, []
        for call in (lambda: mcp_signin.load("a"), lambda: mcp_signin.save("a", {})):
            try:
                call()
            except mcp_signin.SigninError as e:
                told.append(str(e))
    one, two, new = {"n": 1}, {"n": 2}, {"n": "\u00e9"}
    expect(got == [None, [one, None], [one, two], [new, two], [new, None], [new, None], None,
                   "the keychain refused to keep the sign-in (-25308)"] and freed,
           "keychain: what is saved is not what is read back", got)
    expect(told == ["the keychain refused to give the sign-in (-128)"] * 2, "keychain: a refusal gives", told)


def linux_machine(tmp):
    """The processes and the memory of a Linux machine, as /proc shows them."""
    def put(path, text):
        os.makedirs(os.path.dirname(tmp + path), exist_ok=True)
        open(tmp + path, "w").write(text)

    def stat(pid, name, state, parent):
        # The fields after the name: 0 the state, 1 the parent, 11 to 14 the times, 19 the start.
        put("/proc/%d/stat" % pid, "%d (%s) " % (pid, name) + " ".join(
            [state, str(parent)] + ["0"] * 9 + ["100", "50", "30", "20"] + ["0"] * 4 + ["77"]))
        put("/proc/%d/status" % pid, "Name:\tx\nRssAnon:\t  100 kB\nVmSwap:\t 28 kB\n")

    stat(5, "a (b) c", "S", 1), stat(6, "dead", "Z", 5), stat(7, "x", "R", 5)
    put("/proc/uptime", "1")
    os.makedirs(tmp + "/proc/9")
    meminfo = "MemTotal: 1000 kB\nMemAvailable: %d kB\nSwapTotal: 50 kB\nSwapFree: 20 kB\nHugePages_Total: 0\n"
    listdir, real = os.listdir, open
    with unittest.mock.patch.object(machine, "LINUX", True), \
            unittest.mock.patch.object(machine, "open", lambda p, *a, **k: real(tmp + p, *a, **k), create=True), \
            unittest.mock.patch.object(machine.os, "listdir", lambda p: listdir(tmp + p)):
        expect(machine.table() == {5: (1, "77", "a (b) c"), 7: (5, "77", "x")}, "linux: the processes are read as", machine.table())
        expect(machine.spent(5) == (200 / os.sysconf("SC_CLK_TCK"), 128 * 1024) and machine.spent(9) is None,
               "linux: a process's time and memory, or one that is gone, are read as", machine.spent(5), machine.spent(9))
        got = []
        for left, waited in ((500, None), (90, None), (40, None), (500, (12, 3)), (500, (12, 11))):
            put("/proc/meminfo", meminfo % left)
            if waited:
                put("/proc/pressure/memory", "some avg10=%.2f avg60=0\nfull avg10=%.2f avg60=0\n" % waited)
            got.append(machine.memory())
        expect(got == [(n, 1024000, 30720) for n in (1, 2, 4, 2, 4)], "linux: how short the memory is", got)
        watch = machine.Watch()
        watch.others = (5,)
        own = [p["pid"] for p in (watch.look() or {"own": []})["own"]]
        expect(own == [5, 7], "linux: the run's processes are", own)
        os.remove(tmp + "/proc/meminfo")
        expect(watch.look() is None, "machine: a state that cannot be read is told as one")
    with unittest.mock.patch.object(machine, "LINUX", False), unittest.mock.patch.object(machine, "LIB", None):
        expect(machine.Watch().look() is None and machine.line(None) is None and machine.causes(None) == set(),
               "machine: one whose state cannot be told has one")


def overloaded(tmp):
    """What the model is told of its processes: the three kinds that take the most, and no more than eight pids of each."""
    def many(name, n, memory, cpu):
        return [{"pid": len(name) * 100 + i, "name": name, "memory": memory * machine.GB, "cpu": cpu} for i in range(n)]
    state = {"load": 40, "cores": 8, "pressure": 2, "memory": 16 * machine.GB, "swap": 3 * machine.GB,
             "own": many("a", 1, 0.1, 0) + many("bb", 10, 1, 0.1) + many("ccc", 2, 0.1, 4) + many("dddd", 1, 0.5, 0)}
    told = machine.alert(state).splitlines()
    expect([x.split(" (pid")[0] for x in told[1:4]] == ["- 2 x ccc: 0.2 GB, 8.0 cores", "- 10 x bb: 10 GB, 1.0 cores", "- 1 x dddd: 0.5 GB, 0.0 cores"]
           and told[2].endswith("207, …)") and len(told) == 5 and "memory low" in told[0] and "14 processes" in told[0],
           "overload: the model is told", told)
    for change, want, over in (({}, {"load", "memory"}, set()), ({"load": 17, "own": many("a", 1, 2.5, 2)}, {"load"}, set()),
                               ({"load": 13, "pressure": 4, "own": many("a", 1, 2.5, 8)}, {"memory"}, set()),
                               ({"own": many("a", 1, 1, 1)}, set(), set()), ({"load": 12, "pressure": 1}, set(), {"load", "memory"})):
        got = machine.causes(dict(state, **change)), machine.eased(dict(state, **change))
        expect(got == (want, over), "overload: %s counts as" % change, got)


def linux_pictures(tmp):
    """On Linux the first program that can change the picture does; one that fails leaves nothing and the next is asked."""
    given, made = os.path.join(tmp, "in.png"), os.path.join(tmp, "out.jpeg")
    open(given, "wb").write(png(5, 3, b"\0" * 45))

    def tools(**does):
        for name in ("magick", "convert", "vips", "vipsthumbnail", "ffmpeg"):
            path = os.path.join(tmp, name)
            with contextlib.suppress(OSError):
                os.remove(path)
            if name in does:
                open(path, "w").write("#!/bin/sh\necho \"%s $*\" >> %s/ran\n%s\n" % (name, tmp, does[name]))
                os.chmod(path, 0o755)
        open(os.path.join(tmp, "ran"), "w").close()

    with unittest.mock.patch.object(view, "SIPS", False), unittest.mock.patch.dict(os.environ, PATH=tmp + ":/bin:/usr/bin"):
        for does, ran in (({"magick": "cat", "ffmpeg": "cat"}, ["magick"]), ({"magick": "echo no >&2; exit 1", "ffmpeg": "cat"}, ["magick", "ffmpeg"]),
                          ({"convert": "exit 0", "vips": "cat"}, ["convert", "vips"])):
            tools(**does)
            view.change(given, made, "jpeg")
            got = [x.split()[0] for x in open(os.path.join(tmp, "ran"))]
            expect(got == ran and open(made, "rb").read() == open(given, "rb").read(), "linux pictures: with %s, these ran" % does, got)
            os.remove(made)
        tools(ffmpeg="echo cannot >&2; exit 1")
        try:
            view.change(given, made, "jpeg")
            told = None
        except view.NoTool as e:
            told = str(e)
        expect("(ffmpeg: cannot)" in str(told) and not os.path.exists(made), "linux pictures: when all fail, the model is told", told)
        tools(vipsthumbnail="cat", vips="cat", ffmpeg="cat")
        open(os.path.join(tmp, "ran"), "w").close()
        view.change(given, made, edge=100)
        got = open(os.path.join(tmp, "ran")).read()
        expect(got.startswith("vipsthumbnail stdin -s 100x100> -o .png[strip]"), "linux pictures: vips is run with", got)
    small = " ".join(view.command("ffmpeg", "png", "jpeg", 100))
    expect("scale='min(100,iw)'" in small and "-q:v 5 " in small, "linux pictures: ffmpeg is run with", small)
    expect(view.command("ffmpeg", "png", "gif", None)[-3:] == ["-f", "gif", "pipe:1"], "linux pictures: a gif is written as")
    expect(view.size_in(b"\xff\xd8x") is None and view.size_in(b"\xff\xd8\xff\xff\xc0\0\x0b\x08\0\3\0\5") == (5, 3),
           "view: a jpeg without a size, or with filling before it, is misread")


def picture_refusals(tmp):
    """`image` refuses what cannot work before it asks for a picture."""
    text = os.path.join(tmp, "text.png")
    open(text, "w").write("x")
    open(os.path.join(tmp, "codex"), "w").write("#!/bin/sh\ntouch %s/asked\n" % tmp)
    os.chmod(os.path.join(tmp, "codex"), 0o755)
    out = os.path.join(tmp, "o.png")
    env = {k: v for k, v in os.environ.items() if k not in ("FH_VENDOR", "FH_SHELL_CLEAN")}
    for args, told in ((("--out", tmp + "/o.gif"), "must end in .png"), (("--out", tmp + "/none/o.png"), "no folder %s/none" % tmp),
                       (("--out", out, "--ref", text), "text.png is not a png"), (("--out", out, "--ref", tmp + "/gone.png"), "No such file"),
                       (("--out", out, "--ref", tmp), "Is a directory")):
        p = subprocess.run([state.PYTHON, os.path.join(SRC, "image.py"), "a cat"] + list(args), capture_output=True, text=True,
                           env=dict(env, PATH=tmp + ":/usr/bin:/bin", HOME=tmp))
        expect(p.returncode and told in p.stderr and "Traceback" not in p.stderr and not os.path.exists(tmp + "/asked"),
               "image: %s gives" % (args,), p.returncode, p.stderr[-500:])


def context_command(tmp):
    """`context.py`, which a sandboxed run's shell runs: the block itself, and what the folder adds to it as JSON."""
    work = os.path.join(tmp, "work")
    os.makedirs(work)
    open(os.path.join(work, "AGENTS.md"), "w").write("FOLDER RULE")
    env = dict(os.environ, HOME=tmp)
    env.pop("CLAUDE_CONFIG_DIR", None)
    said = [subprocess.run([state.PYTHON, "-I", os.path.join(SRC, "context.py")] + list(a), env=env, cwd=work, capture_output=True, text=True).stdout
            for a in ((), (work,), ("--folder", work))]
    expect(said[0] == said[1] and "FOLDER RULE" in said[0] and said[0].startswith("<context>") and "FOLDER RULE" in str(json.loads(said[2])),
           "context.py prints", said)


def usage_limits(tmp):
    """A usage limit and its reset time as each vendor reports them; a failure that is no limit is not taken for one."""
    at = int(time.time()) + 3600
    events = [{"type": "rate_limit_event", "rate_limit_info": {"status": s, "resetsAt": at}}
              for s in ("rejected", "allowed_warning", "allowed")]
    got = claude.event_reset(events)
    expect(got and int(got.timestamp()) == at and not claude.event_reset(events[1:]),
           "claude limit: the reset is not the rejected rate_limit_event's, or a warning/allowed counts as a limit", got)
    multi = [{"type": "rate_limit_event", "rate_limit_info": {
        "status": "rejected", "resetsAt": at,
        "unifiedWindows": {
            "five_hour": {"status": "rejected", "resetsAt": at + 100},
            "seven_day": {"status": "rejected", "resetsAt": at + 9000},
            "other": {"status": "allowed_warning", "resetsAt": at + 99999},
        }}}]
    got_multi = claude.event_reset(multi)
    expect(got_multi and int(got_multi.timestamp()) == at + 9000,
           "claude limit: multiple rejected windows did not pick the latest rejected reset", got_multi)
    # Synthetic API error entries (0 tokens) must not zero out context usage.
    synth = os.path.join(tmp, "claude-synth.jsonl")
    open(synth, "w").write(jsonl([
        {"type": "user", "message": {"role": "user", "content": "hi"}},
        {"type": "assistant", "message": {"id": "m1", "model": "claude-opus", "usage": {"input_tokens": 5000, "output_tokens": 100}}},
        {"type": "assistant", "isApiErrorMessage": True, "message": {"id": "m2", "model": "<synthetic>", "usage": {"input_tokens": 0, "output_tokens": 0}}},
        {"type": "attachment", "attachment": {"type": "queued_command", "source_uuid": "u2"}},
    ]))
    u = claude.usage(synth)
    expect(u and u[0] == 5100 and claude.user_turns(synth) == 2,
           "claude usage/user_turns: synthetic error zeroed context or queued_command not counted", u, claude.user_turns(synth))
    now = datetime(2026, 12, 10, 22, 0).astimezone()
    for said, reset in (("resets 4:30am", now.replace(day=11, hour=4, minute=30)), ("resets 11pm", now.replace(hour=23)),
                        ("resets Dec 12 at 3pm", now.replace(day=12, hour=15)),
                        ("resets Jan 2 at 3pm", now.replace(year=2027, month=1, day=2, hour=15)),
                        ("resets 9:30pm", now + limits.STALE_RETRY), ("resets soon", None), (None, None)):
        got = limits.named_reset(claude.RESET, said and "You've hit your limit · " + said, now)
        expect(got == reset, "claude limit: the reset time of `%s`" % said, got)
    text = "You’ve hit your usage limit. Visit the settings page or try again at %s."
    out = os.path.join(tmp, "out-9.jsonl")
    def ended(**turn):
        return {"method": "turn/completed", "params": {"turn": turn}}
    open(out, "w").write(jsonl([{"id": 3, "result": {"thread": {"id": SID}}},
                                ended(status="failed", error={"message": text % "4:30 AM"})]))
    got, resets = codex.result(out), [limits.named_reset(codex.RESET, text % when, now)
                                      for when in ("4:30 AM", "Dec 11th, 2026 3:40 PM", "Dec 2nd, 2026 3:40 PM")]
    expect(got["limit"] and got["error"] and got["session"] == SID and resets == [
        now.replace(day=11, hour=4, minute=30), now.replace(day=11, hour=15, minute=40), now.replace(day=2, hour=15, minute=40)],
        "codex limit: a usage-limit failure in Codex's output, or the reset time it names, is misread", got, resets)
    for lines, limit in (([{"method": "error", "params": {"error": {"message": text % "4:30 AM"}}}], True),
                         ([ended(status="completed")], False),
                         ([{"method": "error", "params": {"error": {"message": "retrying"}}},
                           {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "done"}}},
                           ended(status="completed")], None)):
        open(out, "w").write(jsonl(lines))
        got = codex.result(out)
        expect(got["ended"] and got["error"] == (limit is not None) and got["limit"] == bool(limit)
               and got["reply"], "codex result: an error without a failed turn, a turn without a reply, or an error "
               "Codex got over", lines, got)
    full = [{"type": "event_msg", "payload": p} for p in (
        {"type": "token_count", "rate_limits": {"primary": {"used_percent": 100.0, "resets_at": 1797000000}}},
        {"type": "task_complete", "turn_id": "t1", "error": {"codex_error_info": "usage_limit_exceeded"}})]
    reset = codex.limit_reset(full)
    expect(codex.limited(full) and codex.limited(full, "t1") and not codex.limited(full, "t2")
           and not codex.limited(full[:1]) and reset and int(reset.timestamp()) == 1797000000,
           "codex limit: the session file's limit or its reset is misread", reset)
    # An older session task_complete limit must not taint a later turn that crashed before completing.
    old_sess = os.path.join(tmp, "codex-old-limit.jsonl")
    open(old_sess, "w").write(jsonl(full))
    open(out, "w").write(jsonl([{"method": "error", "params": {"error": {"message": "connection dropped"}}}]))
    crashed = codex.result(out, old_sess)
    expect(crashed["error"] and not crashed["limit"],
           "codex limit: an older task_complete tainted a later non-limit crash", crashed)
    # Structured codexErrorInfo on turn/completed marks a limit even if the prose omits "usage limit".
    open(out, "w").write(jsonl([ended(id="t2", status="failed", error={"message": "quota hit", "codexErrorInfo": "usageLimitExceeded"})]))
    structured = codex.result(out, old_sess)
    expect(structured["error"] and structured["limit"],
           "codex limit: structured codexErrorInfo did not classify as usage limit", structured)
    def result(n, *lines):
        path = os.path.join(tmp, "out-%d.jsonl" % n)
        open(path, "w").write(jsonl([dict({"method": "session/update", "params": {"sessionId": SID, "update": x}}) if "sessionUpdate" in x
                                     else x for x in lines]))
        return agy.result(path, session)

    session = None

    def chunk(text, step="s1"):
        return {"sessionUpdate": "agent_message_chunk", "messageId": step, "content": {"type": "text", "text": text}}
    quota, ended = "You have exhausted your quota on this model.", {"id": 4, "result": {"stopReason": "end_turn"}}
    stopped, called = {"id": 5, "result": {"stopReason": "cancelled"}}, {"sessionUpdate": "tool_call"}
    real, agy.subprocess.run = agy.subprocess.run, lambda *a, **kw: types.SimpleNamespace(
        stdout="Gemini Models\tWeekly\t0%\t2030-01-02T03:04:05Z\nClaude and GPT models\tWeekly\t0%\t2031-05-06T00:00:00Z\n")
    try:
        limit = result(0, chunk("I will."), called, chunk("\n\u26a0 %s\n" % quota, "s3"), ended)
        refused = result(1, {"id": 4, "error": {"code": -32603, "message": quota}})
        gem_reset = agy.plan_reset("gemini-4-neon-xhigh")
        claude_reset = agy.plan_reset("claude-opus")
    finally:
        agy.subprocess.run = real
    for got in (limit, refused):
        expect(got["ended"] and got["error"] and got["limit"] and got["reply"] == quota and got["reset_at"] and got["reset_at"].year == 2031,
               "agy limit: a quota failure is misread", got)
    expect(gem_reset and gem_reset.year == 2030 and claude_reset and claude_reset.year == 2031,
           "agy limit: model-scoped reset from the plan's table is misread", gem_reset, claude_reset)
    for n, (lines, reply, error, stop) in enumerate((
            ([chunk("Hal"), chunk("lo"), ended], "Hallo", False, "end_turn"), ([chunk("a"), called, chunk("b", "s2"), ended], "b", False, "end_turn"),
            ([chunk("\n\u26a0 INVALID (code 400): Bad thing.\n"), ended], "INVALID (code 400): Bad thing.", True, "failed"),
            ([chunk("Take care:\n\u26a0 hot\n"), ended], "Take care:\n\u26a0 hot\n", False, "end_turn"),
            ([chunk("a"), called, ended], "agy ended without a reply (end_turn)", True, "failed"),
            ([chunk("half"), stopped], None, False, "cancelled"), ([chunk("half"), stopped, {"cut": True}, chunk("new", "s2"), ended], "new", False, "end_turn"),
            ([chunk("old"), ended, {"cut": True}, ended], "agy ended without a reply (end_turn)", True, "failed"),
            ([{"id": 1, "error": {}}], "agy failed", True, "failed"))):
        got = result(n + 2, *lines)
        expect((got["reply"], got["error"], got["stop"], got["limit"], got["ended"]) == (reply, error, stop, False, True),
               "agy result: %s is told as" % lines, got)
    # A reply that looks like a failure, which the transcript has.
    session = os.path.join(tmp, "wrote.jsonl")
    open(session, "w").write(jsonl([{"type": "PLANNER_RESPONSE", "step_index": 3}]))
    for step, limit in (("step-3", False), ("step-4", True)):
        got = result(19, chunk("\n\u26a0 usage limit reached\n", step), ended)
        expect(got["limit"] == got["error"] == limit, "agy result: a reply in the form of a failure, or the reverse", step, got)
    got = result(18, chunk("old"), ended, {"cut": True}, chunk("half", "s2"))
    expect(not got["ended"], "agy result: a turn that broke off after a dropped step is told as its end", got)
    got = result(20, {"id": 2, "result": {"sessionId": SID}}, called)
    expect(not got["ended"] and not got["error"] and got["session"] == SID and got["turns"] == 1,
           "agy result: a run stopped before its result is not told as one", got)
    # limits.parse_wait, can_wait (raw reset vs cap before slack, > MAX_PAUSE, unknown reset), describe.
    expect(limits.parse_wait("0") == timedelta(0) and limits.parse_wait("5h") == timedelta(hours=5)
           and limits.parse_wait("none") is None, "limits.parse_wait failed")
    t_now = datetime(2026, 12, 24, 20, 0).astimezone()
    expect(not limits.can_wait(t_now + timedelta(minutes=1), timedelta(0), t_now)
           and limits.can_wait(t_now + timedelta(hours=5), timedelta(hours=5), t_now)
           and not limits.can_wait(t_now + timedelta(hours=5, minutes=1), timedelta(hours=5), t_now)
           and not limits.can_wait(t_now + timedelta(days=9), None, t_now)
           and not limits.can_wait(None, timedelta(minutes=30), t_now)
           and limits.can_wait(None, timedelta(hours=1), t_now),
           "limits.can_wait boundary checks failed")
    expect([limits.window(m) for m in (300, 1380, 1440, 4320, 10080)] == ["5h", "23h", "1d", "3d", "week"]
           and [limits.bucket(m, used, "T") for m, used in ((300, 25), (10080, 130), (1440, -5))] == [
               {"name": n, "window": w, "remaining_fraction": left, "reset_time": "T"}
               for n, w, left in (("5h", "5h", 0.75), ("week", "weekly", 0), ("1d", "1d", 1))], "limits: a window is told as")
    clock, naps, told = [t_now], [], []
    with unittest.mock.patch.object(limits, "datetime", types.SimpleNamespace(
            now=lambda: types.SimpleNamespace(astimezone=lambda: clock[0]))), unittest.mock.patch.object(
            limits.time, "sleep", lambda s: (naps.append(s), clock.__setitem__(0, clock[0] + timedelta(seconds=s)))):
        for at, until in ((None, limits.UNKNOWN_RESET), (timedelta(minutes=-3), limits.STALE_RETRY), (timedelta(seconds=90),) * 2,
                          (timedelta(days=30), limits.MAX_PAUSE)):
            was = clock[0]
            back = limits.wait("a \n limit", told.append, at and was + at)
            expect(back == was + until and clock[0] == back + limits.SLACK and max(naps) == 60 and naps[-1] > 0,
                   "limits.wait: for a reset in %s it waits" % at, back - was, clock[0] - was, naps[-3:])
    expect(len(told) == 4 and told[0].startswith("usage limit (a limit); waiting until "), "limits.wait: it says", told)
    desc = limits.describe("Claude", "You've hit your weekly limit", datetime(2026, 12, 26, 17, 0).astimezone())
    expect(desc.startswith("Claude usage limit reached (resets 2026-12-26 17:00") and "weekly limit" in desc,
           "limits.describe format mismatch", desc)
    expect("(resets 2026-12-26 17:00:07" in limits.describe("Claude", "", datetime(2026, 12, 26, 17, 0, 7).astimezone()),
           "limits.describe drops the seconds of a reset")
    expect(limits.describe("Codex", "credits exhausted", None) == "Codex usage limit reached: credits exhausted",
           "limits.describe without reset failed")


def costs(tmp):
    """The cost line when the label's last session did nothing, and what a message and a failed resume cost."""
    def put(name, rows):
        open(os.path.join(tmp, name), "w").write(jsonl(rows))
        return os.path.join(tmp, name)

    for vendor, name in ((codex, "codex"), (agy, "agy")):
        one = put(name + "-1.jsonl", session(name, STEPS))
        got = vendor.cost([], [one, put(name + "-2.jsonl", [])])
        expect(got == vendor.cost([], [one]) != "no usage reported",
               name + " cost: a last session without a model call hides the ones before it", got)
    done = [{"type": "result", "session_id": "S1", "total_cost_usd": 4.5}]
    failed = [{"type": "result", "session_id": "S1", "is_error": True, "total_cost_usd": 0}]
    got = claude.cost([put("out-1.jsonl", done), put("out-2.jsonl", failed)], [put("S1.jsonl", session("claude", STEPS))])
    expect(got == "$0.0003", "claude cost: a resume that failed at once makes the session free", got)
    short, long = ({"model": "claude-haiku-5-5", "usage": {"input_tokens": 1000, "cache_read_input_tokens": n}}
                   for n in (99000, 99001))
    expect(round(claude.price(long) / claude.price(short), 3) == 5,
           "claude cost: Haiku's price for a prompt over 100K tokens", claude.price(short), claude.price(long))
    expect(round(claude.price(dict(long, model="claude-opus-5-6")) / claude.price(dict(short, model="claude-opus-5-6")), 3) == 1,
           "claude cost: Haiku's price for a long prompt is taken for another model")
    used = {"cached_input_tokens": 200000, "cache_write_input_tokens": 40000, "output_tokens": 1000}
    got = [codex.price("gpt-6.2-sol", dict(used, input_tokens=n)) for n in (272000, 272001)]
    expect([round(x, 4) for x in got] == [0.194, 0.383], "codex cost: a request on either side of the 272K price", got)
    call = dict(used, model="gemini-4-neon-high", input_tokens=1000, cache_read_tokens=100000)
    steps = [call, dict(call, model=None), dict(call, model="other-model-high")]
    got = [agy.usage(put("agy-%d.jsonl" % n, steps[:n]), digits=3)[1] for n in (2, 3)]
    expect(got == ["$0.066", ""], "agy cost: a compaction is not priced as the call before it, or a model without a "
           "price does not leave the cost out", got)


def retries(tmp):
    """The version check propagates limits when max_wait=0, releases its vendor lock before any wait."""
    import roundtrip
    import versioncheck
    soon = datetime.now().astimezone() + timedelta(minutes=10)
    waits, met = [], [roundtrip.Limit({"reply": "usage limit", "reset_at": soon})]

    def check(name):
        if met:
            raise met.pop()
        return {"failures": [], "lines": [], "sample": None, "usage": []}
    saved = roundtrip.check, limits.wait
    try:
        roundtrip.check = check
        limits.wait = lambda text, say, at: waits.append(at)
        passed = versioncheck.run_check("claude")
        # With max_wait=0, run_check raises roundtrip.Limit immediately without waiting.
        met.append(roundtrip.Limit({"reply": "usage limit", "reset_at": soon}))
        raised = False
        try:
            versioncheck.run_check("claude", timedelta(0))
        except roundtrip.Limit:
            raised = True
    finally:
        roundtrip.check, limits.wait = saved
    expect(not passed["failures"] and waits == [soon] and raised,
           "version check: valid wait skipped, or max_wait=0 did not raise Limit", passed, waits, raised)
    # ensure() releases the vendor lock before calling limits.wait(), and propagates Limit when max_wait=0.
    import fcntl as _fcntl
    vc_dir = os.path.join(tmp, "vc")
    state_dir = os.path.join(tmp, "vc-var")
    os.makedirs(state_dir, exist_ok=True)
    lock_free = []
    ensured_met = [roundtrip.Limit({"reply": "usage limit", "reset_at": soon})]

    def check_lock(text, say, at):
        with open(os.path.join(vc_dir, "lock-claude"), "a") as lf:
            try:
                _fcntl.flock(lf, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                lock_free.append(True)
            except OSError:
                lock_free.append(False)

    saved2 = (roundtrip.VC_DIR, versioncheck.STATE, versioncheck.run_once, versioncheck.load, limits.wait)
    try:
        roundtrip.VC_DIR, versioncheck.STATE = vc_dir, state_dir
        nobody = types.SimpleNamespace(NAME="Claude", version=lambda: "9.9.9", signed_out=lambda: "claude auth login")
        versioncheck.load = lambda name: nobody
        refused = []
        for start in (versioncheck.ensure, versioncheck.use_passed):
            try:
                start("claude")
            except SystemExit as e:
                refused.append(str(e))
        expect(len(refused) == 2 and all("Run `claude auth login`" in x for x in refused) and ensured_met,
               "versioncheck: a CLI nobody is signed in to was not refused at once", refused)
        versioncheck.load = lambda name: types.SimpleNamespace(version=lambda: "9.9.9", signed_out=lambda: None)
        versioncheck.run_once = lambda name: (_ for _ in ()).throw(ensured_met.pop()) if ensured_met else {
            "failures": [], "lines": ["ok"], "sample": None, "usage": [], "seconds": 0}
        limits.wait = check_lock
        # First verify max_wait=0 propagates without waiting or writing state.
        raised0 = False
        try:
            versioncheck.ensure("claude", timedelta(0))
        except roundtrip.Limit:
            raised0 = True
        expect(raised0 and not lock_free and not versioncheck.load_state("claude"),
               "versioncheck.ensure(max_wait=0) did not propagate or wrote state", raised0, lock_free)
        # Now allow wait: lock must be released during limits.wait().
        ensured_met.append(roundtrip.Limit({"reply": "usage limit", "reset_at": soon}))
        versioncheck.ensure("claude", timedelta(hours=1))
        expect(lock_free == [True] and versioncheck.load_state("claude").get("version") == "9.9.9",
               "versioncheck.ensure held vendor lock during wait or did not save state after pass", lock_free)
        # A run that never waits: the last version that passed while it is installed, then the new one, and no check.
        program = os.path.join(tmp, "claude-9.9.9")
        open(program, "w").write("#!/bin/sh\n")
        os.chmod(program, 0o755)
        ensured_met.append(AssertionError("a check ran"))
        found = []
        for passed in (program, None):
            versioncheck.load = lambda name: types.SimpleNamespace(
                version=lambda: "9.9.10", signed_out=lambda: None, installed=lambda number: passed)
            with unittest.mock.patch.dict(os.environ):
                versioncheck.use_passed("claude")
                found.append(os.path.realpath(shutil.which("claude") or "") == os.path.realpath(program))
        expect(found == [True, False] and versioncheck.load_state("claude").get("version") == "9.9.9",
               "versioncheck.use_passed did not run the version that passed, or not the new one once that is gone", found)
    finally:
        roundtrip.VC_DIR, versioncheck.STATE, versioncheck.run_once, versioncheck.load, limits.wait = saved2


def editing(tmp):
    """What `ctx restart` accepts and refuses, the next session's first message and its rows in that session's export."""
    folder = os.path.join(tmp, "claude-edit")

    def restart(change, steps=STEPS, vendor="claude"):
        """`ctx restart` after this change to the exported rows, the session by then holding these steps."""
        where = os.path.join(tmp, vendor + "-edit")
        rows = export(vendor, where, STEPS)
        open(os.path.join(where, "context.jsonl"), "w", encoding="utf-8", errors="surrogateescape").write(
            change(rows) or jsonl(rows))
        open(os.path.join(where, "session.jsonl"), "w", errors="backslashreplace").write(jsonl(session(vendor, steps)))
        code, said = ctx_run(vendor, where, "restart")
        return said if code == 0 and os.path.exists(os.path.join(where, "restart")) else "REFUSED " + said

    for case, change, told, vendor in (
            ("no edits", lambda rows: None, "has no edits", "claude"),
            ("an unknown role", lambda rows: rows[2].update(role="tool"), "role must be", "claude"),
            ("an unknown id", lambda rows: rows[2].update(id="r9"), "no exported message has id 'r9'", "claude"),
            ("a list as an id", lambda rows: rows[2].update(id=[]), "no exported message has id []", "claude"),
            ("a file without messages", lambda rows: "\n", "holds no messages", "claude"),
            ("a line that is not JSON", lambda rows: '{"role": \n', "line 1: not valid JSON", "claude"),
            ("a line that is no message", lambda rows: jsonl(rows) + "7\n", "not a JSON object", "claude"),
            ("a message without text", lambda rows: rows[2].update(content=" "), "content must be a non-empty string", "claude"),
            ("a message that is a number", lambda rows: rows[2].update(content=7), "content must be a non-empty string",
             "claude"),
            ("a message given twice", lambda rows: rows.append(rows[2]), "appears twice", "claude"),
            ("a byte that is not UTF-8", lambda rows: jsonl(rows) + "\udce9", "is not UTF-8", "claude"),
            ("a message longer than agy takes", lambda rows: rows[0].update(content="x" * (agy.SEED_MAX + 1)), "bytes",
             "agy")):
        said = restart(change, vendor=vendor)
        expect(said.startswith("REFUSED ") and told in said, "restart check: %s was not refused" % case, told, said)
    said = restart(lambda rows: json.dumps(rows[:-1], indent=1))
    expect("0 changed, 1 removed, 0 added" in said, "restart check: the rows written as one JSON array give", said)
    os.remove(os.path.join(folder, "context.jsonl"))
    code, said = ctx_run("claude", folder, "restart")
    expect(code and "was not written by ctx; run ctx first" in said, "restart check: without an export it says", said)
    for vendor in PACKED:
        said = restart(lambda rows: rows[1].update(content="EDITED"), STEPS + [("raw", PACKED[vendor][0])], vendor)
        expect(said.startswith("REFUSED ") and "changed since" in said,
               "restart check (%s): edits written before the vendor compacted the session were accepted" % vendor, said)
        where = os.path.join(tmp, vendor + "-edit")
        export(vendor, where, STEPS)
        open(os.path.join(where, "session.jsonl"), "w").write(jsonl(session(vendor, STEPS + [("raw", PACKED[vendor][0])])))
        code, said = ctx_run(vendor, where)
        expect(not code, "export (%s): a file nobody edited is refused once the vendor compacted the session" % vendor, said)

    # A CLI that cut a long text in the middle of an emoji leaves half of it.
    rows = export("claude", folder, STEPS + [("user", "cut \ud83d")])
    expect(isinstance(rows, list) and shape(rows)[-1] == ("user", "cut ?"), "export: half an emoji in a session", rows)

    def edit(rows):
        del rows[2]
        rows[-1]["content"] = "done MARK-BRAVO"
        rows.append({"role": "user", "content": "ADDED-ROW"})

    # After the export the user and the model each said a word, and the model's `ctx restart` is still running.
    later = STEPS + [("user", "go on"), ("say", "restarting"), ("call", "ctx restart", "call_3")]
    said = restart(edit, later)
    code, again = ctx_run("claude", folder)
    expect("1 changed, 1 removed, 1 added" in said and not said.startswith("REFUSED ") and code
           and "not applied" in again, "restart check: a changed, a removed and an added row, then a second export, "
           "give", said, again)
    paused = {"seq": 3, "command": "ctx restart", "result": "restart requested\n[exit code 0]\n[bitless] r3 ~9 tok"}
    json.dump(paused, open(os.path.join(folder, "paused.json"), "w"))
    # Claude Code, stopped in the middle of the call, wrote an error as its result.
    stopped = jsonl(session("claude", later + [("result", "Connection closed", "call_3")]))
    open(os.path.join(folder, "session.jsonl"), "w").write(stopped)
    code, said = ctx_run("claude", folder, "seed")
    seed = json.load(open(os.path.join(folder, "seed.json"))) if code == 0 else {"text": said, "rows": []}
    text = seed["text"]
    expect(text.startswith("the task\n\n[bitless] The conversation was restarted from your edited context file "
                           "(1 changed, 1 removed, 1 added; context ~")
           and re.findall(r"\n\n--- (\w+ \w+) ---\n", text) == ["you 000001", "you 000003", "result r2", "you 000005",
                                                                "user n8", "user 000006", "you 000007", "you c3", "result r3"]
           and "--- you 000005 ---\ndone MARK-BRAVO\n\n" in text and "--- you c3 ---\n$ ctx restart\n\n" in text
           and text.endswith("[bitless] r3 ~9 tok\n\n" + ctx.SEED_END), "seed: the next session's first message", text)
    # The next session: its first message is the seed, and the export shows the seed's rows in its place.
    rows = export("claude", folder, [("user", text), ("say", "next")], "bbbb")
    expect(isinstance(rows, list) and [r["id"] for r in rows] == [r["id"] for r in seed["rows"]] + ["000001x"]
           and shape(rows)[-2:] == [("tool_result", paused["result"]), ("assistant", "next")],
           "seed: the session it started is not exported as the seed's rows and what came after", shape(rows))
    said = restart(lambda rows: "\n".join(json.dumps(dict(r, content="cut \ud83d") if r is rows[1] else r) for r in rows))
    code, told = ctx_run("claude", folder, "seed")
    kept = json.load(open(os.path.join(folder, "seed.json")))["text"]
    expect(not said.startswith("REFUSED ") and not code and "\ncut ?\n" in kept, "restart check: half an emoji in an edited row",
           said, told, kept)
    # The model dropped the task, and the command that asked for the restart holds half of an emoji.
    json.dump(dict(paused, command="echo \ud83d; ctx restart"), open(os.path.join(folder, "paused.json"), "w"))
    halved = STEPS + [("call", "echo \ud83d; ctx restart", "call_3")]
    said = restart(lambda rows: rows.pop(0) and None, halved)
    code, told = ctx_run("claude", folder, "seed")
    kept = "" if code else json.load(open(os.path.join(folder, "seed.json")))["text"]
    expect(kept.startswith("[bitless] ") and "All of" in kept and "\n$ echo ?; ctx restart\n" in kept,
           "seed: without the task, and with half an emoji in the paused command", said, told, kept[:400])
    json.dump(paused, open(os.path.join(folder, "paused.json"), "w"))
    # The file was broken after its check: the session's own rows go in, and the message says so.
    restart(edit, later)
    open(os.path.join(folder, "context.jsonl"), "w").write("{")
    code, said = ctx_run("claude", folder, "seed")
    kept = json.load(open(os.path.join(folder, "seed.json")))["text"]
    expect(not code and "your edits were not applied" in kept and "--- result r1 ---" in kept,
           "seed: a file broken after its check gives", said, kept[:400])
    # On agy the edits just fit, and the command that asked for the restart is long.
    where = os.path.join(tmp, "agy-edit")
    said = restart(lambda rows: rows[2].update(content="x" * (agy.SEED_MAX - 15000)), vendor="agy")
    json.dump(dict(paused, command="y" * 20000 + " && ctx restart"), open(os.path.join(where, "paused.json"), "w"))
    code, told = ctx_run("agy", where, "seed")
    kept = json.load(open(os.path.join(where, "seed.json")))["text"]
    expect(not said.startswith("REFUSED ") and not code and len(kept.encode()) <= agy.SEED_MAX
           and "cut to fit" in kept and kept.endswith("[bitless] r3 ~9 tok\n\n" + ctx.SEED_END),
           "seed: a message longer than agy takes", said, told, len(kept))


# wrapper.py run whole, its limit wait returning at once.
DRIVE = ("import runpy, sys; sys.path.insert(0, %r); import limits; limits.wait = lambda *a, **kw: None; "
         "sys.argv[0] = %r; runpy.run_path(sys.argv[0], run_name='__main__')" % (SRC, SRC + "/wrapper.py"))
# Any of the three CLIs, by the name it is saved under: it takes messages and writes its session file as that vendor does,
# and calls the run's real bash server. With a file `talk` in its home each message says what to do: `run COMMAND`, `think`
# until the next message, `die` unread, or reply. Without one its first session exports, edits and restarts, or ends at
# the usage limit, and its second shows what it was started with.
FAKE_CLI = """#!%(python)s
import json, os, queue, re, signal, subprocess, sys, threading, time, uuid
name, home, a = os.path.basename(sys.argv[0]), os.environ["HOME"], sys.argv[1:]
if a[:2] == ["usage", "--json"]:
    sys.exit(print(json.dumps({"command": {"data": {"groups": [{"name": "G", "buckets": []}]}}})))
if a[:1] == ["--version"] and os.path.exists(os.path.join(home, "version")):
    sys.exit(print(open(os.path.join(home, "version")).read()))
if a[:1] in (["--version"], ["usage"], ["models"]):
    sys.exit(print("0.0-%(pid)d"))
if a[:2] == ["debug", "models"]:
    sys.exit(print(json.dumps({"models": [{"slug": "m"}]})))
if "/usage" in a:
    sys.exit(print(json.dumps({"usage_report": {"rate_limits": {"limits": [
        {"group": "session", "percent": 40, "resets_at": "R", "scope": None},
        {"group": "weekly", "percent": 120, "resets_at": None, "scope": {"model": {"display_name": "M"}}}]}}})))
if "--no-session-persistence" in a:
    sys.exit(print(json.dumps({"type": "control_response", "response": {"response": {"models": [
        {"value": "default", "displayName": "D"}, {"value": "opus", "displayName": "Opus 9"},
        {"value": "old", "displayName": "Old", "overflow": True}]}}})))


def fork(source):
    # The copy's file has only what comes after; the command under way counts as stopped in it.
    held, copy = json.load(open(os.path.join(home, "steps-" + source))), str(uuid.uuid4())
    held += [("result", "aborted", held[-1][2])] if held[-1][0] == "call" else []
    json.dump(held, open(os.path.join(home, "steps-" + copy), "w"))
    json.dump(len(held), open(os.path.join(home, "forked-" + copy), "w"))
    return copy


if a[:1] == ["acp"] and "--agent" not in a:
    for m in map(json.loads, sys.stdin):
        copy = fork(m["params"]["sessionId"]) if m["method"] == "session/fork" else None
        print(json.dumps({"id": m["id"], "result": {"sessionId": copy}}), flush=True)
    sys.exit()
if a == ["app-server"]:
    for m in map(json.loads, sys.stdin):
        if m["method"] == "thread/fork":
            print(json.dumps({"id": m["id"], "result": {"thread": {"id": fork(m["params"]["threadId"])}}}), flush=True)
        elif "id" in m:
            print(json.dumps({"id": m["id"], "result": {"rateLimits": {"primary": {
                "usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 86400}}, "rateLimitResetCredits": {
                    "availableCount": 3, "credits": [{"expiresAt": None}, {"expiresAt": 172800}, {"expiresAt": 86400}]}}}),
                  flush=True)
    sys.exit()
sys.path.insert(0, os.path.join(%(root)r, "check"))
os.environ["FH_VENDOR"] = name
import checks
TALK, working = os.path.exists(os.path.join(home, "talk")), False
env, steps, inbox, bash_server = dict(os.environ), [], queue.Queue(), None
# agy's prompts without an answer; its bash tool's permissions; set once it has a conversation.
asked, allowed, opened = [], queue.Queue(), threading.Event()
QUOTA = "You have exhausted your quota on this model."


def keep(start, text):
    n = len([f for f in os.listdir(home) if f.startswith(start)])
    open(os.path.join(home, "%%s%%d" %% (start, n)), "w").write(text)
    return n


def out(**e):
    print(json.dumps(e), flush=True)


def update(kind, **more):
    out(method="session/update", params={"sessionId": sid, "update": dict(more, sessionUpdate=kind)})


def chunk(text, more=0):
    update("agent_message_chunk", messageId="step-%%d" %% (len(steps) + more), content={"type": "text", "text": text})


def open_session(session_id, resume):
    global sid, session, n
    sid = session_id or str(uuid.uuid4())
    n = keep("argv-", json.dumps(a + ["resume"] * resume))
    session = (checks.claude.session_path(os.getcwd(), sid) if name == "claude" else
               os.path.join(home, ".codex", "sessions", "2026", "01", "01", "rollout-2026-%%s.jsonl" %% sid)
               if name == "codex" else
               os.path.join(home, ".gemini", "antigravity-cli", "brain", sid, ".system_generated", "logs",
                            "transcript_full.jsonl"))
    if resume:
        steps.extend(map(tuple, json.load(open(os.path.join(home, "steps-" + sid)))))


def acp(m, p, method):
    # agy's input.
    if not method:
        allowed.put(m["result"]["outcome"].get("optionId"))
    elif method in ("session/new", "session/resume"):
        env.update((x["name"], x["value"]) for x in p["mcpServers"][0]["env"])
        open_session(p.get("sessionId"), "sessionId" in p)
        out(id=m["id"], result={"sessionId": sid, "models": {"currentModelId": "gemini-4-neon-high"}})
        update("usage_update", used=0, size=1048576)
        opened.set()
    elif method == "session/cancel":
        if asked:
            inbox.put((None, "stop"))
    elif method == "session/prompt":
        text = p["prompt"][0]["text"]
        if asked and (text == "too late" or any(mid is None for mid, _ in inbox.queue)):
            return out(id=m["id"], error={"code": -32603, "message": "the running prompt is being cancelled"})
        # The one before is answered as soon as agy has the next.
        while asked:
            out(id=asked.pop(0), result={"stopReason": "end_turn"})
        asked.append(m["id"])
        images = [b for b in p["prompt"][1:] if b["type"] == "image"]
        open(os.path.join(home, "images"), "a").write(json.dumps(images) if images else "")
        inbox.put((len(images), text))
    else:
        keep("model-", p["modelId"]) if method == "session/set_model" else None
        out(id=m["id"], result={})


def listen():
    # The CLI's input; its end is the CLI's.
    for m in map(json.loads, sys.stdin):
        p, method = m.get("params") or {}, m.get("method")
        if name == "agy":
            acp(m, p, method)
        elif m.get("type") == "user":
            inbox.put((m["uuid"], m["message"]["content"]))
        elif (m.get("request") or {}).get("subtype") == "get_context_usage":
            out(type="control_response", response={"subtype": "success", "response": {"rawMaxTokens": 1000000}})
        elif m.get("type") == "control_request" or method == "turn/interrupt":
            # With send_now, only a turn under way is stopped, and only for a message it has not read.
            asked = m.get("request") or {}
            if not asked.get("send_now") or working and any(mid == asked["message_uuid"] for mid, _ in inbox.queue):
                inbox.put((None, "stop"))
        elif method in ("thread/start", "thread/resume"):
            open_session(p.get("threadId"), "threadId" in p)
            out(id=m["id"], result={"thread": {"id": sid}})
        elif method == "turn/steer" and p["input"][0]["text"] == "too late":
            out(id=m["id"], error={"code": -32600, "message": "no active turn to steer"})
        elif "id" in m:
            out(id=m["id"], result={})
            if method == "turn/start":
                keep("effort-", str(p.get("effort")))
                out(method="turn/started", params={"turn": {"id": "t"}})
            if method in ("turn/start", "turn/steer"):
                inbox.put((p["clientUserMessageId"], p["input"][0]["text"]))
    if not os.path.exists(os.path.join(home, "deaf")):
        os._exit(0)


def hear():
    # The next message, read; None for an interrupt.
    mid, text = inbox.get()
    if mid is None:
        return None
    if TALK and text == "die":
        os._exit(1)
    if name == "claude" and text.startswith("/"):
        # One of its own commands, which it answers itself.
        end("not available")
        return hear()
    known = os.path.join(home, "known-%%s" %% mid)
    if name == "claude" and (os.path.exists(known) or text == "hush"):
        # It takes a message by its id once, also one that it saved and had no time to tell of.
        open(known, "w").close()
        return hear()
    if text == "mislay" and not os.path.exists(os.path.join(home, "mislaid")):
        # It ends its turn and never says that it has this one.
        open(os.path.join(home, "mislaid"), "w").close()
        return ""
    keep("message-", text)
    # Lines that are no event: JSON and no JSON.
    print("0\\nno JSON", flush=True)
    if name == "claude":
        out(type="user", isReplay=True, uuid=mid, message={"role": "user", "content": text})
    elif name == "codex":
        out(method="item/started", params={"item": {"type": "userMessage", "id": mid, "clientId": mid}})
    limit = n == 0 and open(os.path.join(home, "limit")).read()
    if limit == "unsaved":
        out(id=asked.pop(), error={"code": -32603, "message": QUOTA})
        return hear()
    # agy saves a message, and with the first one the conversation, a moment after it got it.
    time.sleep(0.5 * (name == "agy" and not steps))
    write("user", text)
    if limit:
        end(None, "spent")
        return hear()
    return text


def arguments(command):
    return dict({"command": command}, **({"description": "Did a step"} if env.get("FH_DESCRIBE") else {}))


def write(*step):
    steps.append(step)
    lines = checks.session(name, steps, sid[:8])
    if name == "claude" and step[0] in ("call", "say"):
        content = [dict(b, input=arguments(step[1])) if b["type"] == "tool_use" else b for b in lines[-1]["message"]["content"]]
        out(type="assistant", message=dict(lines[-1]["message"], content=content, usage={"input_tokens": 1e6}))
    elif name == "claude" and step[0] == "result":
        out(type="user", message=lines[-1]["message"])
    elif name == "agy" and step[0] == "call":
        tool = {"toolCallId": step[2], "name": "mcp_fh_bash", "rawInput": arguments(step[1])}
        update("tool_call", status="in_progress", **tool)
        out(id="ask", method="session/request_permission", params={"sessionId": sid, "toolCall": tool, "options": [
            {"optionId": "allow", "kind": "allow_once"}, {"optionId": "deny", "kind": "reject_once"}]})
    elif name == "agy" and step[0] == "result":
        update("tool_call_update", toolCallId=step[2], status="completed", rawOutput=step[1])
    elif name == "agy" and step[0] == "say":
        chunk(step[1])
    elif name == "codex" and step[0] in ("call", "result"):
        item = {"type": "mcpToolCall", "id": step[2], "arguments": arguments(step[1])}
        if n == 0:
            # A new session's window stays unknown here, to see that the run remembers it.
            out(method="thread/tokenUsage/updated", params={"tokenUsage": {"modelContextWindow": 258400}})
        out(method="item/started", params={"item": item}) if step[0] == "call" else out(
            method="item/completed", params={"item": dict(item, result={"content": [{"type": "text", "text": step[1]}]})})
    if os.path.exists(os.path.join(home, "forked-" + sid)):
        cut = len(checks.session(name, steps[:json.load(open(os.path.join(home, "forked-" + sid)))], sid[:8]))
        lines = [{"payload": {"history_base": {"end_ordinal_exclusive": cut}}}] * (name == "codex") + lines[cut:]
    os.makedirs(os.path.dirname(session), exist_ok=True)
    # A stop in the middle leaves the files whole.
    for path, text in (session, checks.jsonl(dict(e, ordinal=i) for i, e in enumerate(lines))), (
            os.path.join(home, "steps-" + sid), json.dumps(steps)):
        with open(path + ".tmp", "w") as f:
            f.write(text)
        os.rename(path + ".tmp", path)


def bash(command):
    call = "toolu_%%06d" %% len(steps)
    write("call", command, call)
    if name == "claude":
        out(type="system", subtype="permission_denied", tool_use_id="other", message="A notice in words")
    if name == "agy" and allowed.get() != "allow":
        os._exit(9)
    # The model's call is known before bitless has it.
    time.sleep(3 * command.startswith("echo slowly"))
    bash_server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": len(steps), "method": "tools/call",
                                        "params": {"name": "bash", "arguments": {"command": command}}}) + "\\n")
    bash_server.stdin.flush()
    content = json.loads(bash_server.stdout.readline())["result"]["content"]
    open(os.path.join(home, "images"), "a").write(json.dumps(content[1:]))
    said = content[0]["text"]
    # What each CLI reports for a result with a picture; Codex does so when it is over 1 MiB.
    write("result", {"claude": content + [{"type": "text", "text": "[Image: source: /copy.png]"}],
                     "codex": json.dumps({"content": content}, separators=(",", ":"))}[name] if content[1:] else said, call)
    while name == "agy" and inbox.queue and inbox.queue[0][0]:
        # The result's pictures, which came as a message while the command ran.
        images, text = inbox.get()
        write("raw", {"type": "USER_INPUT", "content": "<USER_REQUEST>\\n%%s\\n</USER_REQUEST>" %% text,
                      "media": [{"uri": "/copy.png"}] * images, "step_index": len(steps)})
    return said


def end(reply, how="completed"):
    if name == "claude":
        out(type="result", is_error=how != "completed", result=reply, num_turns=1, session_id=sid, total_cost_usd=0.25,
            terminal_reason=how)
    elif name == "codex":
        if reply:
            out(method="item/completed", params={"item": {"type": "agentMessage", "id": "m", "text": reply}})
        out(method="turn/completed", params={"turn": {"id": "t", "status": how}})
    else:
        if how == "spent":
            chunk("\\n\u26a0 " + QUOTA + "\\n", 1)
        elif reply and steps[-1][:2] != ("say", reply):
            chunk(reply, 1)
        for prompt in asked[:]:
            asked.remove(prompt)
            out(id=prompt, result={"stopReason": "cancelled" if how == "cancelled" else "end_turn"})


if name == "claude":
    env.update(json.load(open(a[a.index("--mcp-config") + 1]))["mcpServers"]["fh"]["env"])
    resumed, forked = "--resume" in a, "--fork-session" in a
    if forked:
        # The copy holds what its source did, with the times it had there.
        held = [json.loads(x) for x in open(a[a.index("--resume") + 1])]
        steps.extend(("raw", x) for x in held)
        resumed = False
    open_session(a[a.index("--resume" if resumed else "--session-id") + 1], resumed)
elif name == "codex":
    setting = [x for x in a if x.startswith("mcp_servers.fh=")][0].split("=", 1)[1]
    env = json.loads(re.sub(r'([{,])(\\w+)=', r'\\1"\\2":', setting))["env"]
else:
    keep("agent-", a[a.index("--agent") + 1])
threading.Thread(target=listen, daemon=True).start()
if name == "agy":
    opened.wait()
open(os.path.join(home, "cwd"), "w").write(os.getcwd())
bash_server = subprocess.Popen([%(python)r, "-I", os.path.join(%(root)r, "src", "bash_server.py")], env=env,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
while TALK:
    text, read, how = hear(), [], "completed"
    if text is None:
        # An interrupt between two turns does nothing.
        continue
    working = True
    while text:
        read.append(text)
        if text.startswith("[bitless] You are now a copy"):
            text = text.split("\\n\\n", 1)[1]
        if text.startswith("run "):
            bash(text[4:])
            # What came meanwhile is read now.
            time.sleep(0.2)
        elif text == "think":
            while inbox.empty() or name == "claude" and inbox.queue[-1][0]:
                time.sleep(0.02)
        elif text == "break":
            os._exit(1)
        elif text == "drop":
            write("call", "echo never", "toolu_dropped")
            os._exit(1)
        elif text == "deafen":
            open(os.path.join(home, "deaf"), "w").close()
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        elif text == "spend":
            how = "spent" if name == "agy" else "You've hit your session limit · resets 3pm"
            break
        if inbox.empty():
            break
        if any(mid is None for mid, _ in inbox.queue):
            how = {"codex": "interrupted", "agy": "cancelled", "claude": "aborted_streaming"}[name]
            inbox.queue.remove((None, "stop"))
            break
        text = hear()
    if how == "completed":
        write("say", "got " + " + ".join(read))
    working = False
    end("got " + " + ".join(read) if how == "completed" else how if text == "spend" else None, how)
    # Claude Code takes a moment to go on with a message it has.
    time.sleep(0.05)
hear()
# A model's first call comes seconds after the CLI named its session; the wrapper links the file within its poll.
time.sleep(0.6)
if n == 0:
    bash("echo SECRET-ALPHA; export KEPT=shell-kept; echo side > made.txt; " + open(os.path.join(home, "probe")).read())
    bash("ctx")
    # The bash server never answers this call: the wrapper stops this process while it waits, which Claude Code reports.
    if name == "claude":
        signal.signal(signal.SIGTERM, lambda *_: (os.write(1, json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": steps[-1][2], "content": "Connection closed"}]}}).encode() + b"\\n"),
            os._exit(143)))
    bash("%(python)s edit.py && ctx restart")
shown = bash("echo $KEPT; cat made.txt; ctx > /dev/null; cp $CTX_DIR/context.jsonl rows.jsonl")
write("say", "done")
end(shown)
""" % {"python": state.PYTHON, "root": ROOT, "pid": os.getpid()}
# Files the rules hide from the shell: one it asks view to send, one a link would make the bash server overwrite.
HIDDEN = '(deny file-read* file-read-data file-write* (regex #"/[.](claude|codex|gemini)/"))'
PROBE = ("printf 'image/png\\t%s/.claude/pic\\n' > $FH_VIEW_QUEUE; ln -s %s/.claude/target $CTX_DIR/paused.json.tmp; "
         "cat %s/.claude/pic > leaked.txt")
# The model's edit in the fake CLI's first session: a result removed, a message changed, a message added.
FAKE_EDIT = """import json, os
path = os.path.join(os.environ["CTX_DIR"], "context.jsonl")
rows = [json.loads(x) for x in open(path)]
rows = [dict(r, content="MARK-BRAVO") if "SECRET-ALPHA" in r["content"] else r for r in rows
        if r["role"] != "tool_result" or "SECRET-ALPHA" not in r["content"]]
open(path, "w").write("".join(json.dumps(r) + "\\n" for r in rows + [{"role": "user", "content": "ADDED-ROW"}]))
"""


def plans(tmp):
    """Each vendor's plan usage as `bitless usage` prints it for bb, from that vendor's own report."""
    home, got = os.path.join(tmp, "plans-home"), {}
    os.makedirs(os.path.join(home, "bin"))
    for vendor in ("claude", "codex", "agy"):
        open(os.path.join(home, "bin", vendor), "w").write(FAKE_CLI)
        os.chmod(os.path.join(home, "bin", vendor), 0o755)
        said = subprocess.run([os.path.join(ROOT, "bitless"), "usage", "--json"], capture_output=True, text=True, env=dict(
            os.environ, HOME=home, PATH=home + "/bin:" + os.environ["PATH"], FH_VENDOR=vendor)).stdout
        got[vendor] = said and json.loads(said)["command"]["data"]
    week = {"name": "week", "window": "weekly", "remaining_fraction": 0.6,
            "reset_time": datetime.fromtimestamp(86400).astimezone().isoformat()}
    expect(got == {"claude": {"groups": [
                       {"name": "All models", "buckets": [dict(week, name="5h", window="5h", reset_time="R")]},
                       {"name": "M", "buckets": [dict(week, remaining_fraction=0, reset_time=None)]}]},
                   "codex": {"groups": [{"name": "All models", "buckets": [week]}],
                             "resets": [{"left": 3, "expires_at": week["reset_time"]}]},
                   "agy": {"groups": [{"name": "G", "buckets": []}]}},
           "usage: a vendor's plan usage is not printed as bb reads it", got)
    for vendor, words in (("claude", '"loggedIn": false'), ("codex", "Not logged in"), ("agy", "Please sign in")):
        # Nobody is signed in, it fails for another reason, and it is not installed.
        for script, want in (("#!/bin/sh\necho '%s'; exit 1\n" % words, "Please sign in to "), (
                "#!/bin/sh\nexit 1\n", "" if vendor == "claude" else "bitless usage: "), (None, "bitless usage: ")):
            path = os.path.join(home, "bin", vendor)
            os.remove(path)
            if script:
                open(path, "w").write(script)
                os.chmod(path, 0o755)
            p = subprocess.run([os.path.join(ROOT, "bitless"), "usage", "--json"], capture_output=True, text=True, env=dict(
                os.environ, HOME=home, PATH=home + "/bin:/usr/bin:/bin", FH_VENDOR=vendor))
            expect(p.stderr.startswith(want) and len(p.stderr) < 300 and p.returncode == bool(want),
                   "usage: %s without an answer is not told in words" % vendor, script, p.returncode, p.stdout, p.stderr)
            open(path, "w").close()


def stopped_early(tmp):
    """A stop of Codex between the request for a thread and its answer."""
    sent = []
    live = codex.Live(types.SimpleNamespace(sid=None, fork=None, workdir=tmp, model="m", effort="low"), sent.append, False)
    live.begin("task", "id")
    for result in ({}, {}):
        live.read({"id": live.asked, "result": result})
    live.interrupt()
    live.read({"id": 3, "result": {"thread": {"id": "t"}}})
    expect("turn/start" not in [m.get("method") for m in sent], "codex: a stop before the thread is open starts its task",
           sent)


def driver(tmp):
    """The driver from start to end on the scripted CLI in an empty home: agy's usage limit before its conversation
    was saved, and on each vendor, and from a sandboxed shell, a restart from the edited context into a new session."""
    def drive(vendor, name, *flags, limit=""):
        """One job: its exit code and output, what its label names, and what the CLI was given and left behind."""
        home, label = os.path.join(tmp, name + "-home"), "fh-check-%d-%s" % (os.getpid(), name)
        run_dir, listed = os.path.join(state.RUNS, label), os.path.join(
            state.STATE, "codex-models-0.0-%d.json" % os.getpid())
        for rel, text in (("work/AGENTS.md", "PROJECT RULE 5c1e\n"), ("work/edit.py", FAKE_EDIT),
                          ("bin/" + vendor, FAKE_CLI), ("limit", limit),
                          (".claude/pic", "HIDDEN-PICTURE"), (".claude/target", "untouched"),
                          ("probe", PROBE % ((os.path.realpath(home),) * 3) if "--sandbox" in flags else "true")):
            os.makedirs(os.path.dirname(os.path.join(home, rel)), exist_ok=True)
            open(os.path.join(home, rel), "w").write(text)
        os.chmod(os.path.join(home, "bin", vendor), 0o755)
        try:
            p = subprocess.run(PY + ["-c", DRIVE, "run", "--vendor", vendor, "--session", label, "--dir", os.path.join(home, "work"), "x",
                                     "--skip-version-check"] + list(flags), capture_output=True, text=True,
                               env=dict(os.environ, HOME=home, PATH=home + "/bin:" + os.environ["PATH"]))
            saved = [open(f).read() for f in glob.glob(run_dir + "/label.json") + glob.glob(run_dir + "/.agents/agents/*")]
            events = ctx.jsonl(run_dir + "/events.jsonl")
            shown = [e for e in events if e.get("sessionUpdate") == "tool_call_update"]
            sizes = [(e["used"], e["size"]) for e in events if e.get("sessionUpdate") == "usage_update"]
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)
            if os.path.exists(listed):
                os.remove(listed)

        def left(start, folder=home):
            return [open(os.path.join(folder, f)).read() for f in sorted(os.listdir(folder)) if f.startswith(start)]
        end = dict({"session": None, "earlier": None}, **json.loads(saved[0]) if saved else {})
        return types.SimpleNamespace(
            # bash 3.2 now and then prints this into a command's output on a busy Mac; the command runs all the same.
            home=home, code=p.returncode, said=re.sub(r"bash: child setpgid .*\n", "", p.stdout + p.stderr),
            sid=end["session"], earlier=end["earlier"], shown=shown, sizes=sizes,
            agent="".join(saved[1:]), calls=[json.loads(x) for x in left("argv-")], messages=left("message-"),
            rows=[json.loads(x) for x in "".join(left("rows.jsonl", os.path.join(home, "work"))).splitlines()],
            out="".join(left("images") + left("leaked", os.path.join(home, "work"))), cwd="".join(left("cwd")),
            target="".join(left("target", os.path.join(home, ".claude"))))

    r = drive("agy", "agy-limit", "--max-limit-wait", "none", limit="unsaved")
    saved = os.path.join(r.home, ".gemini", "antigravity-cli", "brain", str(r.sid))
    expect(r.code == 0 and len(r.calls) == 2 and "resume" not in r.calls[1] and os.path.isdir(saved),
           "agy limit: with --max-limit-wait none a quota failure before the conversation was saved was not waited out "
           "and run again as a new one, which the label names", r.code, r.sid, r.calls, r.said)
    expect("PROJECT RULE 5c1e" in r.agent.split("\n---\n", 1)[-1] and r.messages == ["x", "x"],
           "agy context: the block is not in the agent's prompt alone, the message given again", r.agent, r.messages)

    # Every vendor lists the same skills: the person's, or the set of the folder that holds the repository.
    home = os.path.realpath(os.path.join(tmp, "skills-home"))
    for path in (".claude/skills/mine", "work/.agents/skills/works", "work/repo/.agents/skills/repos"):
        os.makedirs(os.path.join(home, path))
        open(os.path.join(home, path, "SKILL.md"), "w").write("---\nname: %s\n---\n" % os.path.basename(path))
    os.makedirs(os.path.join(home, "work", "repo", "inner"))
    for folder in ("work/repo", "work/repo/inner"):
        subprocess.run(["git", "init", "-q", os.path.join(home, folder)], check=True)
    with unittest.mock.patch.object(context, "HOME", home), unittest.mock.patch.dict(os.environ, HOME=home):
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        for vendor in (claude, codex, agy):
            for folder, names in (("", ["mine"]), ("work/repo", ["works", "repos"]), ("work/repo/inner", ["works"])):
                said = context.block(os.path.join(home, folder), **vendor.CONTEXT if hasattr(vendor, "CONTEXT") else {})
                listed = re.findall(r"(?m)^- (\S+): ", said.partition("<skills>")[2].partition("</skills>")[0])
                expect(listed == names, "skills: %s in /%s does not list %s" % (vendor.__name__, folder, names), listed)

    # What is in ~/.agents too counts once; a file that the vendor sends itself is left out.
    for path, text in ((".agents/AGENTS.md", "SHARED RULE"), (".claude/CLAUDE.md", "CLAUDE RULE"),
                       (".agents/skills/shared/SKILL.md", "---\nname: shared\n---\n"),
                       (".agents/skills/mine/SKILL.md", "---\nname: mine\ndescription: OUTDATED\n---\n"),
                       (".agents/mcp.json", '{"mcpServers": {"ours": {"command": "true"}, "both": {"command": "old"}}}'),
                       (".claude.json", '{"mcpServers": {"both": {"command": "new"}}}')):
        os.makedirs(os.path.dirname(os.path.join(home, path)), exist_ok=True)
        open(os.path.join(home, path), "w").write(text)
    plain = os.path.join(home, "plain")
    os.makedirs(plain)
    with unittest.mock.patch.object(context, "HOME", home), unittest.mock.patch.dict(os.environ, HOME=home):
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        for vendor, rules in ((claude, (1, 1)), (codex, (1, 0)), (agy, (1, 0))):
            said = context.block(plain, **vendor.CONTEXT if hasattr(vendor, "CONTEXT") else {})
            expect((said.count("SHARED RULE"), said.count("CLAUDE RULE")) == rules and "OUTDATED" not in said
                   and said.count("- mine: ") == said.count("- shared: ") == 1 and "- ours\n" in said,
                   "~/.agents: %s does not get what it holds once" % vendor.__name__, said)
        expect(context.mcp_client.servers(plain)["both"]["command"] == "new", "~/.agents: its MCP server replaces the "
               "one of that name in Claude Code's config")
        os.makedirs(os.path.join(home, ".codex"))
        os.symlink(os.path.join(home, ".agents", "AGENTS.md"), os.path.join(home, ".codex", "AGENTS.md"))
        expect("SHARED RULE" not in context.block(plain, **codex.CONTEXT), "~/.agents: Codex gets its instructions twice")

    profile = os.path.join(tmp, "profile")
    os.makedirs(os.path.join(profile, "skills", "s"))
    open(os.path.join(profile, "CLAUDE.md"), "w").write("PROFILE RULE 7d2a\n")
    open(os.path.join(profile, "skills", "s", "SKILL.md"), "w").write("---\nname: profile-skill\n---\n")
    r = drive("codex", "codex-profile", "--profile", os.path.relpath(profile))
    expect(r.code == 0 and all(x in r.messages[0] for x in (
        "PROFILE RULE 7d2a", "profile-skill", "(%s/skills/s/SKILL.md)" % profile, "PROJECT RULE 5c1e")),
           "codex profile: its instructions, skills or their full paths are not in the first message", r.messages[:1], r.said)

    # A restart on each vendor: the paused call, the stop, and the new session started from the edited rows.
    # Claude's stopped session is priced from its transcript (three Haiku messages), not the stream's partial usage.
    spent = {"claude": "$0.2503", "codex": "$0.0105, tokens in 5000 (cached 0) out 50",
             "agy": "$0.0079, tokens in 5000 (cached 0) out 50"}
    rules = os.path.join(tmp, "rules.sb")
    open(rules, "w").write(HIDDEN)
    for vendor, name, flags in (("claude", "claude", ()), ("claude", "claude-sandboxed", ("--sandbox", rules)),
                                ("codex", "codex", ("--limit", "300000")),
                                ("codex", "codex-sandboxed", ("--sandbox", rules)),
                                ("agy", "agy", ()), ("agy", "agy-sandboxed", ("--sandbox", rules))):
        if "--sandbox" in flags and spawn.NO_RULES:
            continue
        r = drive(vendor, name + "-restart", "--no-context", *flags)
        second, cost = "".join(r.messages[1:2]), re.search(r"cost: (.*)", r.said)
        expect(r.code == 0 and len(r.calls) == 2 and not {"--resume", "resume"} & set(r.calls[1])
               and "final: shell-kept\nside" in r.said and r.earlier not in (None, [], [r.sid])
               and "%s stopped for the restart" % vendor in r.said and "restart 1: 1 changed, 1 removed" in r.said,
               "restart (%s): the run did not stop at the paused call and go on in a new session with the shell as it "
               "was" % name, r.code, r.sid, r.earlier, len(r.calls), r.said)
        expect((" of 300.0K" in r.said) == ("--limit" in flags),
               "restart (%s): the status line does not show the limit, or shows one that was not set" % name, r.said)
        expect(r.messages[:1] == ["x"] and second.startswith("x\n\n[bitless] The conversation was restarted")
               and "SECRET-ALPHA" not in second and all(word in second for word in (
                   "MARK-BRAVO", "ADDED-ROW", "\n$ ctx\n", "edit.py && ctx restart\n",
                   "restart requested (1 changed, 1 removed, 1 added", ctx.SEED_END)),
               "restart (%s): the new session's first message" % name, second)
        expect([x["content"] for x in r.rows[:3]] == ["x", "MARK-BRAVO", "ADDED-ROW"] and len(r.rows) == 7
               and r.rows[-1]["role"] == "tool_result" and "restart requested" in r.rows[-1]["content"],
               "restart (%s): `ctx` in the new session does not show the rows it was started from" % name,
               [(x["id"], x["role"], x["content"][:60]) for x in r.rows])
        # The first command ends with a file that the sandbox denies it.
        texts = [e["content"][0]["content"]["text"] for e in r.shown if e.get("content")]
        expect([(e["status"], (e.get("rawOutput") or {}).get("exitCode")) for e in r.shown] == [
               ("failed", 1) if "--sandbox" in flags else ("completed", 0)] + [("completed", 0)] * 3
               and "restart requested" in texts[2] and not any(x in "".join(texts) for x in ("[bitless]", "copy.png")),
               "restart (%s): a command, one with a picture or the one that restarts, is not shown with its own exit code, or "
               "with what the CLI added" % name, r.shown)
        # Each scripted session reports one size of its own; between the two comes that of the rows the second starts from.
        size = 300000 if "--limit" in flags else {"claude": 1000000, "codex": 258400, "agy": 1048576}[vendor]
        used, cut = [n for n, _ in r.sizes], sum(x["tokens"] for x in r.rows)
        expect({n for _, n in r.sizes} == {size} and used.count(cut) == 1 and set(used[:1]) == set(used) - {cut} == set(used[-1:]),
               "context size (%s): not shown with the model's window during the work, right after a restart and from then on"
               % name, r.sizes, cut)
        expect(cost and cost.group(1) == spent[vendor], "restart (%s): the cost over both sessions is not %s"
               % (name, spent[vendor]), cost and cost.group(1))
        expect(r.target == "untouched" and base64.b64encode(b"HIDDEN-PICTURE").decode() not in r.out
               and "HIDDEN" not in r.out, "sandbox (%s): the shell got at a file the rules hide" % name,
               r.target, r.out)
        expect((r.cwd == os.path.realpath(os.path.join(r.home, "work"))) == (vendor != "agy"),
               "folder (%s): agy starts in the task folder, whose agents and hooks it would load, or another vendor "
               "does not" % name, r.cwd)


if __name__ == "__main__":
    # By its name: live.py counts its failures in that module, not in this one.
    import checks
    out = checks.offline()
    print("\n".join(out) or "all checks pass")
    sys.exit(1 if out else 0)
