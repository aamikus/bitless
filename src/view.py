#!/usr/bin/env python3
"""`view FILE...`: attach images (png, jpeg, gif, webp) to this bash call's result, so the model sees them.

Queues the images in $FH_VIEW_QUEUE; the MCP server adds them as image blocks after the command's text. The data goes
in, not the path: the server runs outside the shell's sandbox and would open files the shell may not. An image whose
long edge is over 1568 px is scaled down first (the API would scale it anyway; this keeps the session file small), with
sips, or on Linux with what change() finds.
"""
import base64
import glob
import os
import re
import shutil
import struct
import subprocess
import sys

MAX_EDGE = 1568
MAX_BYTES = 3_750_000
SIPS = sys.platform == "darwin"
MIME = {b"\x89PNG": "image/png", b"\xff\xd8\xff": "image/jpeg", b"GIF8": "image/gif", b"RIFF": "image/webp"}


def mime_of(head):
    return next((m for sig, m in MIME.items() if head.startswith(sig) and (sig != b"RIFF" or head[8:12] == b"WEBP")),
                None)


def size_of(path):
    if not SIPS:
        try:
            return size_in(open(path, "rb").read())
        except (struct.error, IndexError):
            return None
    p = subprocess.run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", path], capture_output=True, text=True)
    # Of a damaged picture it says <nil>.
    vals = [int(v) for v in re.findall(r"pixel\w+: (\d+)", p.stdout)]
    return tuple(vals) if len(vals) == 2 else None


def size_in(data):
    """The width and height that a png, gif, webp or jpeg names itself, so that no program is needed to look."""
    if data.startswith(b"\x89PNG"):
        return struct.unpack_from(">II", data, 16)
    if data.startswith(b"GIF8"):
        return struct.unpack_from("<HH", data, 6)
    if data[12:16] == b"VP8X":
        return tuple(1 + int.from_bytes(data[i:i + 3], "little") for i in (24, 27))
    if data[12:16] == b"VP8L":
        bits = struct.unpack_from("<I", data, 21)[0]
        return 1 + (bits & 0x3fff), 1 + (bits >> 14 & 0x3fff)
    if data[12:16] == b"VP8 ":
        return tuple(n & 0x3fff for n in struct.unpack_from("<HH", data, 26))
    at = 2
    while data[at] == 0xff:
        # A start of frame; the other three in its range are tables.
        if 0xc0 <= data[at + 1] <= 0xcf and data[at + 1] not in (0xc4, 0xc8, 0xcc):
            return struct.unpack_from(">HH", data, at + 5)[::-1]
        # Before a marker there can be any number of 0xff.
        at += 1 if data[at + 1] == 0xff else 2 + struct.unpack_from(">H", data, at + 2)[0]
    return None


class NoTool(Exception):
    pass


def change(path, out, fmt=None, edge=None):
    """Write a picture to `out` as `fmt`, its long edge `edge`. On Linux it loses its metadata and never gets larger."""
    if SIPS:
        flags = (["-s", "format", fmt] if fmt else []) + (["-Z", str(edge)] if edge else [])
        p = subprocess.run(["sips", *flags, path, "--out", out], capture_output=True, text=True)
        if p.returncode or not os.path.exists(out):
            raise NoTool("sips has to read it (%s)" % p.stderr.strip()[-300:])
        return
    kind, said = mime_of(open(path, "rb").read(16))[len("image/"):], "nor are vips and ffmpeg"
    for tool in filter(shutil.which, ("magick", "convert", "vips", "ffmpeg")):
        # Through pipes: each of them reads some file names as patterns or options.
        with open(path, "rb") as given, open(out, "wb") as made:
            p = subprocess.run(command(tool, kind, fmt or kind, edge), stdin=given, stdout=made, stderr=subprocess.PIPE)
        if not p.returncode and os.path.getsize(out):
            return
        os.remove(out)
        said = "%s: %s" % (tool, p.stderr.decode("utf-8", "replace").strip()[-300:])
    raise NoTool("needs ImageMagick, which is not installed or cannot do it (%s); its package is imagemagick" % said)


