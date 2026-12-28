#!/usr/bin/env python3
"""MCP servers from bash, as Freehand's `freehand mcp` (mcp.py, cli.cmd_mcp): no tool schema is in the context until
the model asks for one.

  mcp tools NAME              the server's tools, one line each
  mcp tools NAME TOOL         one tool with its input schema
  mcp call NAME TOOL '{json}' call it ('-' reads the JSON from stdin)
  mcp list                    the servers, their transport, and why one cannot be reached
  mcp login NAME...           sign in to servers that ask for it, one after another, in the person's default browser

Servers are read, never written, for the workdir ($FH_WORKDIR, else cwd) and any folders in $FH_MCP_PROJECTS
(colon-separated), later ones winning: the person's from ~/.agents/mcp.json and from what the vendors' modules name for
every vendor (Claude Code's config), `.mcp.json` at the git root or workdir, and the person's for that folder; then from
$FH_MCP_FILE, the servers an ACP client gave the run. Each file holds them under `mcpServers`. Stdio and streamable-HTTP
servers work, the latter with static headers or a sign-in of bitless's own (mcp_signin.py); header values, env
values, tokens and URL queries are never printed.
"""
import base64
import http.client
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import mcp_signin  # noqa: E402
import spawn  # noqa: E402

PROTOCOL = "2025-06-18"
HELLO = {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "fh-mcp", "version": "0.1"}}
TIMEOUT_S = 120.0
PROBE_S = 5.0
SAFE_EXT = re.compile(r"^[a-z0-9]{1,10}$")


class McpError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would send the headers of the config, such as an API key, on to wherever a server points."""
    def redirect_request(self, *_):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class NeedsRenewal(McpError):
    pass


class NeedsSignin(McpError):
    pass


def expand(value):
    """${NAME} and ${NAME:-default} from the environment, as Claude Code expands them."""
    def sub(m):
        return os.environ.get(m.group(1)) or (m.group(3) if m.group(2) else "")
    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-([^}]*))?\}", sub, str(value))


def redact(url):
    p = urllib.parse.urlsplit(str(url))
    return "%s://%s%s" % (p.scheme, p.netloc.rpartition("@")[2], p.path)


def _git_root(cwd):
    p = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return os.path.realpath(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None


def servers_in(path):
    try:
        with open(path) as f:
            held = json.load(f)
    except (OSError, ValueError):
        return {}
    found = held.get("mcpServers") if isinstance(held, dict) else None
    return found if isinstance(found, dict) else {}


def servers(cwd=None):
    cwd = os.path.realpath(cwd or os.environ.get("FH_WORKDIR") or os.getcwd())
    folders = [cwd] + [os.path.realpath(os.path.expanduser(p)) for p in
                       (os.environ.get("FH_MCP_PROJECTS") or "").split(":") if p]
    configs = [m.own_servers for m in spawn.modules() if hasattr(m, "own_servers")]
    found = dict(servers_in(os.path.expanduser("~/.agents/mcp.json")))
    for own in configs:
        found.update(own())
    for folder in folders:
        for d in dict.fromkeys([_git_root(folder) or folder, folder]):
            found.update(servers_in(os.path.join(d, ".mcp.json")))
        for d in dict.fromkeys([_git_root(folder) or folder, folder]):
            for own in configs:
                found.update(own(d))
    found.update(servers_in(os.environ.get("FH_MCP_FILE") or os.devnull))
    return {k: v for k, v in found.items() if isinstance(v, dict) and (v.get("command") or v.get("url"))}


def kind(spec):
    return spec.get("type") or ("http" if spec.get("url") else "stdio")


def describe(spec):
    if spec.get("url"):
        return "%s %s" % (kind(spec), redact(spec["url"]))
    return "stdio " + " ".join([str(spec["command"])] + [str(a) for a in spec.get("args") or []])


def probe(spec):
    """None when an HTTP server answers initialize, else why not; stdio servers start only when used. A sign-in that has
    to be renewed counts as an answer: a probe can be cut off, and with it the only copy of the new refresh token."""
    if not spec.get("url"):
        return None
    try:
        client = Client(spec)
        client.transport.timeout = PROBE_S
        client.transport.may_renew = False
        with client:
            return None
    except NeedsRenewal:
        return None
    except McpError as exc:
        return str(exc)
    except Exception as exc:  # noqa: BLE001
        return "could not start (%s)" % exc


def reachable(known):
    """{name: None or the reason it cannot be used}, probed in parallel."""
    out, threads = {}, []
    for name, spec in known.items():
        t = threading.Thread(target=lambda n=name, s=spec: out.__setitem__(n, probe(s)), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join(PROBE_S + 2)
    return {name: out.get(name, "no answer in %ds" % PROBE_S) for name in known}


def note(names, command):
    """What the first message says about the servers (Freehand's wording)."""
    return ("<mcp_servers>\nMCP servers the person has set up, reached from bash: "
            "`%s tools <server>` lists a server's tools, `%s tools <server> <tool>` shows one with its "
            "input schema, and `%s call <server> <tool> '<JSON arguments>'` calls it.\n" % (command, command, command)
            + "\n".join("- %s" % n for n in names) + "\n</mcp_servers>")


class Stdio:
    def __init__(self, spec):
        env = dict(os.environ, **{str(k): expand(v) for k, v in (spec.get("env") or {}).items()})
        argv = [expand(spec["command"])] + [expand(a) for a in spec.get("args") or []]
        try:
            self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         env=env, cwd=spec.get("cwd") or None)
        except OSError as exc:
            raise McpError("could not start `%s` (%s)" % (argv[0], exc.strerror or exc))
        self.inbox, self.errors = queue.Queue(), deque(maxlen=40)
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._drain, daemon=True).start()

    def _read(self):
        for raw in self.proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                message = json.loads(line)
                self.inbox.put(message) if isinstance(message, dict) else self.errors.append(line)
            except ValueError:
                self.errors.append(line)
        self.inbox.put(None)

    def _drain(self):
        for raw in self.proc.stderr:
            self.errors.append(raw.decode("utf-8", "replace").rstrip())

    def said(self):
        tail = "\n".join(self.errors).strip()
        return "; it said:\n%s" % tail[-2000:] if tail else ""

    def send(self, message):
        try:
            self.proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            raise McpError("the server stopped" + self.said())

    def receive(self, timeout):
        try:
            message = self.inbox.get(timeout=timeout)
        except queue.Empty:
            raise McpError("no answer from the server in %g seconds%s" % (timeout, self.said()))
        if message is None:
            raise McpError("the server stopped%s" % self.said())
        return message

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(3)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()


