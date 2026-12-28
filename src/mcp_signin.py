#!/usr/bin/env python3
"""Sign-ins to the MCP servers that ask for one by OAuth, for mcp_client.py. bitless keeps its own, one per server
address and shared by every vendor, in the login keychain under "bitless-mcp", or on Linux in a file of its own below
state.STATE that only this user can read.

login() goes by MCP's authorization spec: the server's 401 leads to its metadata, bitless registers itself there,
and the person signs in in their default browser, which brings the code back to a port of this machine.
"""
import base64
import contextlib
import ctypes
import fcntl
import hashlib
import http.client
import http.server
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from state import STATE, private  # noqa: E402

SERVICE = b"bitless-mcp"
AGENT = "fh-mcp/0.1"
WAIT_S = 600.0
FETCH_S = 30.0
NOT_FOUND = -25300
KEYCHAIN = sys.platform == "darwin"


class SigninError(Exception):
    pass


def account(url, headers):
    """The keychain item's name: the address without its query, which can hold a key, and a hash of all that tells one
    sign-in from another."""
    p = urllib.parse.urlsplit(url)
    seed = json.dumps([url, sorted(headers.items())])
    return "%s%s %s" % (p.netloc.rpartition("@")[2], p.path, hashlib.sha256(seed.encode()).hexdigest()[:12])


def _keychain():
    return ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")


def _find(sec, name):
    size, data, item = ctypes.c_uint32(), ctypes.c_void_p(), ctypes.c_void_p()
    status = sec.SecKeychainFindGenericPassword(None, len(SERVICE), SERVICE, len(name), name, ctypes.byref(size),
                                                ctypes.byref(data), ctypes.byref(item))
    if status == NOT_FOUND:
        return None, None
    if status:
        raise SigninError("the keychain refused to give the sign-in (%d)" % status)
    value = ctypes.string_at(data, size.value)
    sec.SecKeychainItemFreeContent(None, data)
    return value, item


def _file(acct):
    return os.path.join(STATE, "mcp-%s.json" % acct.rsplit(" ", 1)[-1])


def load(acct):
    try:
        if not KEYCHAIN:
            with open(_file(acct)) as f:
                return json.load(f)
        return json.loads(_find(_keychain(), acct.encode())[0] or "null")
    except FileNotFoundError:
        return None
    except ValueError:
        return None


def save(acct, saved):
    """None removes it. Not through `security`, which takes a secret as an argument other processes can see."""
    if not KEYCHAIN:
        path = _file(acct)
        private()
        if saved is None:
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)
            return
        # Whole or not at all: another process reads it at any time.
        fd, made = tempfile.mkstemp(prefix="mcp-", dir=STATE)
        with os.fdopen(fd, "w") as f:
            json.dump(saved, f)
        os.replace(made, path)
        return
    sec, name = _keychain(), acct.encode()
    item = _find(sec, name)[1]
    if saved is None:
        status = sec.SecKeychainItemDelete(item) if item else 0
    else:
        value = json.dumps(saved).encode()
        status = (sec.SecKeychainItemModifyAttributesAndData(item, None, len(value), value) if item else
                  sec.SecKeychainAddGenericPassword(None, len(SERVICE), SERVICE, len(name), name, len(value), value, None))
    if status:
        raise SigninError("the keychain refused to keep the sign-in (%d)" % status)


def fetch(url, form=None, body=None, headers=None):
    """(status, the JSON object or {}, the response's headers) of a GET, or of a POST of a form or a JSON body."""
    p = urllib.parse.urlsplit(url)
    if p.scheme != "https" and not (p.scheme == "http" and p.hostname in ("127.0.0.1", "localhost", "::1")):
        raise SigninError("its sign-in leads to an address that is not https")
    data, kind = None, None
    if form is not None:
        data, kind = urllib.parse.urlencode(form).encode(), "application/x-www-form-urlencoded"
    elif body is not None:
        data, kind = json.dumps(body).encode(), "application/json"
    req = urllib.request.Request(url, data=data, headers={"Accept": "application/json", "User-Agent": AGENT})
    for k, v in dict(headers or {}, **({"Content-Type": kind} if kind else {})).items():
        req.add_unredirected_header(k, v)
    try:
        try:
            resp = urllib.request.urlopen(req, timeout=FETCH_S)
        except urllib.error.HTTPError as exc:
            resp = exc
        with resp:
            try:
                parsed = json.loads(resp.read())
            except ValueError:
                parsed = {}
            return resp.status, parsed if isinstance(parsed, dict) else {}, resp.headers
    except (OSError, http.client.HTTPException) as exc:
        raise SigninError("could not reach %s (%s)" % (p.hostname, getattr(exc, "reason", exc)))


