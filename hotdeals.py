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


# ---- GPU deals: only cards that are actually a good price -------------------------------------
GPU_MODELS = [  # (name, pattern, eBay must-words, eBay not-words); most specific first
    ("RTX 5090", r"\b5090\b", ["5090"], []),
    ("RTX 5080", r"\b5080\b", ["5080"], []),
    ("RTX 5070 Ti", r"\b5070\s*ti\b", ["5070", "ti"], []),
    ("RTX 5070", r"\b5070\b", ["5070"], ["ti"]),
    ("RTX 5060 Ti", r"\b5060\s*ti\b", ["5060", "ti"], []),
    ("RTX 5060", r"\b5060\b", ["5060"], ["ti"]),
    ("RTX 5050", r"\b5050\b", ["5050"], []),
    ("RX 9070 XT", r"\b9070\s*xt\b", ["9070", "xt"], []),
    ("RX 9070 GRE", r"\b9070\s*gre\b", ["9070", "gre"], []),
    ("RX 9070", r"\b9070\b", ["9070"], ["xt", "gre"]),
    ("RX 9060 XT", r"\b9060\s*xt\b", ["9060", "xt"], []),
    ("RX 9060", r"\b9060\b", ["9060"], ["xt"]),
    ("Arc B580", r"\bb580\b", ["b580"], []),
    ("Arc B570", r"\bb570\b", ["b570"], []),
]
GPU_TWO_SIZES = {"RTX 5060 Ti", "RX 9060 XT"}      # sold as 8GB and 16GB at very different prices
GPU_NOT_A_CARD = re.compile(r"combo|motherboard|ryzen \d|core i\d|core ultra|power supply|\bpsu\b|riser|bracket|water ?block|"
                            r"\bcable\b|enclosure|\begpu\b|\bdock\b|support stand|anti-sag|\bcase\b", re.I)
GPU_OPENED = re.compile(r"refurb|open[- ]box|renewed|recertified|\bused\b|pre-?owned", re.I)
NOT_PC = ["laptop", "notebook", "desktop", "pc", "prebuilt", "computer"]


def gpu_model(title):
    low = title.lower()
    for name, pat, must, no in GPU_MODELS:
        if re.search(pat, low):
            if name in GPU_TWO_SIZES:
                size = "16GB" if re.search(r"\b16\s*gb?\b", low) else "8GB"
                return f"{name} {size}", must + [size.lower() + "|" + size.lower().replace("gb", " gb")], no
            return name, must, no
    return None, [], []


def gpu_grade(hits, g, dry=False):
    """Keep a GPU deal only when it is a single card at or under the going low price for that model,
    or when it resells on eBay for a real profit. Returns ([deals kept], {deal id: extra fields})."""
    from comps import ebay_comps
    good_price = {k.lower(): v for k, v in g.get("good_price", {}).items()}
    cands = []
    for d in hits:
        title, price = d["title"], _price(d["title"])
        if price and GPU_WHOLE_PC.search(title) and d["score"] >= g.get("pc_min_votes", 15):
            cands.append((d, price, None, [], [], False, None))    # a PC build only when the community rates it a real deal
            continue
        if not price or GPU_NOT_A_CARD.search(title) or GPU_WHOLE_PC.search(title):
            print(f"  [skip] {title[:70]}: no price or not a bare card")
            continue
        model, must, no = gpu_model(title)
        opened = bool(GPU_OPENED.search(title + " " + d["desc"][:200]))
        if not model:
            if d["score"] >= g.get("unknown_min_thumbs", 25):   # older card the community rates highly
                cands.append((d, price, None, [], [], opened, None))
            else:
                print(f"  [skip] {title[:70]}: model not on the list")
            continue
        ceiling = good_price.get(model.lower())
        if ceiling and opened:
            ceiling *= g.get("opened_factor", 0.85)             # open-box / refurb has to be cheaper still
        scarce = model.lower() in [m.lower() for m in g.get("scarce", [])]
        if ceiling and price > ceiling * (g.get("scarce_within", 1.45) if scarce else g.get("lookup_within", 1.2)):
            print(f"  [skip] {title[:70]}: ${price:,.0f} is well over the ${ceiling:,.0f} good price for {model}")
            continue
        cands.append((d, price, model, must, no, opened, ceiling))
    comps = {}
    for cond in ("new", "used"):
        group = [c for c in cands if c[2] and c[5] == (cond == "used")]
        if group and not dry and g.get("ebay", True):
            terms = sorted({c[2].lower() for c in group})
            filt = {c[2].lower(): {"must": c[3], "not": c[4] + NOT_PC} for c in group}
            got = ebay_comps(terms, condition=cond, max_results=g.get("comp_listings", 15),
                             max_age_days=g.get("comp_days", 5), filters=filt)
            comps.update({(t, cond): v for t, v in got.items()})
    kept, extra = [], {}
    for d, price, model, must, no, opened, ceiling in cands:
        fields, good, flip = [], False, False
        if model is None:
            fields.append({"name": "Why it's here", "value": f"Top-voted deal, {d['score']:+d} community votes", "inline": False})
            good = True
        if ceiling and price <= ceiling:
            good = True
            fields.append({"name": "Good buy", "value": f"**${ceiling - price:,.0f} under** the ${ceiling:,.0f} good price for "
                           f"{'an open-box ' if opened else 'a new '}{model}", "inline": False})
        cp = comps.get((model.lower(), "used" if opened else "new")) if model else None
        if cp and cp["count"] >= g.get("min_sales", 4):
            net = cp["median"] * 0.8675 - g.get("ship", 15) - price
            flip = net >= g.get("min_flip_profit", 60)
            fields.append({"name": f"Sells {'used' if opened else 'new'} on eBay",
                           "value": f"~${cp['median']:,.0f} ({cp['count']} recent sales) · "
                                    f"{'+' if net >= 0 else '−'}${abs(net):,.0f} after fees + shipping", "inline": False})
        if model and not good and model.lower() in [m.lower() for m in g.get("scarce", [])]:
            good = True          # sells out everywhere: worth knowing it is buyable even above the good price
            fields.append({"name": "Hard to find", "value": f"{model} in stock · good price is about ${ceiling:,.0f}", "inline": False})
        if good or flip:
            if flip:
                fields.insert(0, {"name": "Flip", "value": "Resells for a profit at this price", "inline": True})
            if opened:
                fields.append({"name": "Condition", "value": "Open-box / refurbished", "inline": True})
            kept.append(d)
            extra[d["id"]] = {"fields": fields}
        else:
            print(f"  [skip] {d['title'][:70]}: ${price:,.0f} is not under the good price and no flip margin")
    return kept, extra