class Http:
    """Streamable HTTP: a POST per message, answered as JSON or as an event stream."""

    def __init__(self, spec):
        if kind(spec) == "sse":
            raise McpError("the old SSE transport is not supported; only stdio and streamable HTTP")
        self.url = expand(spec["url"])
        if not self.url.startswith(("http://", "https://")):
            raise McpError("its url is not an http address: %s" % redact(self.url))
        self.headers = {str(k): expand(v) for k, v in (spec.get("headers") or {}).items()}
        self.session = self.version = None
        self.inbox = deque()
        self.timeout = TIMEOUT_S
        # An Authorization header in the config is the person's own choice of sign-in.
        given = any(k.lower() == "authorization" for k in self.headers)
        self.account = None if given else mcp_signin.account(self.url, self.headers)
        self.signin = mcp_signin.load(self.account) if self.account else None
        self.may_renew = True

    def _renew(self):
        if not self.may_renew and self.signin.get("refresh_token"):
            raise NeedsRenewal("its sign-in has to be renewed")
        self.signin = mcp_signin.renew(self.account, self.signin["access_token"])

    def send(self, message, again=False):
        if self.signin and mcp_signin.ended(self.signin):
            self._renew()
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "User-Agent": "fh-mcp/0.1"}
        headers.update(self.headers)
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        if self.version:
            headers["MCP-Protocol-Version"] = self.version
        req = urllib.request.Request(self.url, data=json.dumps(message).encode("utf-8"), headers=headers, method="POST")
        if self.signin:
            req.add_unredirected_header("Authorization", "Bearer " + self.signin["access_token"])
        try:
            with OPENER.open(req, timeout=self.timeout) as resp:
                self.session = resp.headers.get("Mcp-Session-Id") or self.session
                if (resp.headers.get("Content-Type") or "").split(";")[0].strip() == "text/event-stream":
                    data = []
                    wanted = message.get("id") if "method" in message else None
                    for raw in resp:
                        line = raw.decode("utf-8", "replace").rstrip("\r\n")
                        if line.startswith("data:"):
                            data.append(line[5:].lstrip())
                        elif not line and data:
                            self._take("\n".join(data))
                            data = []
                            if wanted is not None and any(m.get("id") == wanted and "method" not in m
                                                         for m in self.inbox):
                                break
                    if data:
                        self._take("\n".join(data))
                else:
                    body = resp.read()
                    if body.strip():
                        self._take(body.decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and not self.account:
                raise McpError("the server refused the Authorization header of its config (HTTP 401)")
            if exc.code == 401:
                if self.signin and not again:
                    self._renew()
                    if self.signin:
                        return self.send(message, True)
                raise NeedsSignin("needs a sign-in (HTTP 401)")
            if exc.code in (301, 302, 303, 307, 308):
                raise McpError("the server redirects to %s; if that is its address, put it in the config"
                               % redact(urllib.parse.urljoin(self.url, exc.headers.get("Location") or "")))
            raise McpError("the server answered HTTP %d" % exc.code)
        except (OSError, http.client.HTTPException) as exc:
            raise McpError("could not reach %s (%s)" % (redact(self.url), getattr(exc, "reason", exc)))

    def _take(self, text):
        try:
            parsed = json.loads(text)
        except ValueError:
            return
        self.inbox.extend(m for m in (parsed if isinstance(parsed, list) else [parsed]) if isinstance(m, dict))

    def receive(self, timeout):
        if not self.inbox:
            raise McpError("the server's answer did not hold the reply that was asked for")
        return self.inbox.popleft()

    def close(self):
        pass


class Client:
    def __init__(self, spec):
        self.n = 0
        self.transport = Http(spec) if spec.get("url") else Stdio(spec)

    def __enter__(self):
        try:
            hello = self.request("initialize", HELLO)
            if isinstance(self.transport, Http):
                self.transport.version = str(hello.get("protocolVersion") or PROTOCOL)
            self.transport.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except BaseException:
            self.transport.close()
            raise
        return self

    def __exit__(self, *exc):
        self.transport.close()

    def request(self, method, params=None):
        self.n += 1
        wanted = self.n
        msg = {"jsonrpc": "2.0", "id": wanted, "method": method}
        if params:
            msg["params"] = params
        self.transport.send(msg)
        while True:
            message = self.transport.receive(TIMEOUT_S)
            if "method" in message:
                if "id" in message:
                    reply = ({"result": {}} if message["method"] == "ping" else
                             {"error": {"code": -32601, "message": "not supported by this client"}})
                    self.transport.send(dict({"jsonrpc": "2.0", "id": message["id"]}, **reply))
                continue
            if message.get("id") != wanted:
                continue
            if message.get("error"):
                err = message["error"]
                raise McpError(str(err.get("message") if isinstance(err, dict) else err))
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def tools(self):
        found, cursor = [], None
        for _ in range(50):
            page = self.request("tools/list", {"cursor": cursor} if cursor else None)
            found += [t for t in page.get("tools") or [] if isinstance(t, dict) and t.get("name")]
            cursor = page.get("nextCursor")
            if not cursor:
                break
        return found

    def call(self, tool, arguments):
        return self.request("tools/call", {"name": tool, "arguments": arguments})


def result_text(result):
    """Text parts as text; an image or audio part saved to a file, with its path (and `view` for images)."""
    out = []
    for part in result.get("content") or []:
        if not isinstance(part, dict):
            continue
        k = part.get("type")
        if k == "text":
            out.append(str(part.get("text", "")))
        elif k in ("image", "audio") and part.get("data"):
            mime = str(part.get("mimeType") or "application/octet-stream")
            ext = mime.split("/", 1)[-1].split("+", 1)[0].split(";", 1)[0].strip().lower()
            ext = ext if SAFE_EXT.fullmatch(ext) else "bin"
            folder = os.environ.get("FH_MCP_SAVE") or tempfile.mkdtemp(prefix="fh-mcp-")
            os.makedirs(folder, exist_ok=True)
            fd, path = tempfile.mkstemp(prefix=k + "-", suffix="." + ext, dir=folder)
            os.write(fd, base64.b64decode(part["data"]))
            os.close(fd)
            out.append("[%s (%s) saved to %s%s]" % (k, mime, path, "; `view` it to see it" if k == "image" else ""))
        elif k == "resource" and isinstance(part.get("resource"), dict):
            res = part["resource"]
            out.append(str(res.get("text")) if res.get("text") is not None else "[resource %s]" % res.get("uri"))
        elif k == "resource_link":
            out.append("[resource %s]" % part.get("uri"))
        else:
            out.append(json.dumps(part, ensure_ascii=False))
    if not out and result.get("structuredContent") is not None:
        out.append(json.dumps(result["structuredContent"], ensure_ascii=False, indent=1))
    return "\n".join(out)


def login(name, spec):
    say = lambda text: print("%s: %s" % (name, text), flush=True)  # noqa: E731
    try:
        if not spec.get("url"):
            raise McpError("runs on this machine and has no sign-in")
        http = Http(spec)
        if not http.account:
            raise McpError("signs in with the Authorization header of its config")
        mcp_signin.login(http.url, http.headers, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": HELLO}, say)
        with Client(spec) as client:
            say("signed in, %d tools" % len(client.tools()))
        return 0
    except (McpError, mcp_signin.SigninError) as exc:
        say(exc)
        return 1


def main(argv):
    usage = ("usage: mcp list | mcp tools <server> [<tool>] | mcp call <server> <tool> '<JSON arguments>' | "
             "mcp login <server>...")
    known = servers()
    if not argv or argv[0] not in ("list", "tools", "call", "login"):
        print(usage, file=sys.stderr)
        return 2
    if argv[0] == "list":
        status = reachable(known)
        for name, spec in known.items():
            print("%s  %s%s" % (name, describe(spec), "  -- " + status[name] if status[name] else ""))
        return 0
    if len(argv) < 2 or (argv[0] == "call" and len(argv) < 3):
        print(usage, file=sys.stderr)
        return 2
    name = argv[1]
    for asked in argv[1:] if argv[0] == "login" else [name]:
        if asked not in known:
            print("No MCP server is called %r; there are: %s." % (asked, ", ".join(known) or "none"), file=sys.stderr)
            return 2
    if argv[0] == "login":
        return max([login(n, known[n]) for n in argv[1:]])
    spec = known[name]
    try:
        if argv[0] == "call":
            text = sys.stdin.read() if len(argv) > 3 and argv[3] == "-" else (argv[3] if len(argv) > 3 else "{}")
            try:
                arguments = json.loads(text or "{}")
            except ValueError as exc:
                print("The arguments are not valid JSON (%s)." % exc, file=sys.stderr)
                return 2
            if not isinstance(arguments, dict):
                print("The arguments must be a JSON object, e.g. '{\"path\": \"README.md\"}'.", file=sys.stderr)
                return 2
        with Client(spec) as client:
            if argv[0] == "call":
                result = client.call(argv[2], arguments)
                print(result_text(result))
                return 1 if result.get("isError") else 0
            tools = client.tools()
            if len(argv) > 2:
                tool = next((t for t in tools if t["name"] == argv[2]), None)
                if tool is None:
                    print("%s has no tool %r; it has: %s." % (name, argv[2], ", ".join(t["name"] for t in tools)),
                          file=sys.stderr)
                    return 1
                print("%s\n%s\n\nInput schema:\n%s" % (tool["name"], str(tool.get("description") or "").strip(),
                                                      json.dumps(tool.get("inputSchema") or {}, ensure_ascii=False, indent=1)))
            else:
                for t in tools:
                    first = (str(t.get("description") or "").strip().splitlines() or [""])[0]
                    print("%s  %s" % (t["name"], first[:160]))
                if not tools:
                    print("%s offers no tools." % name)
    except (McpError, mcp_signin.SigninError) as exc:
        how = "; `mcp login %s` opens it in the person's browser and waits up to 10 minutes, so ask them first" % name
        print("%s: %s%s" % (name, exc, how if isinstance(exc, NeedsSignin) else ""), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
