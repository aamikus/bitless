#!/usr/bin/env python3
"""The block the first message carries, as Freehand builds it (session.context_block): the person's own instructions,
the project's AGENTS.md chain, the skills (one line each, the model reads the file itself) and the MCP server names.

The person's own part comes from ~/.agents (AGENTS.md, skills/, mcp.json) and from the folders that the vendors' modules
name for every vendor; what is in both counts once. The project's part is AGENTS.md or CLAUDE.md per folder from the git
root down to the workdir, its .agents/skills and .claude/skills, and its MCP servers.

usage: context.py <workdir> [<profile>]         prints the block; <profile> replaces the person's folders
       context.py --folder <workdir>            prints as JSON what the workdir adds to it
"""
import json
import os
import pathlib
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mcp_client  # noqa: E402
import spawn  # noqa: E402

HOME = os.path.expanduser("~")
PROJECT_FILES = ("AGENTS.md", "CLAUDE.md")
PROJECT_SKILLS = (".claude/skills", ".agents/skills")
MAX_CHARS = 40000


def git_root(cwd):
    p = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return os.path.realpath(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None


def user_files(profile=None, own=True):
    """The person's instructions: the profile's, or ~/.agents/AGENTS.md and those of the vendors' folders, for which a
    vendor can name its `own` files instead."""
    if profile:
        found = spawn.shared("own_files", profile)
    else:
        found = (os.path.join(HOME, ".agents", "AGENTS.md"),) + (spawn.shared("own_files") if own is True else own)
    return [f for f in map(os.path.expanduser, found) if os.path.isfile(f)]


def project_files(cwd):
    """AGENTS.md (or CLAUDE.md) from the repository root down to cwd, outermost first."""
    cwd = os.path.realpath(cwd)
    root = git_root(cwd) or cwd
    dirs, d = [], cwd
    while True:
        dirs.append(d)
        if d == root or d == os.path.dirname(d):
            break
        d = os.path.dirname(d)
    found = []
    for d in reversed(dirs):
        for name in PROJECT_FILES:
            if os.path.isfile(os.path.join(d, name)):
                found.append(os.path.join(d, name))
                break
    return found


def front_matter(text):
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out, key = {}, None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if key and line[:1] in (" ", "\t"):
            out[key] = (out[key] + " " + line.strip()).strip()
            continue
        name, sep, value = line.partition(":")
        if not sep or not name.strip() or name.lstrip().startswith("#"):
            continue
        key, value = name.strip(), value.strip()
        out[key] = "" if value in (">", "|", ">-", "|-") else (
            value[1:-1] if value[:1] in ("'", '"') and value[-1:] == value[:1] and len(value) > 1 else value)
    return out


def read(path, chars=-1):
    """A file's text, or None for one that cannot be read: a shell profile's rules can hide it."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(chars)
    except OSError:
        return None


def skills(dirs):
    """{name: its row} of the skills in the folders, a later folder's replacing an earlier one's."""
    found = {}
    for root in dirs:
        if not os.path.isdir(root):
            continue
        for sub in sorted(os.listdir(root)):
            f = os.path.join(root, sub, "SKILL.md")
            text = read(f, 8000) if os.path.isfile(f) else None
            if text is None:
                continue
            meta = front_matter(text)
            if meta.get("disable-model-invocation", "").strip().lower() in ("true", "yes", "1"):
                continue
            name = meta.get("name") or sub
            found[name] = (name, " ".join(meta.get("description", "").split())[:500], f)
    return found


def instructions(files):
    """(path, where it leads, text with Claude Code's @path lines each replaced by the file it names) per file."""
    found = []
    for f in files:
        text = read(f)
        if text is None:
            continue
        lines = text.splitlines()
        for i, line in enumerate(lines):
            target = line.strip()[1:] if line.strip().startswith("@") and " " not in line.strip() else None
            path = target and os.path.join(os.path.dirname(f), os.path.expanduser(target))
            named = read(path) if path and os.path.isfile(path) else None
            lines[i] = line if named is None else named.strip()
        found.append((f, os.path.realpath(f), "\n".join(lines)))
    return found


def own_skills(cwd, profile):
    """The folders of the person's skills, the same on every vendor, a later one's skill replacing an earlier one's: the
    profile's, or `.agents/skills` of a folder that holds the project's repository and is in none itself, or the person's."""
    if profile:
        return spawn.shared("own_skills", profile)
    root = git_root(cwd) or os.path.realpath(cwd)
    for d in reversed(list(map(str, pathlib.Path(root).parents))):
        found = os.path.join(d, ".agents", "skills")
        if d.startswith(HOME + os.sep) and os.path.isdir(found) and not git_root(d):
            return (found,)
    return (os.path.join(HOME, ".agents", "skills"),) + spawn.shared("own_skills")


def of_folder(cwd):
    """All that comes from cwd: its instructions, its skills and the MCP servers that answer."""
    cwd = os.path.realpath(cwd)
    root = git_root(cwd) or cwd
    dirs = [os.path.join(base, d) for base in dict.fromkeys([root, cwd]) for d in PROJECT_SKILLS]
    names = [n for n, why in mcp_client.reachable(mcp_client.servers(cwd)).items() if why is None]
    return {"instructions": instructions(project_files(cwd)), "skills": skills(dirs), "servers": names}


def block(cwd, profile=None, folder=True, own=True, sent=None):
    """folder=False leaves out all that comes from cwd; a dict is that part as of_folder gave it to a process under the
    shell's profile. `own` names the person's instructions of a vendor that keeps them elsewhere; `sent` is the file that a
    vendor sends itself."""
    profile = profile and os.path.expanduser(profile)
    given = of_folder(cwd) if folder is True else folder or {"instructions": [], "skills": {}, "servers": []}
    parts, seen = [], set()
    for _, real, text in instructions([os.path.expanduser(sent)] if sent else []):
        seen.update((real, text.strip()))
    mine = user_files(profile, own)
    for tag, rows in (("user_instructions", instructions(mine)), ("project_instructions", given["instructions"])):
        for f, real, text in rows:
            # The person's file can be a symlink to, or a copy of, the repo's AGENTS.md.
            if real in seen or text.strip() in seen:
                continue
            seen.update((real, text.strip()))
            if len(text) > MAX_CHARS:
                text = text[:MAX_CHARS] + "\n…[truncated; full file: %s]" % f
            parts.append('<%s path="%s">\n%s\n</%s>' % (tag, f, text.strip(), tag))
    mine = own_skills(cwd, profile)
    listed, usual = dict(sorted(skills(mine).items())), ([d for d in mine if os.path.isdir(d)] or mine)[-1]
    # The project's skill replaces the person's of that name, unless both are one file.
    listed.update({n: s for n, s in given["skills"].items()
                   if n not in listed or os.path.realpath(s[2]) != os.path.realpath(listed[n][2])})
    if listed:
        rows = "\n".join("- %s: %s%s" % (name, what, "" if f == os.path.join(usual, name, "SKILL.md") else " (%s)" % f)
                         for name, what, f in listed.values())
        parts.append("<skills>\nThe person's instructions for particular kinds of task. When yours matches one, first "
                     "read %s, or the path in brackets after it.\n%s\n</skills>"
                     % (os.path.join(usual, "<name>", "SKILL.md"), rows))
    if given["servers"]:
        parts.append(mcp_client.note(given["servers"], "mcp"))
    return "<context>\n" + "\n".join(parts) + "\n</context>\n\n" if parts else ""


if __name__ == "__main__":
    if sys.argv[1:2] == ["--folder"]:
        json.dump(of_folder(sys.argv[2]), sys.stdout)
    else:
        sys.stdout.write(block(sys.argv[1] if len(sys.argv) > 1 else os.getcwd(),
                               sys.argv[2] if len(sys.argv) > 2 else None))
