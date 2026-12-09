#!/usr/bin/env python3
"""Post the guides in guides.json into #guides as the Aurix bot (once each).
Usage: python3 post_guides.py <channel_id> [--repost]"""
import sys
import time

from apify_util import load_json, save_json, worker_call

channel = sys.argv[1]
repost = "--repost" in sys.argv
guides = load_json("guides.json", {}).get("guides", [])
state = load_json("guides_state.json", {"posted": []})
for g in [x for x in guides if not x.get("hidden")]:
    if g["key"] in state["posted"] and not repost:
        print("skip", g["key"])
        continue
    res = worker_call("/post", {"channel": channel, "embeds": [{"title": g["title"], "description": g["description"][:4096],
                                                                "color": g.get("color", 5793266)}]})
    print(g["key"], res)
    if res and res.get("ok") and g["key"] not in state["posted"]:
        state["posted"].append(g["key"])
    time.sleep(1.5)
save_json("guides_state.json", state)
