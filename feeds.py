"""
Store-deal feeds for Aurix, powered by the "Superior Actors" Apify scrapers
(s_actors/home-depot-scraper, s_actors/target-scraper,
s_actors/best-buy-stock-checker, s_actors/gamestop-inventory-checker).

Each job runs one scraper in monitoring mode (onlyChanges + its own
monitorName), so the scraper remembers what it saw last time and only returns
what changed: new clearance, price drops, back in stock. We just post those.

The very first run of a monitor returns everything as "new"; for restock jobs
that first run is a silent baseline, for clearance jobs only the best
max_posts items are posted.
"""
import os
from datetime import datetime, timezone

from apify_util import first, load_json, money, notify, pings_for, post_webhook, run_actor, save_json

RETAILER = {
    "s_actors/home-depot-scraper": ("Home Depot", 0xF96302),
    "s_actors/target-scraper": ("Target", 0xCC0000),
    "s_actors/best-buy-stock-checker": ("Best Buy", 0x0046BE),
    "s_actors/gamestop-inventory-checker": ("GameStop", 0x111111),
}

LABEL = {
    "new_item": "🆕 New", "new": "🆕 New",
    "clearance_started": "🏷️ Clearance", "price_drop": "📉 Price drop",
    "back_in_stock": "🔔 Back in stock", "online_back_in_stock": "🔔 Back online",
    "in_stock_somewhere": "🔔 In stock nearby", "now_available": "🔔 Now available",
    "low_stock": "⚠️ Low stock",
}


def row_key(r):
    pid = first(r, "itemId", "tcin", "sku", "productId", "id", "url", default="?")
    return f"{pid}|{first(r, 'storeId', default='online')}"


def build_embed(r, actor, change):
    retailer, color = RETAILER.get(actor, ("Store", 0x64748B))
    price = money(first(r, "clearancePrice", "price"))
    reg = money(first(r, "regularPrice", "previousPrice"))
    pct = first(r, "discountPercent")
    line = ""
    if price is not None:
        line = f"**${price:.2f}**"
        if reg and reg > price:
            line += f" ~~${reg:.2f}~~"
        if pct:
            line += f" ({int(pct)}% off)"
    lines = [line] if line else []
    store = first(r, "storeName")
    if store:
        where = f"📍 {store}"
        city = first(r, "storeCity")
        if city and city != store:
            where += f", {city}"
        dist = first(r, "storeDistanceMiles")
        if dist is not None:
            where += f" · {float(dist):.1f} mi"
        lines.append(where)
    qty = first(r, "storeQuantity")
    if qty not in (None, ""):
        lines.append(f"On shelf: {qty}")
    elif first(r, "inStockAtStore") is True:
        lines.append("In stock at this store")
    if first(r, "onlineAvailable", "onlineStatus") in (True, "IN_STOCK"):
        lines.append("Also available online")
    if first(r, "usualRestockDay"):
        lines.append(f"Usually restocks: {r['usualRestockDay']}")
    e = {
        "title": f"{LABEL.get(change, '🛒')} · {first(r, 'title', default='Item')}"[:256],
        "description": "\n".join(lines),
        "color": color,
        "footer": {"text": f"{retailer} · store stock changes fast, call or check the app before you drive"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    url = first(r, "url")
    if url:
        e["url"] = url
    img = first(r, "image")
    if img:
        e["thumbnail"] = {"url": img}
    return e


def route_for(r, routes, default):
    """Pick the channel for a row: the first route whose words appear in the title."""
    title = str(first(r, "title", default="")).lower()
    for ch, words in routes.items():
        if any(w in title for w in words):
            return ch
    return default


def channel_hook(ch):
    return os.environ.get(f"{ch}_WEBHOOK_URL"), (os.environ.get(f"{ch}_ROLE_ID") or None)


def run_group(group):
    cfg = load_json("feeds_config.json", {})
    state = load_json("feeds_state.json", {"baselined": {}})
    if not os.environ.get("APIFY_TOKEN"):
        print("[skip] APIFY_TOKEN is not set yet")
        return
    env_prefix = {"clearance": "CLEARANCE", "restocks": "RESTOCK"}[group]
    default_hook = channel_hook(env_prefix)
    routes = {k: [w.lower() for w in v] for k, v in cfg.get("routes", {}).items()} if group == "restocks" else {}
    zip_code = cfg.get("zip_code", "07722")
    max_stores = cfg.get("max_stores", 3)

    for job in cfg.get(group, []):
        if not job.get("enabled", True):
            continue
        actor = job["actor"]
        payload = {"zipCode": zip_code, "maxStores": max_stores,
                   "onlyChanges": True, "monitorName": job["monitor"], **job["input"]}
        try:
            rows = run_actor(actor, payload)
        except Exception as e:
            print(f"[warn] {job['monitor']}: {e}")
            continue
        wanted = set(job.get("post_changes", []))
        hits = [r for r in rows if first(r, "change", default="new_item") in wanted]
        first_run = job["monitor"] not in state["baselined"]
        print(f"[info] {job['monitor']}: {len(rows)} rows, {len(hits)} postable"
              f"{' (first run)' if first_run else ''}")
        if first_run:
            state["baselined"][job["monitor"]] = datetime.now(timezone.utc).isoformat()
            if job.get("baseline_silent", False):
                continue
        # biggest discounts / closest stores first
        hits.sort(key=lambda r: (-(money(first(r, "discountPercent")) or 0),
                                 money(first(r, "storeDistanceMiles")) or 99))
        seen = set()
        posted = 0
        sent = {}
        for r in hits:
            k = row_key(r).split("|")[0]
            if k in seen:          # one post per product, nearest store wins
                continue
            seen.add(k)
            change = first(r, "change", default="new_item")
            ch = route_for(r, routes, env_prefix)
            webhook, role = channel_hook(ch)
            if not webhook:            # routed channel not set up yet: use the group's own channel
                ch, (webhook, role) = env_prefix, default_hook
            if not webhook:
                print("  WOULD POST:", ch, change, first(r, "title", default="?")[:70])
            else:
                ping = role if change in ("back_in_stock", "in_stock_somewhere") else None
                feed = {"POKEMON": "pokemon", "GPU": "gpu"}.get(ch, "clearance" if group == "clearance" else "restocks")
                store = RETAILER.get(actor, ("Store", 0))[0]
                item = {
                    "title": f"{LABEL.get(change, '🛒')} {first(r, 'title', default='Item')}", "url": first(r, "url"),
                    "image": first(r, "image"), "price": money(first(r, "clearancePrice", "price")),
                    "pct": money(first(r, "discountPercent")),
                    "text": f"{first(r, 'title', default='')} {store} {first(r, 'storeName', default='')} {first(r, 'storeCity', default='')}",
                    "extra": f"{store} · {first(r, 'storeName', default='online')}"}
                post_webhook(webhook, build_embed(r, actor, change), job.get("username", "Aurix Deals"),
                             f"<@&{role}>" if ping else None, ping, users=pings_for(feed, [item])[0])
                sent.setdefault(feed, []).append(item)
            posted += 1
            if posted >= job.get("max_posts", 10):
                break
        print(f"  posted {posted}")
        for feed, items in sent.items():
            notify(feed, items)
    save_json("feeds_state.json", state)