def _why(status, said):
    return "HTTP %d%s" % (status, "".join(": %s" % str(said[k])[:200] for k in ("error", "error_description", "message")
                                          if said.get(k)))


def _grant(at, form):
    """What the token endpoint gives for a code or a refresh token, as it is saved; `at` is a sign-in or one's start."""
    form, headers = dict(form), {}
    if at.get("resource"):
        form["resource"] = at["resource"]
    if at["method"] == "client_secret_basic":
        pair = ":".join(urllib.parse.quote(at[k], safe="") for k in ("client_id", "client_secret"))
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    else:
        form["client_id"] = at["client_id"]
        if at["method"] == "client_secret_post":
            form["client_secret"] = at["client_secret"]
    status, said, _ = fetch(at["token_endpoint"], form=form, headers=headers)
    if status != 200 or not said.get("access_token"):
        error = SigninError("the sign-in was not given a token (%s)" % _why(status, said))
        error.ended = said.get("error") == "invalid_grant"
        raise error
    life = said.get("expires_in")
    return dict(at, access_token=said["access_token"], refresh_token=said.get("refresh_token") or at.get("refresh_token"),
                expires_at=time.time() + float(life) if life else None)


def ended(saved):
    return bool(saved.get("expires_at")) and saved["expires_at"] < time.time() + 60


def renew(acct, stale):
    """The sign-in with a new access token in place of `stale`, or None when only the person can sign in again. One
    process at a time: a server that gives a new refresh token each time takes the old one for a stolen one."""
    os.makedirs(STATE, exist_ok=True)
    with open(os.path.join(STATE, "mcp-%s.lock" % acct.rsplit(" ", 1)[-1]), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = load(acct)
        if not saved or (saved["access_token"] != stale and not ended(saved)):
            return saved
        if saved.get("refresh_token"):
            try:
                saved = _grant(saved, {"grant_type": "refresh_token", "refresh_token": saved["refresh_token"]})
                save(acct, saved)
                return saved
            except SigninError as exc:
                if not getattr(exc, "ended", False):
                    raise
        save(acct, None)
        return None


def _first(urls):
    for url in dict.fromkeys(urls):
        status, said, _ = fetch(url)
        if status == 200 and said:
            return said
    return {}


def _discover(url, headers, hello):
    """(the authorization server's metadata, the resource to name, the scopes to ask for)"""
    status, _, answer = fetch(url, body=hello, headers=dict(headers, Accept="application/json, text/event-stream"))
    if status != 401:
        raise SigninError("it asks for no sign-in (HTTP %d)" % status)
    asked = dict(re.findall(r'(\w+)="?([^",\s]+(?: [^",=]+)*)"?', answer.get("WWW-Authenticate") or ""))
    p = urllib.parse.urlsplit(url)
    origin = "%s://%s" % (p.scheme, p.netloc)
    known = "/.well-known/oauth-protected-resource"
    about = _first([u for u in (asked.get("resource_metadata"), origin + known + p.path.rstrip("/"), origin + known) if u])
    resource = about.get("resource") or url
    if urllib.parse.urlsplit(resource)[:2] != p[:2]:
        raise SigninError("its metadata is for another server, %s" % resource)
    issuer = str((about.get("authorization_servers") or [origin])[0])
    q = urllib.parse.urlsplit(issuer)
    base, path = "%s://%s" % (q.scheme, q.netloc), q.path.rstrip("/")
    server = _first([base + "/.well-known/oauth-authorization-server" + path,
                     base + "/.well-known/openid-configuration" + path, base + path + "/.well-known/openid-configuration"])
    if str(server.get("issuer")).rstrip("/") != issuer.rstrip("/"):
        raise SigninError("no sign-in is described at %s" % issuer)
    if "S256" not in (server.get("code_challenge_methods_supported") or []):
        raise SigninError("its sign-in does not support PKCE")
    scopes = (asked.get("scope") or " ".join(about.get("scopes_supported") or [])).split()
    if scopes and "offline_access" in (server.get("scopes_supported") or []):
        scopes.append("offline_access")
    return server, resource, " ".join(dict.fromkeys(scopes))


def _register(server, redirect, scope):
    if not server.get("registration_endpoint"):
        raise SigninError("its sign-in takes only clients it knows")
    offered = server.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
    method = next((m for m in ("none", "client_secret_post", "client_secret_basic") if m in offered), "none")
    ask = {"client_name": "bitless", "redirect_uris": [redirect], "response_types": ["code"],
           "grant_types": ["authorization_code", "refresh_token"], "token_endpoint_auth_method": method}
    status, said, _ = fetch(server["registration_endpoint"], body=dict(ask, **({"scope": scope} if scope else {})))
    if status not in (200, 201) or not said.get("client_id"):
        raise SigninError("its sign-in did not take bitless as a client (%s)" % _why(status, said))
    method = said.get("token_endpoint_auth_method") or method
    return {"client_id": said["client_id"], "client_secret": said.get("client_secret"),
            "method": method if said.get("client_secret") else "none"}


def _listen(state):
    """(the server, the queue its one answer comes into); requests that do not carry our state are turned away."""
    answers = queue.Queue()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            p = urllib.parse.urlsplit(self.path)
            said = dict(urllib.parse.parse_qsl(p.query))
            ours = p.path == "/callback" and secrets.compare_digest(said.get("state", "").encode(), state.encode())
            text = b"You can close this tab: bitless goes on in your terminal or chat." if ours else b"Not found."
            self.send_response(200 if ours else 404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(text)))
            self.end_headers()
            self.wfile.write(text)
            if ours:
                answers.put(said)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, answers


