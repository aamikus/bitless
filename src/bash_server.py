#!/usr/bin/env python3
"""Minimal stdio MCP server exposing one Freehand-style bash tool with a per-call footer."""
import contextlib
import importlib
import json
import os
import queue
import shutil
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ctx  # noqa: E402
import machine  # noqa: E402
import shelld  # noqa: E402

vendor = importlib.import_module("vendors." + os.environ["FH_VENDOR"])

# The wrapper's start, so minutes count across the restarts that each start a new server.
START = float(os.environ.get("FH_START") or time.time())
DEFAULT_TIMEOUT = 120
# How long a call waits for the wrapper to start a killed shell again.
SHELL_WAIT_S = 15
TRANSCRIPT = os.environ.get("FH_TRANSCRIPT")
# The label's sessions before this one: the cost and the token totals count them too.
EARLIER = [p for p in (os.environ.get("FH_EARLIER") or "").split(os.pathsep) if p]
SHELL_DIR = os.environ["FH_SHELL_DIR"]
# Shown in the status line; nothing stops the run when the context passes it.
LIMIT = int(os.environ.get("FH_LIMIT") or 0)
CTX = os.environ.get("FH_CTX") == "1"
VIEW_QUEUE = os.environ.get("FH_VIEW_QUEUE")
SESSION_COPY = os.environ.get("FH_SESSION_COPY")
# The ids of the calls that the CLI gave up on.
dropped = set()
# What handle() returns for a call that gets no reply.
HOLD = object()

TOOL = {
    "name": "bash",
    "description": (
        "Run a bash command in a persistent shell: cwd, variables and functions carry over between calls. "
        "Returns combined stdout+stderr and the exit code; the command is interrupted after timeout_s seconds "
        "(default %d). For a job that should keep running, start it detached and log to a file: "
        "nohup CMD > LOG 2>&1 &  then read LOG later." % DEFAULT_TIMEOUT
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "timeout_s": {"type": "integer", "description": "seconds before the command is killed"},
        },
        "required": ["command"],
        "additionalProperties": False,
    },
    **({"_meta": vendor.TOOL_META} if hasattr(vendor, "TOOL_META") else {}),
}
if os.environ.get("FH_DESCRIBE") == "1":
    # A client that shows the run names a step by it. It comes first, so that the model writes it before the command.
    TOOL["inputSchema"]["properties"] = {
        "description": {"type": "string", "description": "what the command did, as the user reads it afterwards: 3 to 8 plain "
                        "words in the past tense, such as 'Checked which tests fail' or 'Read the config'"},
        **TOOL["inputSchema"]["properties"]}
    TOOL["inputSchema"]["required"] = ["description", "command"]


def footer(seq, chars):
    """The status line: the shell's command number (the result id with ctx on), context, cost, minutes since start."""
    if seq is None:
        parts = ["[bitless]"]
    elif CTX:
        per_token = getattr(vendor, "CHARS_PER_TOKEN", ctx.CHARS_PER_TOKEN)
        parts = ["[bitless] r%d ~%s tok" % (seq, ctx.k(chars / per_token))]
    else:
        parts = ["[bitless] call %d" % seq]
    totals = vendor.usage(TRANSCRIPT, EARLIER)
    if totals:
        context, spent, _ = totals
        parts.append("context %s%s" % (ctx.k(context), " of " + ctx.k(LIMIT) if LIMIT else ""))
        if CTX and seq is not None:
            try:
                big = ctx.largest([r for r in ctx.live(TRANSCRIPT)
                                   if r["role"] == "tool_result" and r["tokens"] > 2000])
            except Exception:  # The footer must never break a tool call.
                big = "?"
            parts.append("over 2K: %s" % (big or "none"))
        parts += [spent] if spent else []
    try:
        overload = machine.line(shelld.request(SHELL_DIR, {"machine": True}, 2).get("machine"))
    except (OSError, ValueError):
        overload = None
    parts += [overload] if overload else []
    parts.append("%.1f min" % ((time.time() - START) / 60))
    return " | ".join(parts)