def command(tool, kind, fmt, edge):
    """What makes the change on Linux, from standard input to standard output."""
    if tool == "vips":
        made = ".%s[strip]" % fmt
        return (["vipsthumbnail", "stdin", "-s", "%dx%d>" % (edge, edge), "-o", made] if edge else
                ["vips", "autorot", "stdin", made])
    if tool == "ffmpeg":
        size = "scale='min(%d,iw)':'min(%d,ih)':force_original_aspect_ratio=decrease" % (edge, edge) if edge else "null"
        # A jpeg's quality is a divisor there.
        coder = {"jpeg": ["mjpeg", "-q:v", "5"], "webp": ["libwebp"]}
        return ["ffmpeg", "-v", "error", "-i", "pipe:0", "-vf", size, "-map_metadata", "-1", "-frames:v", "1",
                "-c:v", *coder.get(fmt, [fmt]), "-f", "gif" if fmt == "gif" else "image2pipe", "pipe:1"]
    return ([tool, kind + ":-[0]", "-auto-orient", "-strip"]
            # A jpeg has no transparency, and what is under it would show.
            + (["-background", "white", "-alpha", "remove"] if fmt == "jpeg" else [])
            + (["-resize", "%dx%d>" % (edge, edge)] if edge else []) + [fmt + ":-"])


def main(paths):
    q = os.environ.get("FH_VIEW_QUEUE")
    if not q:
        sys.exit("view: not inside a run (FH_VIEW_QUEUE is not set)")
    if not paths:
        sys.exit("usage: view FILE...")
    out, notes = [], []
    for i, path in enumerate(paths):
        path = os.path.abspath(path)
        try:
            head = open(path, "rb").read(16)
        except OSError as exc:
            sys.exit("view: %s: %s" % (path, exc.strerror))
        mime = mime_of(head)
        if not mime:
            sys.exit("view: %s is not a png, jpeg, gif or webp image" % path)
        wh = size_of(path)
        if not wh:
            sys.exit("view: %s is damaged: it does not say its size" % path)
        if max(wh) > MAX_EDGE or os.path.getsize(path) > MAX_BYTES:
            small = os.path.join(os.path.dirname(q), "view-%d-%d-%s" % (os.getpid(), i, os.path.basename(path)))
            # sips reads webp but does not write it.
            to = "png" if SIPS and mime == "image/webp" else None
            change(path, small, to, edge=MAX_EDGE)
            mime = "image/png" if to else mime
            if mime == "image/png" and os.path.getsize(small) > MAX_BYTES:
                small2 = os.path.splitext(small)[0] + ".jpg"
                change(small, small2, "jpeg")
                small, mime = small2, "image/jpeg"
            told = "%s (%dx%d, scaled to fit %d px)" % (path, wh[0], wh[1], MAX_EDGE)
            path = small
        else:
            told = "%s (%dx%d)" % (path, wh[0], wh[1])
        out.append((path, mime))
        notes.append("attached " + told)
    lines = ["%s\t%s\n" % (mime, base64.b64encode(open(path, "rb").read()).decode("ascii")) for path, mime in out]
    # Looked up only now, as all this takes a moment.
    late = os.path.exists(os.environ.get("FH_LEFT", ""))
    if not late:
        with open(q, "a") as f:
            f.write("".join(lines))
    for made in glob.glob(os.path.join(glob.escape(os.path.dirname(q)), "view-%d-*" % os.getpid())):
        os.remove(made)
    if late:
        sys.exit("view: nothing was attached: the call of this command has returned already. Run view in a call of its own")
    print("\n".join(notes))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except NoTool as exc:
        sys.exit("view: the picture is too large, and to scale or convert it %s" % exc)
