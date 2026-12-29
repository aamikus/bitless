#!/usr/bin/env python3
"""The agent's context as a text file it can edit, and the message that starts the session continuing from it.

Model-facing:  ctx            write the live context to $CTX_DIR/context.jsonl, one message per line
               ctx restart    check the edited file, then ask for a pause when the current command returns
bitless-only:  ctx seed       after the pause: write the next session's first message and its rows to seed.json
Env: CTX_DIR = folder for the file, the flags and the seed; CTX_SESSION = the vendor's session file, only ever read
(default: the path in $CTX_DIR/session); FH_VENDOR = the vendor module that reads the session file as rows.
"""
import hashlib
import importlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
vendor = importlib.import_module("vendors." + os.environ["FH_VENDOR"])

CTX_DIR = os.environ.get("CTX_DIR", "")
FILE = os.path.join(CTX_DIR, "context.jsonl")
# The session and the row ids the file was written from, and the hash of what was written.
EXPORTED = os.path.join(CTX_DIR, "exported.json")
RESTART = os.path.join(CTX_DIR, "restart")
# The call the bash server held back for the restart: the shell's number for it, the command and its result.
PAUSED = os.path.join(CTX_DIR, "paused.json")
SEED = os.path.join(CTX_DIR, "seed.json")
# The part of a fork's conversation that its session file does not have: the one of the run it was made from.
BASE = os.path.join(CTX_DIR, "fork.jsonl")
POINTER = os.path.join(CTX_DIR, "session")
# The shell outlives a session, so its ctx finds the current one through the pointer.
SESSION = os.environ.get("CTX_SESSION") or (open(POINTER).read() if os.path.exists(POINTER) else "")
# In a sandboxed shell, which may not open the session file, the copy the bash server made when the command began.
SOURCE = os.environ.get("FH_SESSION_COPY") or SESSION
# Measured on Opus runs: commands about 2.7 characters a token, outputs about 2.3. A vendor module may name its own.
CHARS_PER_TOKEN = 2.5
ROLES = ("user", "assistant", "tool_result", "system")
# The status line's number is the shell's command number: r7 with ctx on, "call 7" without.
RID = re.compile(r"\[bitless\] (?:r|call )(\d+) ")
# Room in the next session's message for the paused command and its result, which its size check comes before.
PAUSED_BYTES = 10000
IMAGE_PATH = re.compile(r"attached (.+?) \(\d+x\d+|\[Image: source: ([^\]]+)\]")
SEED_NOTE = ("[bitless] The conversation was restarted from your edited context file (%s). %s your context follows "
             "as you left it, oldest first, one message per block: your own messages and commands (`$ ...`) and "
             "their results. Thinking was not carried over. Continue the task from where it stands; do not repeat "
             "finished work.")
SEED_END = "[bitless] end of your edited context."
BLOCK = {"assistant": "you", "tool_result": "result", "user": "user", "system": "framework"}


class CtxError(Exception):
    """A list of problems with the edited file, each one line for the model."""


def k(tokens):
    return "%.1fK" % (tokens / 1000.0) if tokens >= 1000 else "%d" % tokens


def tokens(text):
    # Asked for at each call: ctx.py run as a script is imported by the vendor module before that module is whole.
    return int(len(text) / getattr(vendor, "CHARS_PER_TOKEN", CHARS_PER_TOKEN)) + 1


def jsonl(path):
    """A file's complete JSON objects, one per line; none for a file that is not there."""
    out = []
    if path and os.path.exists(path):
        # As bytes: a CLI that was stopped, or is still writing, can leave half a character at the end.
        with open(path, "rb") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    return [e for e in out if isinstance(e, dict)]


def flat(content):
    """A message's blocks as text; an image becomes a note with the file `view` attached it from."""
    if isinstance(content, str):
        return content
    blocks = [b for b in content or [] if isinstance(b, dict)]
    text = "\n".join(b["text"] for b in blocks if isinstance(b.get("text"), str))
    images = sum(1 for b in blocks if "image" in str(b.get("type")))
    found = [m.groups() for m in IMAGE_PATH.finditer(text)]
    paths = [v for v, _ in found if v] or [s for _, s in found if s]
    notes = ["[image: %s]" % p for p in dict.fromkeys(paths)] if images else []
    return "\n".join([text] * bool(text) + (notes or ["[image]"] * images))


def whole(text):
    """The text without halves of emoji, which a CLI that cut a long text leaves and no file takes."""
    return text.encode("utf-8", "replace").decode()


def unused(rid, used):
    while rid in used:
        rid += "x"
    used.add(rid)
    return rid