def run_bash(args, call, called):
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        return None, "bash: command must be a non-empty string; nothing was run"
    timeout = args.get("timeout_s", DEFAULT_TIMEOUT)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 1 <= timeout <= 86400:
        return None, "bash: timeout_s must be between 1 and 86400 seconds; the command was not run"
    until = time.time() + SHELL_WAIT_S
    while True:
        if call in dropped:
            return None, "bash: the call was dropped; the command was not run"
        try:
            reply = shelld.request(SHELL_DIR, {"command": command, "timeout": timeout, "called": called or time.time()})
            return reply["seq"], reply["output"] + "\n[%s]" % reply["status"]
        except (ConnectionRefusedError, FileNotFoundError) as exc:
            # No shell took the command, so it is safe to send again once the wrapper has started a new one.
            if time.time() > until:
                return None, "bash: the shell is gone and no new one came up (%s); the command was not run" % exc
            time.sleep(0.2)
        except (OSError, ValueError) as exc:
            return None, ("bash: no reply from the shell (%s); it may have been killed with the command half done, so check "
                          "before you run it again. bitless starts a killed shell again, in the workdir and with "
                          "variables reset." % exc)


def take_images():
    """Image blocks for the images `view` queued during this call; the queue is emptied."""
    if not VIEW_QUEUE or not os.path.exists(VIEW_QUEUE):
        return []
    lines = open(VIEW_QUEUE).read().splitlines()
    os.remove(VIEW_QUEUE)
    blocks = []
    for line in lines:
        mime, _, data = line.partition("\t")
        blocks.append({"type": "image", "data": data, "mimeType": mime})
    return blocks


def handle(request, called=None):
    method = request.get("method")
    params = request.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "fh", "version": "0.1"}}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call":
        if params.get("name") != "bash":
            return {"content": [{"type": "text", "text": "unknown tool"}], "isError": True}
        # Once a call is held back for a restart no command runs: the wrapper is stopping the vendor's CLI.
        if os.path.exists(ctx.PAUSED):
            return HOLD
        take_images()
        args = params.get("arguments") or {}
        if SESSION_COPY and os.path.exists(TRANSCRIPT):
            shutil.copyfile(TRANSCRIPT, SESSION_COPY + ".tmp")
            os.replace(SESSION_COPY + ".tmp", SESSION_COPY)
        seq, text = run_bash(args, request.get("id"), called)
        text += "\n" + footer(seq, len(text))
        images = take_images()
        if request.get("id") in dropped:
            # Nobody gets this result: its pictures would come with another one's, its restart in the middle of other work.
            images = []
            with contextlib.suppress(FileNotFoundError):
                os.remove(ctx.RESTART)
        if CTX and os.path.exists(ctx.RESTART):
            # The model gets this result as the end of the next session's first message, never from here.
            json.dump({"seq": seq or 0, "command": str(args.get("command")),
                       "result": ctx.flat([{"type": "text", "text": text}] + images)}, open(ctx.PAUSED + ".tmp", "w"))
            os.rename(ctx.PAUSED + ".tmp", ctx.PAUSED)
            return HOLD
        if images and hasattr(vendor, "hand_over"):
            text, images = text + vendor.hand_over(images, called or time.time(), lambda: request.get("id") in dropped), []
        return {"content": [{"type": "text", "text": text}] + images}
    if method == "ping":
        return {}
    return None


def main():
    # Read at once, so that a call made beside another counts its time from here, and one that is dropped is known.
    came = queue.Queue()

    def listen():
        for line in sys.stdin:
            try:
                request = json.loads(line)
            except ValueError:
                continue
            if not isinstance(request, dict):
                continue
            if request.get("method") == "notifications/cancelled":
                dropped.add((request.get("params") or {}).get("requestId"))
            came.put((request, time.time()))
        came.put((None, 0))
    threading.Thread(target=listen, daemon=True).start()
    for request, called in iter(came.get, (None, 0)):
        if "id" not in request or request["id"] in dropped:
            continue
        result = handle(request, called)
        if result is HOLD:
            continue
        if result is None:
            reply = {"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32601, "message": "method not found"}}
        else:
            reply = {"jsonrpc": "2.0", "id": request["id"], "result": result}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