def opener():
    """The program that opens an address in the default browser; None on a machine without a desktop."""
    if sys.platform == "darwin":
        return "/usr/bin/open"
    return shutil.which("xdg-open") if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY") else None


def open_browser(url):
    if opener():
        # Not waited for: xdg-open can stay until the browser is closed.
        subprocess.Popen([opener(), url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def login(url, headers, hello, say):
    """Signs in to the server at url and saves it; hello is a first message the server answers with its 401."""
    server, resource, scope = _discover(url, headers, hello)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    listener, answers = _listen(state)
    try:
        redirect = "http://127.0.0.1:%d/callback" % listener.server_address[1]
        client = _register(server, redirect, scope)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        ask = {"response_type": "code", "client_id": client["client_id"], "redirect_uri": redirect, "state": state,
               "code_challenge": challenge, "code_challenge_method": "S256", "resource": resource}
        ask.update({"scope": scope} if scope else {})
        page = str(server.get("authorization_endpoint"))
        if urllib.parse.urlsplit(page).scheme not in ("https", "http"):
            raise SigninError("its sign-in page is not a web address")
        page += ("&" if "?" in page else "?") + urllib.parse.urlencode(ask)
        say("opened its sign-in in the default browser and waiting; if no tab came up: %s" % page if opener() else
            "no browser here. On your own machine run `ssh -N -L {0}:127.0.0.1:{0} <this host>`, which brings the "
            "answer back, and open its sign-in there; waiting: {1}".format(listener.server_address[1], page))
        open_browser(page)
        try:
            said = answers.get(timeout=WAIT_S)
        except queue.Empty:
            raise SigninError("nobody signed in within %d minutes" % (WAIT_S / 60))
    finally:
        listener.shutdown()
        listener.server_close()
    if said.get("iss", None if server.get("authorization_response_iss_parameter_supported") else server["issuer"]) \
            != server["issuer"]:
        raise SigninError("the answer came from another sign-in than the one asked")
    if not said.get("code"):
        raise SigninError("the sign-in was refused (%s)" % (said.get("error_description") or said.get("error") or "no code"))
    at = dict(client, token_endpoint=server["token_endpoint"], resource=resource)
    save(account(url, headers), _grant(at, {"grant_type": "authorization_code", "code": said["code"],
                                            "redirect_uri": redirect, "code_verifier": verifier}))