def live(session, running=False, paused=None):
    """The session's live context as rows of id, role, tokens and content. A seeded session's first message is shown
    as the rows it was made from. The call still running and all after it stay out; with `running`, only the calls
    that have no result do, and neither does the `paused` command, the session's last call."""
    found = vendor.rows(session)
    last = max([n for n, r in enumerate(found) if r.get("calls")] or [-1])
    if paused is not None and last >= 0 and found[last]["calls"][-1][1] == paused:
        # A CLI stopped in the middle of the call may have written an error as its result.
        held = found[last]["calls"].pop()[0]
        found = [r for r in found if r.get("call") != held]
    done = {r.get("call") for r in found if r["role"] == "tool_result"}
    if last >= 0 and any(c not in done for c, _ in found[last]["calls"]):
        if running:
            found[last]["calls"] = [c for c in found[last]["calls"] if c[0] in done]
        else:
            found = found[:last]
    out = []
    if os.path.exists(SEED) and found and found[0]["role"] == "user":
        seed = json.load(open(SEED))
        if found[0]["content"].strip() == seed["text"].strip():
            out, found = seed["rows"], found[1:]
    used = {r["id"] for r in out}
    for r in found:
        content = r["content"] if "content" in r else "\n".join(
            [r["text"]] * bool(r["text"]) + ["$ " + c for _, c in r["calls"]])
        content = whole(content)
        if not content.strip():
            continue
        # A result keeps the number its status line shows.
        marks = RID.findall(content) if r["role"] == "tool_result" else []
        rid = unused("r" + marks[-1] if marks else r["id"], used)
        out.append({"id": rid, "role": r["role"], "tokens": tokens(content), "content": content})
    return out


def largest(rows):
    return ", ".join("%s %s" % (r["id"], k(r["tokens"])) for r in sorted(rows, key=lambda r: -r["tokens"])[:8])


def read_file(path):
    try:
        text = open(path, encoding="utf-8").read()
    except UnicodeDecodeError as err:
        raise CtxError(["%s is not UTF-8 text (%s)" % (path, err)])
    out, errors = [], []
    # Only a newline ends a row: a result may hold a separator that splitlines() would split at.
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as err:
            errors.append("line %d: not valid JSON (%s)" % (n, err))
            continue
        if not isinstance(row, dict):
            errors.append("line %d: not a JSON object" % n)
            continue
        out.append(dict(row, line=n))
    if errors:
        # The same rows written as one JSON array are read as that.
        try:
            whole = json.loads(text)
        except ValueError:
            whole = None
        if isinstance(whole, list) and all(isinstance(r, dict) for r in whole):
            return [dict(r, line=n) for n, r in enumerate(whole, 1)]
        raise CtxError(errors[:20])
    return out


def edits(paused=None):
    """The live rows, how many of them the file was written from, and the file's rows once they pass the checks."""
    if not os.path.exists(FILE) or not os.path.exists(EXPORTED):
        raise CtxError(["%s was not written by ctx; run ctx first" % FILE])
    was, rows, edited = json.load(open(EXPORTED)), live(SOURCE, True, paused), read_file(FILE)
    n = len(was["ids"])
    if was["session"] != os.path.realpath(SESSION) or [r["id"] for r in rows[:n]] != was["ids"]:
        raise CtxError(["the conversation changed since ctx wrote the file (a summary replaced part of it); delete "
                        "the file and run ctx again"])
    if not edited:
        raise CtxError(["the file holds no messages; keep at least the task"])
    errors, seen = [], set()
    for row in edited:
        rid, where = row.get("id"), "line %d" % row["line"]
        if row.get("role") not in ROLES:
            errors.append("%s: role must be user, assistant, tool_result or system" % where)
        if not isinstance(row.get("content"), str) or not row["content"].strip():
            errors.append("%s: content must be a non-empty string; remove the line to drop the message" % where)
        else:
            row["content"] = whole(row["content"])
        if rid in (None, ""):
            continue
        if rid not in was["ids"]:
            errors.append("%s: no exported message has id %r; a new message has no id" % (where, rid))
        elif rid in seen:
            errors.append("%s: id %s appears twice" % (where, rid))
        else:
            seen.add(rid)
    if errors:
        raise CtxError(errors[:20])
    return rows, n, edited


def summary(rows, n, edited):
    """Counts of the edits and the context estimate before and after, as text; None when the file has no edits."""
    old = {r["id"]: r for r in rows[:n]}
    kept = [r for r in edited if r.get("id")]
    changed = sum(1 for r in kept if (r["role"], r["content"]) != (old[r["id"]]["role"], old[r["id"]]["content"]))
    if not changed and [r.get("id") for r in edited] == list(old):
        return None
    before = sum(r["tokens"] for r in rows)
    after = before - sum(r["tokens"] for r in rows[:n]) + sum(tokens(r["content"]) for r in edited)
    return "%d changed, %d removed, %d added; context ~%s -> ~%s tokens" % (
        changed, n - len(kept), len(edited) - len(kept), k(before), k(after))


