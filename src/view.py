#!/usr/bin/env python3
"""`view FILE...`: attach images (png, jpeg, gif, webp) to this bash call's result, so the model sees them.

Queues the images in $FH_VIEW_QUEUE; the MCP server adds them as image blocks after the command's text. The data goes
in, not the path: the server runs outside the shell's sandbox and would open files the shell may not. An image whose
long edge is over 1568 px is scaled down first (the API would scale it anyway; this keeps the session file small), with
sips, or on Linux with what change() finds. Where $FH_VIEW_QUEUE-fit names a format and a size, a larger image goes in
as parts of that format and size.
"""
import base64
import glob
import math
import os
import re
import shutil
import struct
import subprocess
import sys

MAX_EDGE = 1568
MAX_BYTES = 3_750_000
MAX_PARTS = 8
SRGB = "/System/Library/ColorSync/Profiles/sRGB Profile.icc"
SIPS = sys.platform == "darwin"
# What holds a whole picture between two steps: neither form is lossy.
WHOLE = "bmp" if SIPS else "png"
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


def change(path, out, fmt=None, edge=None, quality=None, crop=None, plain=False):
    """Write a picture to `out` as `fmt`, its long edge `edge`, or a band of it: `crop` is the band's height and width,
    its top and the picture's height. `plain` is in sRGB and without metadata. On Linux all lose that, and none gets
    larger."""
    if SIPS:
        flags = ["-m", SRGB] if plain else []
        if crop:
            # sips ignores an offset that lies exactly on an edge.
            at = min(max(crop[2], 0.001), crop[3] - crop[0] - 0.001)
            flags += ["-c", str(crop[0]), str(crop[1]), "--cropOffset", str(at), "0"]
        flags += ["-s", "format", fmt] if fmt else []
        flags += ["-s", "formatOptions", str(quality)] if quality else []
        flags += ["-Z", str(edge)] if edge else []
        p = subprocess.run(["sips", *flags, path, "--out", out], capture_output=True, text=True)
        if p.returncode or not os.path.exists(out):
            raise NoTool("sips has to read it (%s)" % p.stderr.strip()[-300:])
        return
    kind, said = mime_of(open(path, "rb").read(16))[len("image/"):], "nor are vips and ffmpeg"
    for tool in filter(shutil.which, ("magick", "convert", "vips", "ffmpeg")):
        # Through pipes: each of them reads some file names as patterns or options.
        with open(path, "rb") as given, open(out, "wb") as made:
            p = subprocess.run(command(tool, kind, fmt or kind, edge, quality, crop), stdin=given, stdout=made,
                               stderr=subprocess.PIPE)
        if not p.returncode and os.path.getsize(out):
            return
        os.remove(out)
        said = "%s: %s" % (tool, p.stderr.decode("utf-8", "replace").strip()[-300:])
    raise NoTool("needs ImageMagick, which is not installed or cannot do it (%s); its package is imagemagick" % said)


