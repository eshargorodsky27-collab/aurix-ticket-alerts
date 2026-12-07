#!/usr/bin/env python3
"""
Aurix restock feed: watches hot Target and Walmart items from
restock_watchlist.json and posts to #restocks when one comes back in stock.

Target: in-store + pickup stock at the store nearest each ZIP (APISH Target API).
Walmart: online / pickup availability from the product page (APISH Walmart API).
Both run on Apify ($4 per 1,000 credits; Target availability = 1 credit per
item per store, Walmart product = 2 credits per item).

Environment:
  APIFY_TOKEN             Apify API token
  RESTOCK_WEBHOOK_URL     Discord webhook for #restocks
  RESTOCK_ROLE_ID         optional role to ping on every restock

Usage:
  python3 restocks.py            # normal run (posts only out-of-stock -> in-stock changes)
  python3 restocks.py --dry-run  # print, post nothing
  python3 restocks.py --raw      # dump raw responses to check fields
"""
import argparse
import json
import os
from datetime import datetime, timezone

from apify_util import first, load_json, money, post_webhook, run_actor, save_json

IN_WORDS = ("in_stock", "instock", "in stock", "available", "limited", "low stock")
OUT_WORDS = ("out_of_stock", "out of stock", "unavailable", "sold out", "not_sold",
             "discontinued")


def is_in_stock(rec):
    """Decide in/out of stock from a loosely structured response."""
    for k in ("in_stock", "inStock", "available", "is_available", "isAvailable"):
        v = first(rec, k)
        if isinstance(v, bool):
            return v
    qty = money(first(rec, "quantity", "available_to_promise_quantity",
                      "availableQuantity", "stock", "qty"))
    if qty is not None and not isinstance(first(rec, "stock"), str):
        return qty > 0
    text = json.dumps(rec).lower()
    if any(w in text for w in OUT_WORDS) and not any(f'"{w}"' in text for w in IN_WORDS[:2]):
        return False
    return any(w in text for w in IN_WORDS)


def target_checks(items, zips, state, raw):
    """Return {key: (in_stock, info)} for Target watchlist items."""
    stores = state.setdefault("target_stores", {})
    missing = [z for z in zips if z not in stores]
    if missing:
        res = run_actor("apish/target-api", {
            "endpoint": "/target/v1/stores",
            "batch": [{"zip": z, "limit": 1} for z in missing]})
        if raw:
            print("STORES RAW:", json.dumps(res[:2], indent=2)[:3000])
        for z, row in zip(missing, res):
            lst = first(row, "stores", "data.stores", "data", "results", default=[])
            s = lst[0] if isinstance(lst, list) and lst else row
            sid = first(s, "store_id", "storeId", "id", "location_id")
            if sid:
                stores[z] = {"id": str(sid),
                             "name": first(s, "name", "location_name", "store_name",
                                           default=f"Target near {z}")}
    batch, keys = [], []
    for it in items:
        for z in zips:
            st = stores.get(z)
            if not st:
                continue
            batch.append({"tcin": str(it["tcin"]), "store_id": st["id"], "zip": z})
            keys.append((it, z, st))
    out = {}
    if not batch:
        return out
    res = run_actor("apish/target-api", {"endpoint": "/target/v1/availability",
                                         "batch": batch})
    if raw:
        print("TARGET RAW:", json.dumps(res[:2], indent=2)[:4000])
    for (it, z, st), row in zip(keys, res):
        url = it.get("url") or f"https://www.target.com/p/-/A-{it['tcin']}"
        out[f"target|{it['tcin']}|{z}"] = (is_in_stock(row), {
            "name": it.get("name", f"Target item {it['tcin']}"),
            "retailer": "Target", "url": url,
            "where": f"{st['name']} (near {z})",
            "price": money(first(row, "price", "data.price", "current_price")),
        })
    return out


def walmart_checks(items, raw):
    out = {}
    if not items:
        return out
    res = run_actor("apish/walmart-api", {"endpoint": "/walmart/v1/product",
                                          "batch": [{"url": it["url"]} for it in items]})
    if raw:
        print("WALMART RAW:", json.dumps(res[:1], indent=2)[:4000])
    for it, row in zip(items, res):
        avail = first(row, "availability", "availability_status", "data.availability",
                      "stock_status", "in_stock", "data.in_stock")
        ok = is_in_stock({"v": avail}) if avail is not None else is_in_stock(row)
        out[f"walmart|{it['url']}"] = (ok, {
            "name": it.get("name") or first(row, "name", "title", "data.name",
                                            default="Walmart item"),
            "retailer": "Walmart", "url": it["url"], "where": "walmart.com",
            "price": money(first(row, "price", "data.price", "price.current")),
        })
    return out


