#!/usr/bin/env python3
"""
Free category deal feeds (no Apify cost): #gpu-deals, #pokemon-tcg,
#sneaker-drops and #amazon-deals get hot community-voted deals from
Slickdeals' public RSS feeds, filtered per channel.

Each feed in hotdeals_config.json names a channel (CHANNEL_WEBHOOK_URL),
the Slickdeals searches to read, words a title must contain (any of
"require"), words that skip it ("exclude"), an optional store filter, and
the thumbs a deal needs. Posted deals are remembered in hotdeals_state.json.

Usage:
  python3 hotdeals.py            # normal run
  python3 hotdeals.py --dry-run  # print, post nothing
"""
import argparse
import os
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import re

from apify_util import bot_post, load_json, notify, pings_for, post_webhook, save_json
from deals import fetch, parse_feed, price_in, search_url

FRONTPAGE = "https://slickdeals.net/newsearch.php?" + urllib.parse.urlencode(
    {"mode": "frontpage", "searcharea": "deals", "searchin": "first", "rss": 1})


def feed_urls(feed):
    urls = [search_url(q) for q in feed.get("searches", [])] + list(feed.get("urls", []))
    if feed.get("frontpage"):
        urls.append(FRONTPAGE)
    return urls


def keep(d, feed, cutoff):
    text = (d["title"] + " " + d["desc"]).lower()
    if d["when"] and d["when"] < cutoff:
        return False
    if d["score"] < feed.get("min_thumbs", 0):
        return False
    req = [w.lower() for w in feed.get("require", [])]
    if req and not any(w in d["title"].lower() for w in req):
        return False
    req2 = [w.lower() for w in feed.get("also_require", [])]
    if req2 and not any(w in d["title"].lower() for w in req2):
        return False
    if any(w.lower() in text for w in feed.get("exclude", [])):
        return False
    if feed.get("require_regex") and not re.search(feed["require_regex"], d["title"], re.I):
        return False
    if feed.get("min_price"):
        p = price_in(d["title"])
        if not p or float(p.strip("$").replace(",", "")) < feed["min_price"]:
            return False
    store = feed.get("store")
    if store and store.lower() not in ((d["store"] or "") + " " + d["link"] + " " + text).lower():
        return False
    return True


def lego_fields(x, price):
    """Retail price, % off, pieces, retiring status and eBay resale for a LEGO deal."""
    f = []
    info = x.get("info") or {}
    if x.get("msrp"):
        f.append({"name": "LEGO retail", "value": f"${x['msrp']:,.2f} → **{x['off']}% off**" if x.get("off", 0) > 0
                  else f"${x['msrp']:,.2f} (no discount vs retail)", "inline": True})
    if info.get("pieces") and price:
        f.append({"name": "Pieces", "value": f"{info['pieces']:,} · {price / info['pieces'] * 100:.1f}¢ each", "inline": True})
    if x.get("resale"):
        net = x["resale"] * 0.8675 - 15 - (price or 0)
        f.append({"name": "Sells sealed on eBay", "value": f"~${x['resale']:,.0f} · {'+' if net >= 0 else '−'}${abs(net):,.0f} after fees + shipping",
                  "inline": True})
    if x.get("status"):
        f.append({"name": "Status", "value": x["status"], "inline": False})
    if info.get("theme"):
        year = f" ({info['year']})" if info.get("year") else ""
        f.append({"name": "Set", "value": f"{x['num']} · {info['theme']}{year}", "inline": True})
    return f


def embed(d, feed, now, extra=None):
    fields = []
    p = price_in(d["title"])
    if p:
        fields.append({"name": "Price", "value": p, "inline": True})
    if d["store"]:
        fields.append({"name": "Store", "value": d["store"], "inline": True})
    fields.append({"name": "Thumbs", "value": f"{d['score']:+d}", "inline": True})
    if extra:
        fields += lego_fields(extra, _price(d["title"]))
    desc = d["desc"]
    if len(desc) > 300:
        desc = desc[:297].rsplit(" ", 1)[0] + "..."
    e = {
        "title": (feed.get("emoji", "🔥") + " " + d["title"])[:256],
        "url": d["link"],
        "description": desc,
        "color": int(str(feed.get("color", "0xF59E0B")), 16),
        "fields": fields,
        "footer": {"text": "Community-voted deal via Slickdeals · prices change fast"
                   + (" · set info: Brickset" if extra and extra.get("info") else "")},
        "timestamp": (d["when"] or now).isoformat(),
    }
    if d["image"]:
        e["thumbnail"] = {"url": d["image"]}
    return e


