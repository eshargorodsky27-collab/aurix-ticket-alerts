#!/usr/bin/env python3
"""
Apify-powered drops (paid per result, sized to stay cheap):

  sneakers  sheshinmcfly/sneaker-release-scraper  ($0.002 per release)
            Upcoming Nike / Jordan / adidas / New Balance / Yeezy releases.
            Posts each new release once, then a "DROPS TODAY" reminder on
            release day.  -> SNEAKERS_WEBHOOK_URL
  amazon    piotrv1001/amazon-todays-deals-scraper ($0.004 per deal)
            Amazon Today's Deals with a big discount and good rating.
            -> AMAZON_WEBHOOK_URL

Settings live in drops_config.json; memory in drops_state.json.

Usage:
  python3 drops.py [sneakers|amazon|all] [--dry-run]
"""
import argparse
import re
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

from apify_util import first, load_json, money, notify, pings_for, post_webhook, run_actor, save_json


STOP = {"the", "and", "mens", "womens", "men's", "women's", "gs", "ps", "td", "retro", "low", "high", "og", "sp"}


def _num(v):
    if isinstance(v, dict):
        v = v.get("amount", v.get("value"))
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _find(o, pat, depth=0):
    """First numeric value under a key matching pat (StockX nests market data)."""
    if depth > 6:
        return None
    if isinstance(o, dict):
        for k, v in o.items():
            if pat.search(k) and _num(v) is not None:
                return _num(v)
        for v in o.values():
            x = _find(v, pat, depth + 1)
            if x is not None:
                return x
    elif isinstance(o, list):
        for v in o:
            x = _find(v, pat, depth + 1)
            if x is not None:
                return x
    return None


def _tokens(s):
    return {t for t in re.findall(r"[a-z0-9]+", str(s).lower()) if t not in STOP and len(t) > 1}


def stockx_hype(cfg):
    """Upcoming sneakers on StockX with pre-release lowest ask / highest bid."""
    try:
        rows = run_actor("xtracto/stockx-release-calendar-scraper",
                         {"categories": ["sneakers"], "maxPagesPerCategory": cfg.get("pages", 1)}, timeout=240)
    except Exception as e:
        print(f"[warn] StockX calendar: {e}")
        return []
    if rows:
        print("STOCKX RAW:", str(rows[0])[:700])
    out = []
    for r in rows:
        node = r.get("node") or {}
        traits = {str(t.get("name", "")).lower(): t.get("value") for t in node.get("traits", []) if isinstance(t, dict)}
        out.append({
            "title": node.get("title", ""), "tokens": _tokens(f"{node.get('title', '')} {r.get('urlKey', '')}"),
            "url": r.get("url"), "retail": money(traits.get("retail price")),
            "ask": _find(node, re.compile(r"lowest.?ask", re.I)), "bid": _find(node, re.compile(r"highest.?bid", re.I)),
            "text": str(r).lower(),
        })
    return out


def match_hype(r, hype):
    sku = str(first(r, "sku", default="")).lower()
    toks = _tokens(f"{first(r, 'name', default='')} {first(r, 'colorway', default='')}")
    best, score = None, 0.0
    for h in hype:
        if sku and len(sku) > 5 and sku in h["text"]:
            return h
        if not toks or not h["tokens"]:
            continue
        j = len(toks & h["tokens"]) / len(toks | h["tokens"])
        if j > score:
            best, score = h, j
    return best if score >= 0.5 else None


