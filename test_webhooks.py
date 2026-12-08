#!/usr/bin/env python3
"""Posts a short test message through every webhook secret, so you can see
which Discord channel each one lands in. Run it from Actions -> Test webhooks."""
import os
from apify_util import post_webhook

NAMES = ["PRICE_ERRORS", "CLEARANCE", "RESTOCK", "TRAVEL", "GPU", "POKEMON", "SNEAKERS", "AMAZON", "DISCORD"]
for n in NAMES:
    url = os.environ.get(f"{n}_WEBHOOK_URL")
    if not url:
        print(f"[skip] {n}_WEBHOOK_URL not set")
        continue
    ok = post_webhook(url, {"title": f"✅ Webhook test: {n}_WEBHOOK_URL",
                            "description": "If this is the wrong channel, re-copy this channel's webhook into that GitHub secret. Safe to delete.",
                            "color": 0x22C55E}, "Aurix Setup Test")
    print(f"[info] {n}: {'sent' if ok else 'FAILED'}")