def command(tool, kind, fmt, edge, quality, crop):
    """What makes the change on Linux, from standard input to standard output."""
    tall, wide, top = crop[:3] if crop else (0, 0, 0)
    if tool == "vips":
        made = ".%s[strip%s]" % (fmt, ",Q=%d" % quality if quality else "")
        return (["vipsthumbnail", "stdin", "-s", "%dx%d>" % (edge, edge), "-o", made] if edge else
                ["vips", "crop", "stdin", made, "0", str(top), str(wide), str(tall)] if crop else
                ["vips", "autorot", "stdin", made])
    if tool == "ffmpeg":
        does = (["crop=%d:%d:0:%d" % (wide, tall, top)] if crop else []) + (
            ["scale='min(%d,iw)':'min(%d,ih)':force_original_aspect_ratio=decrease" % (edge, edge)] if edge else [])
        # A jpeg's quality is a divisor there, and at most this one.
        coder = {"jpeg": ["mjpeg", "-qmax", "69", "-q:v", str(min(69, 400 // (quality or 80)))], "webp": ["libwebp"]}
        return ["ffmpeg", "-v", "error", "-i", "pipe:0", "-vf", ",".join(does or ["null"]), "-map_metadata", "-1",
                "-frames:v", "1", "-c:v", *coder.get(fmt, [fmt]), "-f", "gif" if fmt == "gif" else "image2pipe",
                "pipe:1"]
    return ([tool, kind + ":-[0]", "-auto-orient", "-strip"]
            # Neither has transparency, and what is under it would show.
            + (["-background", "white", "-alpha", "remove"] if fmt in ("jpeg", "heic") else [])
            + (["-crop", "%dx%d+0+%d" % (wide, tall, top), "+repage"] if crop else [])
            + (["-resize", "%dx%d>" % (edge, edge)] if edge else [])
            + (["-quality", str(quality)] if quality else []) + [fmt + ":-"])


def writable(path, fmt, stem):
    """The format, or jpeg where nothing here writes it: heic takes a package of its own on Linux."""
    try:
        if not SIPS and fmt == "heic":
            change(path, stem + ".heic", fmt, 64)
    except NoTool:
        return "jpeg"
    return fmt


def parts(path, fmt, most, stem):
    """The image as files of at most `most` bytes: whole where a fair quality allows it, else as bands from top to
    bottom, and only then at a lower quality and a smaller size."""
    n = 1
    for edge in (MAX_EDGE, 1000, 500):
        for quality in (25, 10, 5):
            while True:
                files = bands(path, n, edge, fmt, quality, stem)
                over = max(map(os.path.getsize, files)) / most
                if over <= 1:
                    return files
                if n == MAX_PARTS:
                    break
                n = min(MAX_PARTS, max(n + 1, math.ceil(n * over)))
    return files


def bands(path, n, edge, fmt, quality, stem):
    whole = stem + "." + WHOLE
    w, h = size_of(path)
    # Only when larger: sips would scale a small one up. Through BMP, which holds no metadata: sips copies it into every
    # part, and it alone can be over the limit.
    change(path, whole, WHOLE, edge if max(w, h) > edge else None, plain=True)
    w, h = size_of(whole)
    n = min(n, h)
    files = []
    for i in range(n):
        top, end = h * i // n, h * (i + 1) // n
        files.append("%s-%d.%s" % (stem, i, fmt))
        change(whole, files[-1], fmt, quality=quality, crop=(end - top, w, top, h) if n > 1 else None)
    return files


def main(paths):
    q = os.environ.get("FH_VIEW_QUEUE")
    if not q:
        sys.exit("view: not inside a run (FH_VIEW_QUEUE is not set)")
    if not paths:
        sys.exit("usage: view FILE...")
    fmt, most = open(q + "-fit").read().split() if os.path.exists(q + "-fit") else (None, 0)
    out = []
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
        if fmt and os.path.getsize(path) > int(most):
            stem = os.path.join(os.path.dirname(q), "view-%d-%d" % (os.getpid(), i))
            kind = writable(path, fmt, stem)
            files = parts(path, kind, int(most), stem)
            out += [(f, "image/" + kind) for f in files]
            print("attached %s (%dx%d%s)" % (path, *wh, ", in %d parts from top to bottom" % len(files)
                                             if len(files) > 1 else ""))
            continue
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
            note = "%s (%dx%d, scaled to fit %d px)" % (path, wh[0], wh[1], MAX_EDGE)
            path = small
        else:
            note = "%s (%dx%d)" % (path, wh[0], wh[1])
        out.append((path, mime))
        print("attached " + note)
    with open(q, "a") as f:
        for path, mime in out:
            f.write("%s\t%s\n" % (mime, base64.b64encode(open(path, "rb").read()).decode("ascii")))
    for made in glob.glob(os.path.join(glob.escape(os.path.dirname(q)), "view-%d-*" % os.getpid())):
        os.remove(made)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except NoTool as exc:
        sys.exit("view: the picture is too large, and to scale or convert it %s" % exc)