def seed_rows(rows, n, edited, paused):
    """The next session's rows: the edited ones, what the session added after the export, then the paused call."""
    used = {r["id"] for r in rows}
    out = [{"id": r.get("id") or unused("n%d" % len(used), used), "role": r["role"], "tokens": tokens(r["content"]),
            "content": r["content"]} for r in edited] + rows[n:]
    if paused:
        out += [{"id": unused("c%s" % paused["seq"], used), "role": "assistant", "content": "$ " + paused["command"]},
                {"id": unused("r%s" % paused["seq"], used), "role": "tool_result", "content": paused["result"]}]
        for r in out[-2:]:
            r["content"] = whole(r["content"])
            r["tokens"] = tokens(r["content"])
    return out


def render(rows, said):
    """The rows as one user message: the task first, so a vendor's own summary keeps it at the head."""
    first = bool(rows) and rows[0]["role"] == "user"
    parts = [rows[0]["content"]] * first + [SEED_NOTE % (said, "The task is above; the rest of" if first else "All of")]
    parts += ["--- %s %s ---\n%s" % (BLOCK[r["role"]], r["id"], r["content"]) for r in rows[first:]]
    return "\n\n".join(parts + [SEED_END])


def export():
    if os.path.exists(FILE) and os.path.exists(EXPORTED):
        if hashlib.sha1(open(FILE, "rb").read()).hexdigest() != json.load(open(EXPORTED)).get("sha1"):
            sys.exit("ctx: %s has edits that are not applied; ctx restart applies them, or delete the file to export "
                     "again" % FILE)
    rows = live(SOURCE)
    data = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode()
    tmp = FILE + ".tmp"
    open(tmp, "wb").write(data)
    json.dump({"session": os.path.realpath(SESSION), "ids": [r["id"] for r in rows],
               "sha1": hashlib.sha1(data).hexdigest()}, open(EXPORTED, "w"))
    os.replace(tmp, FILE)
    print("%s: %d messages, ~%s tokens; largest: %s" % (FILE, len(rows), k(sum(r["tokens"] for r in rows)),
                                                       largest(rows)))


def restart():
    try:
        rows, n, edited = edits()
        said = summary(rows, n, edited)
        if not said:
            raise CtxError(["%s has no edits" % FILE])
        size = len(render(seed_rows(rows, n, edited, None), said).encode())
        most = vendor.SEED_MAX and vendor.SEED_MAX - PAUSED_BYTES
        if most and size > most:
            raise CtxError(["the edited context is %dK bytes as text and one message holds %dK at most; remove or "
                            "shorten more" % (size // 1000, most // 1000)])
        # Looked up only now, as all this takes a moment.
        if os.path.exists(os.environ.get("FH_LEFT", "")):
            raise CtxError(["the call of this command has returned already; run ctx restart in a call of its own"])
    except CtxError as err:
        sys.exit("ctx: not restarting:\n" + "\n".join(err.args[0]))
    open(RESTART, "w").close()
    print("restart requested (%s): the run pauses when this command returns and continues in a new conversation "
          "that starts from the edited file" % said)


def seed():
    """bitless's side, the vendor's CLI being stopped: write the next session's first message; print a summary."""
    paused = json.load(open(PAUSED))
    try:
        rows, n, edited = edits(paused["command"])
        said = summary(rows, n, edited) or "no edits"
    except CtxError as err:
        # The file changed after its check: the session's own rows go in as they are.
        rows = edited = live(SESSION, True, paused["command"])
        n, said = len(rows), "your edits were not applied: " + "; ".join(err.args[0])
    out, whole = seed_rows(rows, n, edited, paused), said
    # A long paused command, or a session whose edits were refused, can be more than one message holds.
    while vendor.SEED_MAX and len(render(out, said).encode()) > vendor.SEED_MAX:
        big = max(out[1:], key=lambda r: len(r["content"]))
        part = len(big["content"]) // 4
        if part < 100:
            break
        big["content"] = big["content"][:part] + "\n[... cut to fit ...]\n" + big["content"][-part:]
        big["tokens"], said = tokens(big["content"]), whole + "; the largest messages were cut to fit"
    json.dump({"text": render(out, said), "rows": out}, open(SEED + ".tmp", "w"), ensure_ascii=False)
    os.replace(SEED + ".tmp", SEED)
    print(said)


def main():
    args = sys.argv[1:]
    if not CTX_DIR:
        sys.exit("ctx: not available in this run (--no-ctx)")
    if not SESSION or not os.path.exists(SOURCE):
        sys.exit("ctx: session file not found (%s)" % SESSION)
    if not args:
        export()
    elif args == ["restart"]:
        restart()
    elif args == ["seed"]:
        seed()
    else:
        sys.exit("usage: ctx | ctx restart")


if __name__ == "__main__":
    # The vendor module imports ctx by name, so the work runs in that copy and its errors are the ones caught.
    import ctx
    ctx.main()