def _price(t):
    p = price_in(t)
    try:
        return float(p.replace("$", "").replace(",", "")) if p else None
    except ValueError:
        return None


def _pct(t):
    m = re.search(r"(\d{1,2})%\s*off", t, re.I)
    return int(m.group(1)) if m else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = load_json("hotdeals_config.json", {"feeds": []})
    state = load_json("hotdeals_state.json", {"posted": {}})
    now = datetime.now(timezone.utc)
    cache = {}

    for feed in cfg["feeds"]:
        if not feed.get("enabled", True):
            continue
        ch = feed["channel"]
        hook = os.environ.get(f"{ch}_WEBHOOK_URL")
        if not hook and not feed.get("channel_id") and not args.dry_run:
            print(f"[skip] {ch}_WEBHOOK_URL is not set")
            continue
        cutoff = now - timedelta(hours=feed.get("max_age_hours", 12))
        found = {}
        for url in feed_urls(feed):
            if url not in cache:
                try:
                    cache[url] = parse_feed(fetch(url))
                except Exception as e:
                    print(f"[warn] {ch}: {e}")
                    cache[url] = []
                time.sleep(1)
            for d in cache[url]:
                found.setdefault(d["id"], d)
        hits = [d for d in found.values()
                if f"{ch}:{d['id']}" not in state["posted"] and keep(d, feed, cutoff)]
        hits.sort(key=lambda d: -d["score"])
        extra = {}
        if feed.get("lego"):
            from lego_info import enrich, key_ok, save as save_lego
            key_ok()
            from apify_util import load_json as _lj
            lcache = _lj("lego_cache.json", {})
            kept = []
            for d in hits[:feed.get("max_posts", 5) * 3]:
                x = enrich(d["title"], _price(d["title"]), lcache)
                # skip "deals" that aren't really below LEGO's own price
                if x.get("off") is not None and x["off"] < feed.get("min_off_retail", 15):
                    print(f"  [skip] {d['title'][:60]}: only {x['off']}% under retail")
                    continue
                extra[d["id"]] = x
                kept.append(d)
            hits = kept
            if not args.dry_run:
                save_lego(lcache)
        hits = hits[:feed.get("max_posts", 5)]
        print(f"[info] {ch}: {len(found)} deals read, {len(hits)} to post")
        sent = []
        who = (pings_for(ch.lower(), [{"title": d["title"], "price": _price(d["title"]), "pct": _pct(d["title"] + " " + d["desc"]),
                                       "text": d["title"] + " " + (d["store"] or "")} for d in hits])
               if not args.dry_run else [[] for _ in hits])
        for d, users in zip(hits, who):
            if args.dry_run:
                print("  WOULD POST:", d["score"], d["title"][:90], extra.get(d["id"], ""))
                continue
            e = embed(d, feed, now, extra.get(d["id"]))
            ok = (bot_post(feed["channel_id"], e, users=users) if feed.get("channel_id")
                  else post_webhook(hook, e, feed.get("username", "Aurix Deals"), users=users))
            if ok:
                state["posted"][f"{ch}:{d['id']}"] = now.isoformat()
                sent.append(d)
            time.sleep(1)
        if sent and not args.dry_run:
            notify(ch.lower(), [{"title": d["title"], "url": d["link"], "image": d["image"],
                                 "price": _price(d["title"]), "pct": _pct(d["title"] + " " + d["desc"]),
                                 "text": d["title"] + " " + (d["store"] or ""), "extra": d["store"] or ""}
                                for d in sent])

    old = now - timedelta(days=14)
    state["posted"] = {k: v for k, v in state["posted"].items()
                       if datetime.fromisoformat(v) > old}
    if not args.dry_run:
        save_json("hotdeals_state.json", state)


if __name__ == "__main__":
    sys.exit(main())