def sneaker_embed(r, today=False, hype=None):
    lines = []
    when = first(r, "releaseDateISO", "releaseDate")
    if when:
        t = first(r, "releaseTime")
        lines.append(f"📅 **{str(when)[:10]}**" + (f" · {t}" if t else ""))
    price = money(first(r, "retailPrice"))
    if price:
        lines.append(f"💵 Retail ${price:.0f}")
    if first(r, "colorway"):
        lines.append(f"🎨 {r['colorway']}")
    if first(r, "sku"):
        lines.append(f"🏷️ {r['sku']}")
    if first(r, "launchMethod"):
        lines.append(f"🛒 {r['launchMethod']}")
    wtb = first(r, "whereToBuy")
    if isinstance(wtb, list) and wtb:
        names = [w.get("name") if isinstance(w, dict) else str(w) for w in wtb[:5]]
        lines.append("Where: " + ", ".join(n for n in names if n))
    hot = False
    if hype and hype.get("ebay"):
        retail = money(first(r, "retailPrice")) or hype.get("retail")
        med = hype["ebay"]
        line = f"📈 eBay resale (last 30 days): ~**${med:,.0f}** from {hype.get('count') or '?'} sales"
        if retail:
            prem = (med / retail - 1) * 100
            line += f" (**{prem:+.0f}%** vs ${retail:,.0f} retail)"
            hot = med >= retail * 1.3 and (hype.get("count") or 0) >= 3
        lines.append(line)
    elif hype and (hype.get("ask") or hype.get("bid")):
        retail = money(first(r, "retailPrice")) or hype.get("retail")
        ask, bid = hype.get("ask"), hype.get("bid")
        line = "📈 StockX pre-release:" + (f" ask ${ask:,.0f}" if ask else "") + (f" · bid ${bid:,.0f}" if bid else "")
        if retail and (bid or ask):
            ref = bid or ask
            prem = (ref / retail - 1) * 100
            line += f" (**{prem:+.0f}%** vs retail)"
            hot = (bid and bid >= retail * 1.25) or (ask and ask >= retail * 1.5)
        lines.append(line + (f" · [StockX]({hype['url']})" if hype.get("url") else ""))
    head = "🚨 DROPS TODAY" if today else "👟 Upcoming drop"
    if hot:
        head = "🔥 RESELL · " + head
    e = {
        "title": f"{head} · {first(r, 'name', default='Sneaker release')}"[:256],
        "description": "\n".join(lines),
        "color": 0xF97316 if hot else (0xEC4899 if not today else 0xEF4444),
        "footer": {"text": f"{first(r, 'brand', default='')} · release info via {first(r, 'source', default='SoleRetriever')}"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if first(r, "url"):
        e["url"] = r["url"]
    if first(r, "imageUrl"):
        e["image"] = {"url": r["imageUrl"]}
    return e


def run_sneakers(cfg, state, dry):
    hook = os.environ.get("SNEAKERS_WEBHOOK_URL")
    rows = run_actor("sheshinmcfly/sneaker-release-scraper", cfg["input"])
    print(f"[info] sneakers: {len(rows)} releases")
    hype = stockx_hype(cfg.get("stockx", {})) if cfg.get("stockx", {}).get("enabled", True) and rows else []
    print(f"[info] StockX: {len(hype)} upcoming, {sum(1 for h in hype if h['ask'] or h['bid'])} with market data")
    ebay = {}
    ecfg = cfg.get("ebay_hype", {})
    if ecfg.get("enabled", True) and rows:
        # eBay sales of the exact shoe (style code) for the drops we're about to post
        todo = [r for r in rows if str(first(r, "sku", default="")).strip()
                and str(first(r, "sku", "productID", "url", "name")) not in state.get("sneakers_seen", {})][:ecfg.get("max_lookups", 6)]
        terms = {str(first(r, "sku")).strip(): r for r in todo}
        if terms:
            from comps import ebay_comps
            got = ebay_comps(list(terms), days=30, condition="new", max_results=ecfg.get("listings_per_shoe", 10), max_age_days=2)
            ebay = {k: {"ebay": v["median"], "count": v.get("count")} for k, v in got.items()
                    if v.get("median") and (v.get("count") or 0) >= ecfg.get("min_sales", 3)}
        print(f"[info] eBay hype: {len(ebay)} of {len(terms)} drops have resale sales")
    seen = state.setdefault("sneakers_seen", {})
    reminded = state.setdefault("sneakers_today", {})
    today = date.today().isoformat()
    posted = 0
    sent = []
    for r in sorted(rows, key=lambda r: str(first(r, "releaseDateISO", default="9999"))):
        key = str(first(r, "sku", "productID", "url", "name"))
        rel = str(first(r, "releaseDateISO", default=""))[:10]
        is_today = rel == today
        if is_today and key not in reminded:
            reminded[key] = today
        elif key not in seen and posted < cfg.get("max_posts", 8):
            posted += 1
        else:
            continue
        seen.setdefault(key, today)
        if dry or not hook:
            h = match_hype(r, hype)
            print("  WOULD POST:", "TODAY" if is_today else rel, first(r, "name", default="?")[:60],
                  f"| StockX ask {h['ask']} bid {h['bid']}" if h else "")
        else:
            hh = ebay.get(str(first(r, "sku", default="")).strip()) or match_hype(r, hype)
            users = pings_for("sneakers", [{"title": str(first(r, "name", default="")), "price": money(first(r, "retailPrice")),
                                            "text": " ".join(str(first(r, k, default="")) for k in ("name", "brand", "colorway", "sku"))}])[0]
            post_webhook(hook, sneaker_embed(r, is_today, hh), "Aurix Sneakers", users=users)
            sent.append((r, is_today))
            time.sleep(1)
    notify("sneakers", [{"title": ("🚨 DROPS TODAY: " if t else "👟 ") + str(first(r, "name", default="Release")),
                         "url": first(r, "url"), "image": first(r, "imageUrl"), "price": money(first(r, "retailPrice")),
                         "text": " ".join(str(first(r, k, default="")) for k in ("name", "brand", "colorway", "sku")),
                         "extra": "Release " + str(first(r, "releaseDateISO", default=""))[:10], "color": 0xEC4899}
                        for r, t in sent])
    cut = (date.today() - timedelta(days=60)).isoformat()
    state["sneakers_seen"] = {k: v for k, v in seen.items() if v > cut}
    state["sneakers_today"] = {k: v for k, v in reminded.items() if v > cut}


def amazon_embed(r):
    price, was = money(first(r, "priceToPay")), money(first(r, "basisPrice"))
    pct = first(r, "savingsPercentageValue")
    line = f"**${price:.2f}**" if price else ""
    if was and price and was > price:
        line += f" ~~${was:.2f}~~"
    if pct:
        line += f" ({int(float(pct))}% off)"
    lines = [line] if line else []
    if first(r, "rating"):
        lines.append(f"⭐ {r['rating']} ({first(r, 'reviewCount', default=0)} reviews)")
    if first(r, "dealBadge", "dealType"):
        lines.append(f"🏷️ {first(r, 'dealBadge', 'dealType')}")
    if first(r, "coupon"):
        lines.append(f"✂️ Coupon: {r['coupon']}")
    if first(r, "dealEndsAt"):
        lines.append(f"⏳ Ends {str(r['dealEndsAt'])[:16].replace('T', ' ')} UTC")
    if first(r, "primeExclusive"):
        lines.append("Prime exclusive")
    e = {
        "title": f"📦 {first(r, 'title', default='Amazon deal')}"[:256],
        "description": "\n".join(lines),
        "color": 0xFF9900,
        "footer": {"text": "Amazon Today's Deals · lightning deals sell out fast"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if first(r, "link"):
        e["url"] = r["link"]
    if first(r, "image"):
        e["thumbnail"] = {"url": r["image"]}
    return e


def run_amazon(cfg, state, dry):
    hook = os.environ.get("AMAZON_WEBHOOK_URL")
    rows = run_actor("piotrv1001/amazon-todays-deals-scraper", cfg["input"])
    print(f"[info] amazon: {len(rows)} deals")
    seen = state.setdefault("amazon_seen", {})
    now = datetime.now(timezone.utc).isoformat()
    rows = [r for r in rows if first(r, "asin") and r["asin"] not in seen]
    rows.sort(key=lambda r: -(money(first(r, "savingsPercentageValue")) or 0))
    def item(r):
        return {"title": first(r, "title", default="Amazon deal"), "url": first(r, "link"), "image": first(r, "image"),
                "price": money(first(r, "priceToPay")), "pct": money(first(r, "savingsPercentageValue")),
                "text": " ".join(str(first(r, k, default="")) for k in ("title", "brand", "category")),
                "color": 0xFF9900}
    pick = rows[:cfg.get("max_posts", 6)]
    who = pings_for("amazon", [item(r) for r in pick]) if hook and not dry else [[] for _ in pick]
    sent = []
    for r, users in zip(pick, who):
        seen[r["asin"]] = now
        if dry or not hook:
            print("  WOULD POST:", first(r, "savingsPercentageValue"), first(r, "title", default="?")[:70])
        else:
            post_webhook(hook, amazon_embed(r), "Aurix Amazon Deals", users=users)
            sent.append(r)
            time.sleep(1)
    notify("amazon", [item(r) for r in sent])
    cut = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    state["amazon_seen"] = {k: v for k, v in seen.items() if v > cut}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("which", nargs="?", default="all", choices=["all", "sneakers", "amazon"])
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not os.environ.get("APIFY_TOKEN"):
        print("[skip] APIFY_TOKEN is not set")
        return
    cfg = load_json("drops_config.json", {})
    state = load_json("drops_state.json", {})
    jobs = {"sneakers": run_sneakers, "amazon": run_amazon}
    for name, fn in jobs.items():
        if args.which in ("all", name) and cfg.get(name, {}).get("enabled", True):
            try:
                fn(cfg[name], state, args.dry_run)
            except Exception as e:
                print(f"[warn] {name}: {e}")
    if not args.dry_run:
        save_json("drops_state.json", state)


if __name__ == "__main__":
    sys.exit(main())
