#!/usr/bin/env python3
"""The machine's load and memory, and the part of them that is a run's own processes.

A Watch lives in the shell daemon, which outlives the vendor's CLI: it knows a process of the run by the shell it came
from, also after that shell's child ended and the process hangs off launchd or init (`nohup CMD &`).
"""
import contextlib
import ctypes
import os
import re
import struct
import sys
import threading
import time

# A footer names the machine from here on; the model is interrupted from twice the cores.
BUSY, OVERLOAD = 1.5, float(os.environ.get("FH_OVERLOAD") or 2)
# The run's own part from which an overload is the run's: of all cores, and of the memory, by how short it is.
CPU_PART, MEMORY_PART, CRITICAL_PART = float(os.environ.get("FH_CPU_PART") or 0.25), 0.25, 0.125
# kern.memorystatus_vm_pressure_level: 1 is normal, 2 a warning, 4 critical.
SHORT, CRITICAL = 2, 4
# What stands for these two on Linux: the share of the memory still available, and the percentage of the last 10 seconds
# in which a process waited for memory (short) or all of them did (critical).
LEFT, WAITED = {SHORT: 0.1, CRITICAL: 0.05}, 10
# A processor share needs some time between two looks.
RATE_S = 1.0
GB = 1 << 30
ALL_PIDS, BSD_INFO, USAGE_V1 = 1, 3, 1
# From how many cores a bash of the run counts as one of its processes: for commands that end between two looks.
SHELL_CORES = 0.1
# struct proc_bsdinfo: status, pid, parent, the two names and the start time are used.
INFO = struct.Struct("=12I16s32s5Ii2Q")
# struct rusage_info_v1: a uuid, then user and system time, two of wakeups, page-ins, wired, resident, footprint, start
# and exit, and the user and system time of the children that ended.
USAGE = struct.Struct("=16s16Q")

LINUX = sys.platform == "linux"
try:
    LIB = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    _base = (ctypes.c_uint32 * 2)()
    LIB.mach_timebase_info(_base)
    # Processor time is counted in ticks, which are not nanoseconds on Apple silicon.
    TICK_S = _base[0] / _base[1] / 1e9
except (OSError, AttributeError):
    LIB = None


def sysctl(name, size):
    buffer, length = ctypes.create_string_buffer(size), ctypes.c_size_t(size)
    if LIB.sysctlbyname(name.encode(), buffer, ctypes.byref(length), None, ctypes.c_size_t(0)):
        raise OSError(ctypes.get_errno(), name)
    return buffer.raw[:length.value]


def number(name):
    return int.from_bytes(sysctl(name, 8), "little")


def fields(path):
    """The numbers of a file below /proc that has a name and its value, in kB, per line."""
    with open(path) as f:
        return {k: int(n) for k, n in re.findall(r"(?m)^(\w+):\s+(\d+)", f.read())}


def status(pid):
    """The name of a process and what /proc/PID/stat has after it: its state, its parent and so on."""
    with open("/proc/%s/stat" % pid, encoding="utf-8", errors="replace") as f:
        # The name can hold spaces and brackets.
        name, _, rest = f.read().partition("(")[2].rpartition(")")
    return name, rest.split()


def table():
    """Every process that this user may look at: pid to (parent, start time, name)."""
    if LINUX:
        found = {}
        for pid in filter(str.isdigit, os.listdir("/proc")):
            with contextlib.suppress(OSError):
                name, row = status(pid)
                # One that ended and was not waited for is none.
                if row[0] not in "ZX":
                    found[int(pid)] = int(row[1]), row[19], name
        return found
    pids = (ctypes.c_int * 20000)()
    count = LIB.proc_listpids(ALL_PIDS, 0, pids, ctypes.sizeof(pids)) // 4
    found, buffer = {}, ctypes.create_string_buffer(INFO.size)
    for pid in pids[:max(count, 0)]:
        if pid > 0 and LIB.proc_pidinfo(pid, BSD_INFO, ctypes.c_uint64(0), buffer, INFO.size) == INFO.size:
            row = INFO.unpack(buffer.raw)
            name = (row[13].split(b"\0")[0] or row[12].split(b"\0")[0]).decode("utf-8", "replace")
            found[pid] = row[4], (row[20], row[21]), name
    return found


def spent(pid):
    """A process's processor seconds, those of its ended children with them, and its memory. The footprint counts what is compressed or swapped out, which the
    resident size leaves out just when memory is short."""
    if LINUX:
        try:
            row, held = status(pid)[1], fields("/proc/%d/status" % pid)
        except OSError:
            return None
        return (sum(map(int, row[11:15])) / os.sysconf("SC_CLK_TCK"),
                (held.get("RssAnon", 0) + held.get("VmSwap", 0)) * 1024)
    buffer = ctypes.create_string_buffer(USAGE.size)
    if LIB.proc_pid_rusage(pid, USAGE_V1, buffer):
        return None
    row = USAGE.unpack(buffer.raw)
    return (row[1] + row[2] + row[11] + row[12]) * TICK_S, row[8]


def memory():
    """How short the machine's memory is, its size and the swap in use."""
    if LINUX:
        held, waited = fields("/proc/meminfo"), [0, 0]
        # A kernel can be without it.
        with contextlib.suppress(OSError), open("/proc/pressure/memory") as f:
            waited = [float(n) for n in re.findall(r"avg10=([\d.]+)", f.read())]
        left = held["MemAvailable"] / held["MemTotal"]
        short = [level for level, part in zip((SHORT, CRITICAL), waited) if left < LEFT[level] or part >= WAITED]
        return max(short, default=1), held["MemTotal"] * 1024, (held["SwapTotal"] - held["SwapFree"]) * 1024
    swap = struct.unpack("=QQQ", sysctl("vm.swapusage", 32)[:24])
    return number("kern.memorystatus_vm_pressure_level"), number("hw.memsize"), swap[2]


