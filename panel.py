#!/usr/bin/env python3
"""Post Aurix bot panels.
  python3 panel.py settings <channel_id>   the main #settings panel
  python3 panel.py pointers <settings_id>  a short 'set your filters in #settings' note in each deal channel
  python3 panel.py flights|amazon|clearance|local-flips   old per-channel panels"""
import sys
import time

from apify_util import worker_call

which = sys.argv[1] if len(sys.argv) > 1 else "settings"
arg = sys.argv[2] if len(sys.argv) > 2 else ""
CHANNELS = {  # deal channels that get the pointer note
    "local-flips": "1579698597325180928", "clearance": "1579572954281414666", "flight-deals": "1579576420512833626",
    "amazon-deals": "1579582722035290112", "pokemon-tcg": "1579582610253021276", "gpu-deals": "1579582660232224838",
    "sneaker-drops": "1579582678913655036", "restocks": "1579573014003978293", "price-errors": "1579211545823543489",
}
INTRO = {
    "local-flips": "Facebook Marketplace listings priced under what the same item sold for on eBay.",
    "clearance": "Home Depot + Target clearance at stores near members (penny items, hidden clearance, final markdowns).",
    "flight-deals": "Cheap flights and error fares.",
    "amazon-deals": "Amazon deals and Lightning-style discounts.",
    "pokemon-tcg": "Pokémon TCG restocks at stores near you (ETBs, booster bundles, collections) and card deals.",
    "gpu-deals": "Graphics card deals and restocks.",
    "sneaker-drops": "Upcoming releases with eBay resale value, plus hyped sneaker deals.",
    "restocks": "Restocks at Best Buy, Target, GameStop and Home Depot near members.",
    "price-errors": "Items priced way too low by mistake, with a cancel-risk estimate.",
}
if which == "settings":
    print(worker_call("/settings-panel", {"channel": arg}))
elif which == "pointers":
    for name, cid in CHANNELS.items():
        res = worker_call("/post", {"channel": cid, "embeds": [{
            "color": 0x5865F2, "title": f"#{name}",
            "description": f"{INTRO[name]}\n\n⚙️ **Want pings only for what's near you and what you want?** Set it once in <#{arg}>.\nNew here? Read <#1579754298231750756>."}]})
        print(name, res)
        time.sleep(1.5)
elif which == "local-flips":
    print(which, worker_call("/lf-panel", {"pin": True}))
else:
    print(which, worker_call("/pf-panel", {"feed": which}))
