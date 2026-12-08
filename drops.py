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
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

from apify_util import first, load_json, money, notify, post_webhook, run_actor, save_json


def sneaker_embed(r, today=False):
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
    head = "🚨 DROPS TODAY" if today else "👟 Upcoming drop"
    e = {
        "title": f"{head} · {first(r, 'name', default='Sneaker release')}"[:256],
        "description": "\n".join(lines),
        "color": 0xEC4899 if not today else 0xEF4444,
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
            print("  WOULD POST:", "TODAY" if is_today else rel, first(r, "name", default="?")[:70])
        else:
            post_webhook(hook, sneaker_embed(r, is_today), "Aurix Sneakers")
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
    sent = []
    for r in rows[:cfg.get("max_posts", 6)]:
        seen[r["asin"]] = now
        if dry or not hook:
            print("  WOULD POST:", first(r, "savingsPercentageValue"), first(r, "title", default="?")[:70])
        else:
            post_webhook(hook, amazon_embed(r), "Aurix Amazon Deals")
            sent.append(r)
            time.sleep(1)
    notify("amazon", [{"title": first(r, "title", default="Amazon deal"), "url": first(r, "link"), "image": first(r, "image"),
                       "price": money(first(r, "priceToPay")), "pct": money(first(r, "savingsPercentageValue")),
                       "text": " ".join(str(first(r, k, default="")) for k in ("title", "brand", "category")),
                       "color": 0xFF9900} for r in sent])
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