def session(pid):
    try:
        return os.getsid(pid)
    except OSError:
        return None


class Watch:
    def __init__(self):
        # The pids of the run's bashes, which do not count themselves, and of processes started for it elsewhere.
        self.shells, self.others = set(), ()
        # The run's processes as pid to start time, so that a reused pid is not one of them; the last look's processor
        # time and parent of each, when that was, and the shares it gave.
        self.known, self.before, self.at, self.shares = {}, {}, 0, {}
        self.lock = threading.Lock()

    def look(self):
        """The machine's state and the run's part in it; None when it cannot be told."""
        try:
            with self.lock:
                return self.state()
        except (OSError, ValueError, struct.error):
            return None

    def state(self):
        if not (LINUX or LIB):
            return None
        now, processes = time.time(), table()
        sessions = {p: session(p) for p in processes}
        # A bash that ended stays as long as something of its session does: until then its number is not given again.
        self.shells &= set(processes) | set(sessions.values())
        own = {p for p, start in self.known.items() if processes.get(p, (0, 0))[1] == start}
        own |= {p for p in processes if p in self.shells or p in self.others or sessions[p] in self.shells}
        children = {}
        for pid, (parent, _, _) in processes.items():
            children.setdefault(parent, []).append(pid)
        queue = list(own)
        while queue:
            fresh = [c for c in children.get(queue.pop(), ()) if c not in own]
            own.update(fresh)
            queue += fresh
        self.known = {p: processes[p][1] for p in own if p in processes}
        usage = {(p, start): got for p, start in self.known.items() for got in [spent(p)] if got}
        if now - self.at >= RATE_S:
            passed = now - self.at
            # What a child that ended had spent by the last look was counted then, and is its parent's now.
            moved = {}
            for k, (cpu, parent) in self.before.items():
                if k not in usage:
                    moved[parent] = moved.get(parent, 0) + cpu
            # One that is new since the last look began at zero.
            self.shares = {k: max(0, cpu - self.before.get(k, (0 if self.at else cpu,))[0] - moved.get(k[0], 0)) / passed
                           for k, (cpu, _) in usage.items()}
            self.before, self.at = {k: (cpu, processes[k[0]][0]) for k, (cpu, _) in usage.items()}, now
        pressure, whole, swap = memory()
        return {"load": os.getloadavg()[0], "cores": os.cpu_count(), "pressure": pressure, "memory": whole,
                "swap": swap,
                "own": [{"pid": k[0], "name": processes[k[0]][2], "memory": memory, "cpu": self.shares.get(k, 0)}
                        for k, (_, memory) in usage.items()
                        if k[0] not in self.shells or self.shares.get(k, 0) >= SHELL_CORES]}


def total(state):
    """The run's processes together: how many, their memory and the cores they keep busy."""
    own = state["own"]
    return len(own), sum(p["memory"] for p in own), sum(p["cpu"] for p in own)


def size(n):
    return "%.0f GB" % (n / GB) if n >= 10 * GB else "%.1f GB" % (n / GB)


def summary(state):
    count, memory, cpu = total(state)
    return "load %.0f on %d cores, %sswap %s, yours: %s" % (
        state["load"], state["cores"], "" if state["pressure"] < SHORT else "memory low, " if state["pressure"] < CRITICAL else
        "memory critical, ",
        size(state["swap"]), "%d process%s, %s, %.1f cores" % (count, "es" * (count > 1), size(memory), cpu)
        if count else "no processes")


def line(state):
    """The status line's part: nothing while the machine is fine."""
    if not state or state["load"] <= BUSY * state["cores"] and state["pressure"] < SHORT:
        return None
    return summary(state)


def causes(state):
    """What the run's own processes overload: "load", "memory", both or neither."""
    if not state:
        return set()
    _, memory, cpu = total(state)
    part = CRITICAL_PART if state["pressure"] >= CRITICAL else MEMORY_PART
    return ({"load"} if state["load"] > OVERLOAD * state["cores"] and cpu >= CPU_PART * state["cores"] else set()) | (
        {"memory"} if state["pressure"] >= SHORT and memory >= part * state["memory"] else set())


def eased(state):
    """What is over: a load that swings about the limit is one overload."""
    return ({"load"} if state["load"] <= BUSY * state["cores"] else set()) | (
        {"memory"} if state["pressure"] < SHORT else set())


def alert(state):
    """What the model is told when its own processes overload the machine."""
    kinds = {}
    for p in state["own"]:
        kinds.setdefault(p["name"], []).append(p)
    kinds = sorted(kinds.items(), key=lambda k: -sum(p["memory"] / state["memory"] + p["cpu"] / state["cores"]
                                                     for p in k[1]))
    rows = []
    for name, found in kinds[:3]:
        found.sort(key=lambda p: -p["memory"])
        pids = ", ".join(str(p["pid"]) for p in found[:8]) + (", …" if len(found) > 8 else "")
        rows.append("- %d x %s: %s, %.1f cores (pid %s)" % (len(found), name, size(sum(p["memory"] for p in found)),
                                                            sum(p["cpu"] for p in found), pids))
    return ("[bitless] Your processes are overloading this %s: %s.\n%s\nBring this down before you go on: end what you "
            "do not need, and run less at once. Nothing was stopped for you, and a command that was running goes on."
            % ("machine" if LINUX else "Mac", summary(state), "\n".join(rows)))
