#!/usr/bin/env python3
"""`bitless models`: the models a vendor's own CLI offers now, one per line as `--model` takes it, with its name."""
import argparse
import importlib
import os

import spawn

ap = argparse.ArgumentParser(prog="bitless models", description="The models a vendor's own CLI offers now.")
ap.add_argument("--vendor", choices=spawn.VENDORS, default=os.environ.get("FH_VENDOR"), required="FH_VENDOR" not in os.environ)
# The vendor modules read it as they load.
os.environ["FH_VENDOR"] = ap.parse_args().vendor
found = importlib.import_module("vendors." + os.environ["FH_VENDOR"]).choices()
for model, name in found["models"]:
    if model:
        print("%s\t%s%s" % (model, name, " (default)" if model == found["model"] else ""))
if found["efforts"]:
    print("--effort: %s" % ", ".join(found["efforts"]))
