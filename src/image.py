#!/usr/bin/env python3
"""`image PROMPT --out FILE [--ref IMAGE]... [--vendor NAME]`: make a picture, or edit the ones given with --ref.

A vendor's own CLI makes it, on the person's sign-in, in a session of its own that has the image tool and nothing else.
A run uses its own vendor's where that has one, else that of the first other vendor whose CLI is installed.
"""
import argparse
import importlib
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import spawn  # noqa: E402
from view import NoTool, change, mime_of, size_of  # noqa: E402

KINDS = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg"}
# Between two tries of a busy image model.
WAITS_S = (10, 20)


def makers():
    """The vendors with an image tool whose CLI is installed."""
    return [v for v, m in zip(spawn.VENDORS, spawn.modules()) if hasattr(m, "image") and shutil.which(v)]


def maker(vendor):
    """The vendor that makes a run's pictures when the command names none, or None."""
    found = makers()
    return vendor if vendor in found else next(iter(found), None)


def kind_of(path):
    with open(path, "rb") as f:
        return (mime_of(f.read(16)) or "").replace("image/", "")


def copies(refs, folder):
    """The reference images as files of the call's own: a CLI may read them from outside the shell's sandbox."""
    made = []
    for i, ref in enumerate(refs):
        try:
            kind = kind_of(ref)
            if not kind:
                sys.exit("image: %s is not a png, jpeg, gif or webp image" % ref)
            made.append(os.path.join(folder, "ref-%d.%s" % (i + 1, kind)))
            shutil.copyfile(ref, made[-1])
        except OSError as exc:
            sys.exit("image: %s: %s" % (ref, exc.strerror))
    return made


def make(vendor, prompt, refs, folder):
    """The file the CLI saved."""
    (argv, env), busy = vendor.image(prompt, refs), getattr(vendor, "IMAGE_BUSY", None)
    for wait in WAITS_S + (None,):
        p = subprocess.run(argv, env=env, cwd=folder, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        path, said = vendor.image_result(p.stdout)
        if path:
            return path
        said = said or p.stderr.strip()[-600:] or "no picture and no reason, exit code %d" % p.returncode
        if not busy or busy not in said or wait is None:
            sys.exit("image: %s" % said)
        print("image: the image model is busy; trying again in %d s" % wait, file=sys.stderr, flush=True)
        time.sleep(wait)


def main(args):
    ap = argparse.ArgumentParser(prog="image", description="Makes a picture, or edits the ones given with --ref.")
    ap.add_argument("prompt")
    ap.add_argument("--out", required=True, metavar="FILE", help="where it goes: .png, .jpg or .jpeg")
    ap.add_argument("--ref", action="append", default=[], metavar="IMAGE", help="a picture to edit or go by; repeatable")
    ap.add_argument("--vendor", help="whose image tool; default: this run's vendor, if it has one")
    a = ap.parse_args(args)
    out = os.path.abspath(a.out)
    kind = KINDS.get(os.path.splitext(out)[1].lower())
    # Before the plan is spent on a picture that has nowhere to go.
    if not kind:
        ap.error("--out must end in .png, .jpg or .jpeg")
    if not os.access(os.path.dirname(out), os.W_OK):
        ap.error("--out: no folder %s to write in" % os.path.dirname(out))
    if os.environ.get("FH_SHELL_CLEAN"):
        sys.exit("image: not available under --sandbox, which allows no network")
    a.vendor = a.vendor or maker(os.environ.get("FH_VENDOR"))
    if a.vendor not in makers():
        sys.exit("image: %s" % ("%s has no image tool or is not installed" % a.vendor if a.vendor else
                                "no installed vendor has an image tool"))
    t0 = time.time()
    with tempfile.TemporaryDirectory(prefix="fh-image-") as folder:
        made = make(importlib.import_module("vendors." + a.vendor), a.prompt.replace("\0", ""), copies(a.ref, folder),
                    folder)
    if kind_of(made) == kind:
        shutil.copyfile(made, out)
    else:
        try:
            change(made, out, kind)
        except NoTool as exc:
            # The plan was spent on it.
            other = "%s.%s" % (out, kind_of(made))
            shutil.copyfile(made, other)
            sys.exit("image: the picture is %s; to convert it %s" % (other, exc))
    print("%s (%dx%d), made by %s in %d s; `view` it to see it" % (out, *size_of(out), a.vendor, time.time() - t0))


if __name__ == "__main__":
    main(sys.argv[1:])