GPU_WHOLE_PC = re.compile(r"desktop|laptop|notebook|gaming pc|prebuilt|pre-built|\btower\b|all-in-one|workstation|\bSSD\b|DDR[45]", re.I)


def gpu_restock_ok(title, price):
    """For restock alerts: a bare graphics card of a tracked model, in stock at or under its good price."""
    g = next((f.get("gpu") for f in load_json("hotdeals_config.json", {"feeds": []})["feeds"] if f.get("gpu")), None) or {}
    if GPU_NOT_A_CARD.search(title) or GPU_WHOLE_PC.search(title):
        return False
    model = gpu_model(title)[0]
    ceiling = {k.lower(): v for k, v in g.get("good_price", {}).items()}.get((model or "").lower())
    if not ceiling:
        return False
    if GPU_OPENED.search(title):
        ceiling *= g.get("opened_factor", 0.85)
    if (model or "").lower() in [m.lower() for m in g.get("scarce", [])]:
        return True                       # 5080s and the like sell out: any restock of the bare card is worth a ping
    return price is None or price <= ceiling

TCG_KINDS = [("Booster Box", r"booster (display )?box"), ("ETB", r"elite trainer box|\betb\b"), ("Bundle", r"booster bundle")]


def tcg_resale_fields(title, price):
    """Pokemon sealed product: what it resells for on the card market vs this deal's price."""
    sealed = load_json("tcg_prices.json", {}).get("sealed") or {}
    low = title.lower()
    if not price or "pokemon center" in low or re.search(r"\b\d+\s*-?\s*(pack|ct|count)\b|case of|lot of", low):
        return None
    for name in sorted(sealed, key=len, reverse=True):
        if name and name in low:
            for label, pat in TCG_KINDS:
                worth = sealed[name].get(label)
                if worth and re.search(pat, low):
                    net = worth * 0.87 - 8 - price          # after ~13% marketplace fees and shipping
                    verdict = ("✅ Good buy: about **$%.0f** profit each after fees" % net) if net >= 8 else \
                              ("Fair price, little or no flip margin" if price <= worth else "⚠️ Above what it resells for")
                    return [{"name": "Resale check", "value": f"{label} resells for about **${worth:,.0f}** · {verdict}", "inline": False}]
    return None


def embed(d, feed, now, extra=None):
    fields = []
    p = price_in(d["title"])
    if p:
        fields.append({"name": "Price", "value": p, "inline": True})
    if d["store"]:
        fields.append({"name": "Store", "value": d["store"], "inline": True})
    fields.append({"name": "Votes", "value": f"{d['score']:+d}", "inline": True})
    if extra and extra.get("fields"):
        fields += extra["fields"]
    elif extra:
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
        "footer": {"text": "Community-voted deal · prices change fast"
                   + (" · only cards at a good price are posted" if feed.get("gpu") else "")},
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
        if feed.get("tcg_check"):
            for d in hits:
                f = tcg_resale_fields(d["title"], _price(d["title"]))
                if f:
                    extra[d["id"]] = {"fields": f}
        if feed.get("gpu"):
            hits, extra = gpu_grade(hits[:feed["gpu"].get("max_checked", 25)], feed["gpu"], args.dry_run)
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
