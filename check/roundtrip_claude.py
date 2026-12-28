#!/usr/bin/env python3
"""The version check's own step for Claude Code: two messages into a working run, on the smallest model."""
import os

import ctx
import roundtrip

CHEAP = ("--model", "haiku")
READ_S = 5


def before(label, workdir, rep):
    label += "-messages"
    roundtrip.messages("claude", label, workdir, rep, *CHEAP)
    told = [e.get("capabilities") or [] for e in ctx.jsonl(os.path.join(roundtrip.RUNS, label, "out-0.jsonl"))
            if e.get("subtype") == "init"]
    if not told or "interrupt_send_now_v1" not in told[0]:
        rep["failures"].append("messages: Claude Code no longer offers to stop a turn only for a message it has not read "
                               "(interrupt_send_now_v1), so a message could stop the turn that answers it")
