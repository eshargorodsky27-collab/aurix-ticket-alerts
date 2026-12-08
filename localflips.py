#!/usr/bin/env python3
"""
#local-flips: new Facebook Marketplace listings near Aurix's home ZIP that are
priced well under what the same item sells for on eBay (sold listings, last 30
days). Posts into #local-flips as the Aurix bot.

Apify: blackfalcondata/facebook-marketplace-scraper (incremental: only NEW
listings are returned and billed) + comps.py for eBay sold medians.
Settings: localflips_config.json.  Usage: python3 localflips.py [--dry-run]
"""
import argparse
import re
import time

from apify_util import bot_post, first, load_json, money, notify, run_actor, save_json
from comps import ebay_comps

FB = "blackfalcondata/facebook-marketplace-scraper"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    cfg = load_json("localflips_config.json", {})
    state = load_json("localflips_state.json", {"posted": {}})
    searches = cfg["searches"]
    # compare like with like: used listings against used eBay sales, sealed ones against new sales
    terms = [s["comp"] for s in searches]
    comps = {"used": ebay_comps(terms, condition="used"), "new": ebay_comps(terms, condition="new")}
    sealed = re.compile(r"\b(sealed|brand new|bnib|nib|new in box|unopened|never opened)\b", re.I)
    def is_new(r, title):
        cond = str(first(r, "condition", default="")).strip().lower()
        if "like new" in cond or "like new" in title.lower() or "used" in cond:
            return False
        return cond == "new" or bool(sealed.search(title))
    bad = re.compile("|".join(re.escape(w) for w in cfg["exclude"]), re.I)
    posts = []
    for s in searches:
        # lower quartile of real sales: conservative, so bundles and Pro models do not inflate the value
        vals = {}
        for k in ("used", "new"):
            comp = comps[k].get(s["comp"])
            if comp and comp.get("median") and (comp.get("count") or 0) >= 5:
                vals[k] = float(comp.get("p25") or comp["median"])
        if not vals:
            print(f"[skip] {s['query']}: not enough eBay sales to compare")
            continue
        lo, hi = min(vals.values()), max(vals.values())
        try:
            rows = run_actor(FB, {
                "query": s["query"], "latitude": cfg["latitude"], "longitude": cfg["longitude"],
                "radiusKm": cfg["radius_km"], "sortBy": "newest", "maxResults": cfg["max_results"],
                "minPrice": int(lo * cfg["min_ratio"]), "maxPrice": int(hi * cfg["max_ratio"]),
                "daysSinceListed": 2, "incrementalMode": True, "stateKey": "aurix-" + re.sub(r"\W+", "-", s["query"]),
                "includeDetails": False, "excludeKeywords": cfg["exclude"]}, timeout=280)
        except Exception as e:
            print(f"[warn] FB {s['query']}: {e}")
            continue
        n = 0
        for r in rows:
            lid = str(first(r, "listingId", "url", default=""))
            title = str(first(r, "title", default=""))
            price = money(first(r, "priceValue", "priceText"))
            if not lid or lid in state["posted"] or not price or bad.search(title):
                continue
            low = title.lower()
            if not all(w in low for w in s.get("must", [])):
                continue
            if any(re.search(r"\b" + re.escape(w) + r"\b", low) for w in s.get("not", [])):
                continue
            kind = "new" if is_new(r, title) else "used"
            if kind not in vals:
                continue
            med = vals[kind]
            ratio = price / med
            if not (cfg["min_ratio"] <= ratio <= cfg["max_ratio"]):
                continue
            n += 1
            posts.append((ratio, s, r, lid, title, price, med, kind))
        print(f"[info] {s['query']}: {len(rows)} new listings, {n} under eBay value "
              f"(used ~${vals.get('used', 0):,.0f}, new ~${vals.get('new', 0):,.0f})")
        time.sleep(1)
    posts.sort(key=lambda p: p[0])
    sent = 0
    for ratio, s, r, lid, title, price, med, kind in posts[:cfg["max_posts"]]:
        profit = med * 0.87 - price
        where = ", ".join(str(x) for x in (first(r, "city"), first(r, "state")) if x) or first(r, "locationText", default="")
        dist = first(r, "distanceKm")
        lines = [f"**${price:,.0f}** on Marketplace · {'sealed/new' if kind == 'new' else 'used'} ones sell for about **${med:,.0f}** on eBay",
                 f"Potential profit after eBay fees: **~${profit:,.0f}** ({(1 - ratio) * 100:.0f}% under eBay value)",
                 f"📍 {where}" + (f" · {float(dist) * 0.621:.0f} mi from {cfg['home_label']}" if dist else "")]
        if first(r, "condition"):
            lines.append(f"Condition: {r['condition']}")
        embed = {"title": f"📍 {title}"[:256], "url": first(r, "url"), "description": "\n".join(lines),
                 "color": 0x1877F2,
                 "footer": {"text": f"Local flip · {s['query']} · meet in public, test before you pay, check it's not stolen"}}
        if first(r, "imageUrl"):
            embed["thumbnail"] = {"url": r["imageUrl"]}
        item = {"title": title, "url": first(r, "url"), "price": price,
                "pct": round((1 - ratio) * 100), "text": f"{title} {s['query']} {where}", "image": first(r, "imageUrl")}
        if args.dry_run:
            print("  WOULD POST:", f"${price:,.0f} vs ${med:,.0f}", title[:70])
            continue
        if bot_post(cfg["channel_id"], embed, "local-flips", item):
            state["posted"][lid] = int(time.time())
            sent += 1
            notify("local-flips", [item])
        time.sleep(1)
    cut = time.time() - 30 * 86400
    state["posted"] = {k: v for k, v in state["posted"].items() if v > cut}
    if not args.dry_run:
        save_json("localflips_state.json", state)
    print(f"[info] posted {sent}")


if __name__ == "__main__":
    main()
