#!/usr/bin/env python3
"""What the vendors share about a plan's usage limit and about costs: the reset time a message names, the wait for it,
a usage window as bb reads it, and a label's cost as text. Each vendor module detects its own limit, reads its own
plan's usage and prices its own requests. Run as `bitless usage`, it prints a vendor's plan usage."""
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

SLACK = timedelta(minutes=2)
UNKNOWN_RESET = timedelta(hours=1)
STALE_RESET = timedelta(hours=1)
STALE_RETRY = timedelta(minutes=5)
MAX_PAUSE = timedelta(days=8)
DEFAULT_WAIT = timedelta(0)
# Limit windows in a row without progress before a run gives up.
MAX_WINDOWS = 3
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
DURATION = re.compile(r"^(\d+(?:\.\d+)?)([smhd]?)$", re.I)
UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_wait(value):
    """A --max-limit-wait value as a timedelta, or None for no cap (bounded only by MAX_PAUSE)."""
    if value is None or isinstance(value, timedelta):
        return value
    text = str(value).strip().lower()
    if text in ("none", "inf", "unlimited"):
        return None
    m = DURATION.fullmatch(text)
    if not m:
        raise ValueError("invalid --max-limit-wait %r (use e.g. 0, 5h, 24h, none)" % (value,))
    return timedelta(seconds=float(m.group(1)) * UNITS[m.group(2)])


def can_wait(reset_at, max_wait, now=None):
    """Whether a usage-limit reset fits within max_wait (None means any wait up to MAX_PAUSE, 0 means never wait).
    Raw reset distance is compared before adding SLACK."""
    if max_wait == timedelta(0):
        return False
    now = now or datetime.now().astimezone()
    if reset_at is None:
        return max_wait is None or UNKNOWN_RESET <= max_wait
    left = STALE_RETRY if reset_at <= now else reset_at - now
    if left > MAX_PAUSE:
        return False
    return max_wait is None or left <= max_wait


def describe(name, reply, reset_at=None):
    """One-line user-facing limit error; carries an unambiguous offset timestamp when reset_at is known."""
    body = " ".join(str(reply or "").split())[:200]
    if reset_at:
        at = reset_at.astimezone()
        stamp = at.isoformat(sep=" ", timespec="seconds" if at.second else "minutes")
        head = "%s usage limit reached (resets %s)" % (name, stamp)
    else:
        head = "%s usage limit reached" % name
    return "%s: %s" % (head, body) if body else head


def named_reset(pattern, text, now=None):
    """The reset time a limit message names, or None. The vendor's pattern has the groups h, m and ap, and may have mon,
    day, year and tz."""
    now, m = now or datetime.now().astimezone(), pattern.search(text or "")
    if not m:
        return None
    at = m.groupdict()
    try:
        now = now.astimezone(ZoneInfo(at["tz"])) if at.get("tz") else now
        reset = now.replace(hour=int(at["h"]) % 12 + 12 * (at["ap"].lower() == "pm"), minute=int(at["m"] or 0),
                            second=0, microsecond=0)
        if at["mon"]:
            reset = reset.replace(year=int(at.get("year") or now.year), month=MONTHS.index(at["mon"]) + 1,
                                  day=int(at["day"]))
        if reset <= now and now - reset < STALE_RESET:
            return now + STALE_RETRY
        if reset <= now and not at.get("year"):
            reset = reset.replace(year=reset.year + 1) if at["mon"] else reset + timedelta(days=1)
    except (KeyError, ValueError):
        return None
    return reset


def wait(text, say=print, at=None):
    """Sleep until the reset the vendor read (an hour from now if it read none) plus slack; returns it."""
    now = datetime.now().astimezone()
    at = at or now + UNKNOWN_RESET
    at = min(at if at > now else now + STALE_RETRY, now + MAX_PAUSE)
    until = at + SLACK
    say("usage limit (%s); waiting until %s, not counted as an attempt"
        % (" ".join(str(text).split())[:120], until.strftime("%a %d %b %H:%M:%S %Z")))
    while (left := (until - datetime.now().astimezone()).total_seconds()) > 0:
        time.sleep(min(left, 60))
    return at


def window(minutes):
    """A usage window's length as its short name."""
    return "week" if minutes == 10080 else "%dh" % (minutes // 60) if minutes < 1440 else "%dd" % (minutes // 1440)


def bucket(minutes, used_percent, resets_at):
    """One usage window as a bucket of `agy usage --json`; resets_at is ISO 8601 with an offset, or None."""
    # bb takes a share left from 0 to 1 only, and usage can run past a window's cap.
    return {"name": window(minutes), "window": {300: "5h", 10080: "weekly"}.get(minutes, window(minutes)),
            "remaining_fraction": min(1, max(0, 1 - used_percent / 100)), "reset_time": resets_at}


def spent(prices, plan="", digits=2):
    """The requests' cost in USD and the plan's usage as text. A request without a price (None) leaves the cost out: a
    sum without it would read as the whole."""
    return ", ".join(([] if None in prices else ["$%.*f" % (digits, sum(prices))]) + ([plan] if plan else []))


def plan_cost(usage, sessions):
    """The cost line of a label whose vendor reports no cost itself, from that vendor's usage()."""
    # A session that ended before its first model call reports nothing.
    used = [s for s in sessions if usage(s)]
    if not used:
        return "no usage reported"
    _, text, totals = usage(used[-1], used[:-1], digits=4)
    return "%stokens in %d (cached %d) out %d" % ((text + ", " if text else "",) + totals)


if __name__ == "__main__":
    import argparse
    import importlib
    import json
    import os
    import sys
    import spawn
    ap = argparse.ArgumentParser(prog="bitless usage", description="A vendor's plan usage as `agy usage --json` prints "
                                 "it, from the vendor's own CLI and with no model call.")
    ap.add_argument("--vendor", choices=spawn.VENDORS, default=os.environ.get("FH_VENDOR"),
                    required="FH_VENDOR" not in os.environ)
    ap.add_argument("--json", action="store_true", help="the only output there is; bb passes it")
    # The vendor modules read it as they load.
    os.environ["FH_VENDOR"] = ap.parse_args().vendor
    vendor, failed = importlib.import_module("vendors." + os.environ["FH_VENDOR"]), None
    try:
        data = vendor.quota()
    except FileNotFoundError as exc:
        sys.exit("bitless usage: %s" % exc)
    except Exception as exc:
        data, failed = {}, "bitless usage: %s: %s" % (type(exc).__name__, exc)
    if not data.get("groups"):
        # bb's plugin looks for the words.
        login = vendor.signed_out()
        failed = "Please sign in to %s: %s" % (vendor.NAME, login) if login else failed
    if failed:
        sys.exit(failed)
    print(json.dumps({"status": "SUCCESS", "command": {"name": "usage", "data": data}}))
