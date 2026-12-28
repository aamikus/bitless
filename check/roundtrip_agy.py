#!/usr/bin/env python3
"""The version check's own steps for the Antigravity CLI, four short jobs on the person's Google plan: run A, with agy
set to compact early, makes three calls to the bash tool, the last one writing a file, with agy's own compaction in
between and the run carrying on after it; run B resumes the conversation under another label for one more call; run C
looks at two pictures; the last one is sent messages while it works."""
import json
import os
import secrets
import struct
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = os.path.join(ROOT, "src")
sys.path[:0] = [HERE, SRC]
# The vendor module's ctx picks its reader by this name.
os.environ.setdefault("FH_VENDOR", "agy")
import ctx  # noqa: E402
import roundtrip  # noqa: E402
from roundtrip import Fail, failed  # noqa: E402
from vendors import agy  # noqa: E402
CHEAP = ("--no-context", "--model", "gemini-4-hydrogen-low")
# agy is stopped and started again for a message.
READ_S = 10
# Two results of the task pass this, so agy compacts before the third call.
COMPACT_AT = 8000
TASK = ("Run `echo %s; seq 1 2000` with bash exactly as written. Then run `seq 2001 4000` with bash exactly as "
        "written, as a separate call. Then run `echo %s > made.txt` with bash exactly as written, as a separate call. "
        "Then reply with the single word: ok")
AGAIN = "Run `cat again.txt` with bash exactly as written, then reply with exactly what it printed."
COLORS = {"red": (225, 30, 30), "green": (30, 160, 50), "blue": (30, 60, 220), "yellow": (245, 220, 30)}
LOOK = ("Run `view full.png large.png` with bash exactly as written, then reply with the color of each picture in that "
        "order, two words out of: red, green, blue, yellow. If a picture does not reach you, reply: none")
# Without the tool the model has nothing to call, and a managed account can be the reason.
NO_TOOL = ("; if the bash tool never ran, the account may block MCP servers: a Gemini Enterprise seat's admin controls "
           "can, a personal Google login does not")


def wrapper(label, workdir, *args):
    return roundtrip.wrapper("agy", label, workdir, *CHEAP, *args,
                             AGY_CLI_AUTO_COMPACT_OVERRIDE=str(COMPACT_AT))


def picture(path, color, size):
    """A PNG of one color, filled up to the size with a chunk that no reader shows."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    w, h = 320, 240
    head = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
    rest = chunk(b"IDAT", zlib.compress((b"\0" + bytes(COLORS[color]) * w) * h)) + chunk(b"IEND", b"")
    fill = b"Comment\0".ljust(size - len(head) - len(rest) - 12, b"x")
    open(path, "wb").write(head + chunk(b"tEXt", fill) + rest)


def before(label, workdir, rep):
    fail, line = rep["failures"].append, rep["lines"].append
    first, word, again = ("%s-%s" % (k, secrets.token_hex(3)) for k in ("ALPHA", "WORD", "AGAIN"))
    a = wrapper(label + "-a", workdir, "--no-ctx", TASK % (first, word))
    rep["usage"].append(a["cost"])
    made = os.path.join(workdir, "made.txt")
    wrote = open(made).read().strip() if os.path.exists(made) else None
    transcript = agy.session_path(workdir, a["sid"])
    why = failed("run A", a)
    if why or wrote != word:
        raise Fail((why or "run A: the bash tool did not write made.txt (%r)" % wrote) + (NO_TOOL if not wrote else ""))
    if not transcript:
        raise Fail("run A: no transcript for conversation %r under ~/.gemini/antigravity-cli/brain" % a["sid"])
    steps = ctx.jsonl(transcript)
    kinds = [s.get("type") for s in steps]
    results = [json.dumps(s, ensure_ascii=False) for s in steps if "[bitless] call " in json.dumps(s)]
    calls = [s["input_tokens"] + (s.get("cache_read_tokens") or 0) for s in agy.calls(transcript)]
    if "CHECKPOINT" not in kinds or "PLANNER_RESPONSE" not in kinds[kinds.index("CHECKPOINT"):]:
        fail("run A: agy did not compact past %d and carry on (steps %s, contexts %s)"
             % (COMPACT_AT, kinds, calls))
    if len(results) < 3 or any("<truncated" in r for r in results):
        fail("run A: %d results carry the status line, or agy cut one that the cap should have kept under %d bytes"
             % (len(results), agy.RESULT_BYTES))
    if not any("| context " in r for r in results):
        fail("run A: no status line shows the context size, so the transcript is not readable while agy runs")
    if "ok" not in str(a["results"][-1]["reply"]).lower():
        fail("run A: the reply is not the word asked for: %r" % str(a["results"][-1]["reply"])[:200])
    line("run A: %d steps, contexts sent %s, compaction past %d" % (len(steps), calls, COMPACT_AT))
    if not roundtrip.shell_stopped(a["run_dir"]):
        fail("run A: the shell daemon is still running after the wrapper exited")

    open(os.path.join(workdir, "again.txt"), "w").write(again + "\n")
    b = wrapper(label + "-b", workdir, "--no-ctx", "--vendor-session", a["sid"], AGAIN)
    # The resumed conversation's totals hold run A's.
    rep["usage"] = [b["cost"]]
    why = failed("run B", b)
    if why:
        fail(why)
    elif again not in str(b["results"][-1]["reply"]) or b["results"][-1]["session"] != a["sid"]:
        fail("run B: the resumed conversation did not run the call (conversation %s of %s): %r"
             % (b["results"][-1]["session"], a["sid"], str(b["results"][-1]["reply"])[:200]))
    line("run B: resumed %s" % a["sid"])

    # One as large as view sends untouched, one it has to fit.
    colors = secrets.SystemRandom().sample(sorted(COLORS), 2)
    picture(os.path.join(workdir, "full.png"), colors[0], agy.PICTURE_BYTES)
    picture(os.path.join(workdir, "large.png"), colors[1], 5 * agy.PICTURE_BYTES)
    c = wrapper(label + "-c", workdir, "--no-ctx", LOOK)
    rep["usage"].append(c["cost"])
    why = failed("run C", c)
    said = str(c["results"][-1]["reply"]) if c["results"] else ""
    if why or [w for w in said.lower().replace(",", " ").split() if w in COLORS] != colors:
        fail(why or "run C: the model did not see pictures of %s and %s that view sent it, so agy may show less than "
             "%d bytes of one now: %r" % (*colors, agy.PICTURE_BYTES, said[:200]))
    line("run C: saw %s" % " and ".join(colors))
    roundtrip.messages("agy", label + "-messages", workdir, rep, *CHEAP)
