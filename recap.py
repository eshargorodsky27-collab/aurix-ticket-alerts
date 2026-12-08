#!/usr/bin/env python3
"""Weekly best-deals recap: asks the Aurix bot to post this week's top deals to #wins.
The bot keeps a log of every deal the feeds post (see /notify in stock_worker.js).
Usage: python3 recap.py [--dry-run]"""
import json
import sys

from apify_util import worker_call

res = worker_call("/recap", {"dry": "--dry-run" in sys.argv})
print(json.dumps(res, indent=2)[:3000] if res else "[warn] no response from the bot")
if res and not res.get("ok") and not res.get("preview") and res.get("note") is None:
    sys.exit(1)
