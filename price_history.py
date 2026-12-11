"""Price history for price-error detection.

Every deal the feeds post passes through apify_util.notify(), which calls observe() here.
observe() remembers each product's lowest price per day for 30 days (pricehist_state.json)
and, when a new price is far below anything Aurix has seen for that product, posts it to
#price-errors right away and sends it to members' /watch and /alerts DMs.

Rules (tune in deals_config.json under "history"):
  - prices on at least `min_points` earlier days, so one odd listing can't be the baseline
  - new price at least `drop_pct`% under the 30-day low, or a likely decimal slip
    (under `slip_ratio` of the 30-day low on an item normally worth `slip_min_low`+)
  - one alert per product per `cooldown_hours`

Never raises: price history is a bonus, the channel post already went out.
"""
import fcntl
import json
import os
import re
import time
import urllib.parse

STATE = "pricehist_state.json"
DAY = 86400

# Feeds whose prices legitimately swing (per-store clearance, used local listings, flights
# by date, release-day drops) or that are price errors already.
SKIP_FEEDS = {"price-errors", "clearance", "local-flips", "flights", "travel", "sneakers"}
USED = re.compile(r"\b(used|pre-?owned|refurb(ished)?|renewed|open[- ]box|for parts)\b", re.I)

DEFAULT_RULES = {
    "enabled": True,
    "drop_pct": 50,
    "slip_ratio": 0.12,
    "slip_min_low": 50,
    "min_points": 2,
    "min_price": 5,
    "cooldown_hours": 48,
}


def product_key(url):
    """Stable id for a product page: store + item id where we can read one, else the bare URL."""
    u = str(url or "")
    for pat, store in ((r"amazon\.com/(?:[^\s?]*?/)?(?:dp|gp/product)/([A-Z0-9]{10})", "amazon"),
                       (r"bestbuy\.com/[^\s?]*?(?:skuId=|/sku/|/)(\d{7,8})(?:\.p)?", "bestbuy"),
                       (r"walmart\.com/ip/(?:[^\s?/]+/)?(\d{6,12})", "walmart"),
                       (r"target\.com/[^\s?]*?/A-(\d{6,10})", "target"),
                       (r"newegg\.com/[^\s?]*?/p/([A-Z0-9\-]{8,20})", "newegg")):
        m = re.search(pat, u)
        if m:
            return f"{store}:{m.group(1)}"
    p = urllib.parse.urlsplit(u)
    if not p.netloc:
        return None
    return (p.netloc.lower().removeprefix("www.") + p.path.rstrip("/")).lower() or None


def _rules():
    try:
        with open("deals_config.json", encoding="utf-8") as f:
            return {**DEFAULT_RULES, **(json.load(f).get("history") or {})}
    except (FileNotFoundError, json.JSONDecodeError):
        return dict(DEFAULT_RULES)


def check(rec, price, now, rules):
    """Return (is_error, low, pct_below, why) for a new price against a product's history."""
    pts = [(d, p) for d, p in rec.get("days", []) if now - d * DAY <= 30 * DAY]
    if len(pts) < rules["min_points"]:
        return False, None, None, None
    low = min(p for _, p in pts)
    if low <= 0 or price <= 0:
        return False, low, None, None
    pct = round((1 - price / low) * 100)
    if low >= rules["slip_min_low"] and price <= low * rules["slip_ratio"]:
        return True, low, pct, "looks like a decimal slip"
    if pct >= rules["drop_pct"]:
        return True, low, pct, f"{pct}% under its 30-day low"
    return False, low, pct, None


def observe(feed, items, post=None, now=None):
    """Record prices and return the items that look like price errors (already posted when
    `post` is given). post(item, low, pct, why) -> bool."""
    rules = _rules()
    if not rules.get("enabled") or feed in SKIP_FEEDS:
        return []
    now = now or time.time()
    today = int(now // DAY)
    hits = []
    try:
        fd = os.open(STATE, os.O_RDWR | os.O_CREAT, 0o644)
        with os.fdopen(fd, "r+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)  # several feeds may run at once on the server
            raw = f.read()
            try:
                state = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                state = {}
            prods = state.setdefault("products", {})
            for it in items:
                price = it.get("price")
                key = product_key(it.get("url"))
                text = f"{it.get('title') or ''} {it.get('text') or ''}"
                if not key or not isinstance(price, (int, float)) or price < rules["min_price"] or USED.search(text):
                    continue
                rec = prods.setdefault(key, {"days": []})
                rec["t"] = str(it.get("title") or "")[:120]
                is_err, low, pct, why = check(rec, float(price), now, rules)
                recent = now - rec.get("alerted", 0) < rules["cooldown_hours"] * 3600
                if is_err and not recent:
                    rec["alerted"] = now
                    hits.append((it, low, pct, why))
                if is_err:
                    continue  # an error price must never become the normal price it's judged against
                # keep the lowest price per day, 30 days
                days = {d: p for d, p in rec["days"]}
                days[today] = min(days.get(today, float(price)), float(price))
                rec["days"] = sorted([[d, p] for d, p in days.items() if today - d < 30])[-30:]
            # forget products not seen for 30 days so the file stays small
            state["products"] = {k: v for k, v in prods.items() if v["days"] and today - v["days"][-1][0] < 30}
            f.seek(0)
            f.truncate()
            json.dump(state, f)
            f.write("\n")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] price history ({feed}): {e}")
        return []
    if post:
        for it, low, pct, why in hits:
            try:
                post(it, low, pct, why)
            except Exception as e:  # noqa: BLE001
                print(f"[warn] price history post: {e}")
    return hits