def build_embed(info):
    desc = [f"**Back in stock** at {info['where']}"]
    if info.get("price"):
        desc.append(f"Price: **${info['price']:.2f}**")
    return {
        "title": f"🔔 RESTOCK: {info['name']}"[:256],
        "url": info["url"],
        "description": "\n".join(desc),
        "color": 0x22C55E,
        "footer": {"text": f"{info['retailer']} · stock can sell out fast, check before you drive"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def resolve_queries(wl, state, raw):
    """Watchlist items may be {"q": "search words"}; look each up once (1 credit)
    and cache the product it resolves to, so later runs only check stock."""
    cache = state.setdefault("resolved", {})
    for retailer, endpoint, idkey in (("target", "/target/v1/search", "tcin"),
                                      ("walmart", "/walmart/v1/search", "url")):
        todo = [it for it in wl.get(retailer, []) if "q" in it and idkey not in it
                and f"{retailer}|{it['q']}" not in cache]
        if todo:
            res = run_actor(f"apish/{retailer}-api", {
                "endpoint": endpoint, "batch": [{"q": it["q"]} for it in todo]})
            if raw:
                print(f"{retailer.upper()} SEARCH RAW:", json.dumps(res[:1], indent=2)[:3000])
            for it, row in zip(todo, res):
                lst = first(row, "products", "results", "items", "data.products",
                            "data.results", "data", default=[])
                p = lst[0] if isinstance(lst, list) and lst else {}
                val = first(p, idkey, "tcin" if retailer == "target" else "product_url",
                            "id", "url", "link")
                if val:
                    if retailer == "walmart" and str(val).startswith("/"):
                        val = "https://www.walmart.com" + str(val)
                    cache[f"{retailer}|{it['q']}"] = {
                        idkey: str(val), "name": first(p, "title", "name", default=it["q"]),
                        "url": first(p, "url", "product_url", "link")}
        for it in wl.get(retailer, []):
            hit = cache.get(f"{retailer}|{it.get('q')}")
            if hit and idkey not in it:
                it.update({k: v for k, v in hit.items() if v})
        wl[retailer] = [it for it in wl.get(retailer, []) if idkey in it]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--raw", action="store_true")
    args = ap.parse_args()

    wl = load_json("restock_watchlist.json", {"zip_codes": [], "target": [], "walmart": []})
    state = load_json("restock_state.json", {"status": {}})
    if not os.environ.get("APIFY_TOKEN"):
        print("[skip] APIFY_TOKEN is not set yet")
        return

    try:
        resolve_queries(wl, state, args.raw)
    except Exception as e:
        print(f"[warn] resolving searches: {e}")

    results = {}
    try:
        results.update(target_checks(wl.get("target", []), wl.get("zip_codes", []),
                                     state, args.raw))
    except Exception as e:
        print(f"[warn] Target: {e}")
    try:
        results.update(walmart_checks(wl.get("walmart", []), args.raw))
    except Exception as e:
        print(f"[warn] Walmart: {e}")

    webhook = os.environ.get("RESTOCK_WEBHOOK_URL")
    role = os.environ.get("RESTOCK_ROLE_ID") or None
    posted = 0
    for key, (ok, info) in results.items():
        before = state["status"].get(key)
        print(f"  {'IN ' if ok else 'OUT'} {info['name'][:60]} @ {info['where']}")
        # post only when an item we've seen before flips from out to in
        if ok and before is False:
            if args.dry_run or not webhook:
                print("  WOULD POST restock:", info["name"])
            elif post_webhook(webhook, build_embed(info), "Aurix Restocks",
                              f"<@&{role}> restock" if role else None, role):
                posted += 1
        state["status"][key] = ok
    print(f"[info] checked {len(results)}, posted {posted}")
    if not args.dry_run:
        save_json("restock_state.json", state)


if __name__ == "__main__":
    main()
