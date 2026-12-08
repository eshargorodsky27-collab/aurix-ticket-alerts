#!/usr/bin/env python3
"""Post the personal-filter panel (buttons) in a channel as the Aurix bot.
Usage: python3 panel.py flights|amazon|clearance|local-flips|all"""
import sys

from apify_util import worker_call

which = sys.argv[1] if len(sys.argv) > 1 else "all"
for feed in (["flights", "amazon", "clearance"] if which == "all" else [which]):
    if feed == "local-flips":
        print(feed, worker_call("/lf-panel", {"pin": True}))
    else:
        print(feed, worker_call("/pf-panel", {"feed": feed}))
