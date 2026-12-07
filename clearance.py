#!/usr/bin/env python3
"""
Aurix clearance feed: Home Depot + Lowe's clearance and penny items near
the ZIP codes in clearance_config.json, posted to #clearance.

Data: Apify actor "pulsewatch/dealwatch-scraper" (Home Depot & Lowe's
Price Tracker with Penny Detection).

Environment:
  APIFY_TOKEN              Apify API token
  CLEARANCE_WEBHOOK_URL    Discord webhook for #clearance
  CLEARANCE_ROLE_ID        optional role to ping on penny items

Usage:
  python3 clearance.py            # normal run
  python3 clearance.py --dry-run  # print, post nothing
  python3 clearance.py --raw      # dump the first raw items (to check fields)
"""
import argparse
import json
import os
from datetime import datetime, timedelta, timezone

from apify_util import first, load_json, money, post_webhook, run_actor, save_json

DEFAULT_CFG = {
    "actor": "pulsewatch/dealwatch-scraper",
    "zip_codes": ["07722"],
    "stores": ["homedepot.com", "lowes.com"],
    "keywords": ["tool", "drill", "christmas", "outdoor", "appliance"],
    "min_percent_off": 50,
    "penny_max_price": 0.03,
    "max_posts_per_run": 15,
}


def normalize(item, store):
    price = money(first(item, "price", "current_price", "currentPrice", "sale_price",
                        "salePrice", "pricing.value", "price.current"))
    was = money(first(item, "original_price", "originalPrice", "was_price", "wasPrice",
                      "regular_price", "regularPrice", "list_price", "listPrice",
                      "pricing.original", "price.original"))
    pct = first(item, "discount_percent", "discountPercent", "percent_off",
                "percentOff", "discount", "savings_percent")
    pct = money(pct)
    if pct is None and price is not None and was and was > price:
        pct = round((was - price) / was * 100)
    title = first(item, "title", "name", "product_name", "productName", default="Item")
    url = first(item, "url", "product_url", "productUrl", "link", default="")
    if url and url.startswith("/"):
        url = ("https://www.homedepot.com" if "home" in store else "https://www.lowes.com") + url
    return {
        "id": str(first(item, "item_id", "itemId", "sku", "product_id", "productId",
                        "id", default=url or title)),
        "title": str(title)[:200],
        "url": url,
        "price": price,
        "was": was,
        "pct": pct,
        "penny": bool(first(item, "is_penny", "isPenny", "penny", default=False)) or
                 (price is not None and price <= 0.03),
        "stock": first(item, "stock", "inventory", "quantity", "in_stock_quantity",
                       "availability", "stock_status", "stockStatus"),
        "store_name": first(item, "store_name", "storeName", "store", "location"),
        "zip": first(item, "zip", "zip_code", "zipCode"),
        "image": first(item, "image", "image_url", "imageUrl", "thumbnail"),
        "retailer": "Home Depot" if "home" in store else "Lowe's",
    }


def build_embed(d):
    lines = []
    if d["price"] is not None:
        p = f"**${d['price']:.2f}**"
        if d["was"]:
            p += f" ~~${d['was']:.2f}~~"
        if d["pct"]:
            p += f" ({int(d['pct'])}% off)"
        lines.append(p)
    if d["stock"] not in (None, ""):
        lines.append(f"Stock: {d['stock']}")
    loc = " · ".join(str(x) for x in [d["store_name"], d["zip"]] if x)
    if loc:
        lines.append(f"Store: {loc}")
    e = {
        "title": (("🪙 PENNY ITEM: " if d["penny"] else "🏷️ ") + d["title"])[:256],
        "description": "\n".join(lines),
        "color": 0xF59E0B if d["penny"] else 0xF97316,
        "footer": {"text": f"{d['retailer']} clearance · in-store prices vary by store; "
                           "penny items may be pulled at the register"},
    }
    if d["url"]:
        e["url"] = d["url"]
    if d["image"]:
        e["thumbnail"] = {"url": d["image"]}
    return e


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--raw", action="store_true")
    args = ap.parse_args()

    cfg = {**DEFAULT_CFG, **load_json("clearance_config.json", {})}
    state = load_json("clearance_state.json", {"posted": {}})
    if not os.environ.get("APIFY_TOKEN"):
        print("[skip] APIFY_TOKEN is not set yet")
        return

    hits = []
    for store in cfg["stores"]:
        payload = {"zip_codes": cfg["zip_codes"], "store": store,
                   "keywords": cfg["keywords"]}
        try:
            items = run_actor(cfg["actor"], payload)
        except Exception as e:
            print(f"[warn] {store}: {e}")
            continue
        print(f"[info] {store}: {len(items)} items")
        if args.raw:
            print(json.dumps(items[:3], indent=2)[:4000])
        for it in items:
            d = normalize(it, store)
            key = f"{store}|{d['id']}|{d['zip']}|{d['price']}"
            if key in state["posted"]:
                continue
            if d["penny"] or (d["pct"] or 0) >= cfg["min_percent_off"]:
                d["key"] = key
                hits.append(d)

    hits.sort(key=lambda d: (not d["penny"], -(d["pct"] or 0)))
    hits = hits[:cfg["max_posts_per_run"]]
    print(f"[info] {len(hits)} new clearance hits")

    webhook = os.environ.get("CLEARANCE_WEBHOOK_URL")
    role = os.environ.get("CLEARANCE_ROLE_ID") or None
    now = datetime.now(timezone.utc)
    for d in hits:
        if args.dry_run or not webhook:
            print("  WOULD POST:", d["title"][:80], d["price"], d["pct"], d["url"])
            continue
        ping = role and d["penny"]
        if post_webhook(webhook, build_embed(d), "Aurix Clearance",
                        f"<@&{role}> penny item" if ping else None, role if ping else None):
            state["posted"][d["key"]] = now.isoformat()

    keep = now - timedelta(days=21)
    state["posted"] = {k: v for k, v in state["posted"].items()
                       if datetime.fromisoformat(v) > keep}
    if not args.dry_run:
        save_json("clearance_state.json", state)


if __name__ == "__main__":
    main()
