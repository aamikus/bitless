#!/usr/bin/env python3
"""`bitless ask`: the answer of a vendor's own CLI to one prompt from stdin, without tools or a run of its own. The bb
plugin writes thread titles with it."""
import argparse
import importlib
import os
import sys
import tempfile

import spawn

ap = argparse.ArgumentParser(prog="bitless ask", description="Answers one prompt from stdin, without tools.")
ap.add_argument("--vendor", choices=spawn.VENDORS, default=os.environ.get("FH_VENDOR"),
                required="FH_VENDOR" not in os.environ)
ap.add_argument("--model", help="as in a run; a vendor may answer with a faster one")
a = ap.parse_args()
# The vendor modules read it as they load.
os.environ["FH_VENDOR"] = a.vendor
argv, env = importlib.import_module("vendors." + a.vendor).ask(sys.stdin.read().replace("\0", ""), a.model)
# No project's instructions or settings apply here.
os.chdir(tempfile.gettempdir())
os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
# In place of this process, so that ending it ends the CLI.
os.execvpe(argv[0], argv, env)
