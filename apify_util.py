"""Shared helpers for the Aurix feeds."""
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request

UA = "AurixBot/1.0"


def run_actor(actor, payload, timeout=300):
    """Run an Apify actor synchronously and return its dataset items (list)."""
    token = os.environ.get("APIFY_TOKEN")
    if not token:
        raise RuntimeError("APIFY_TOKEN is not set")
    url = (f"https://api.apify.com/v2/acts/{actor.replace('/', '~')}"
           f"/run-sync-get-dataset-items?timeout={timeout}")
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": UA,
                 "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout + 30) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"Apify {actor} HTTP {e.code}: {body}") from None
    return data if isinstance(data, list) else data.get("items", [])


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


class Pings(list):
    """Members to @mention in the channel. .dm = members who chose "DM me" (or both) in #settings.
    Members inside their quiet hours are in neither list."""

    def __init__(self, ping=(), dm=()):
        super().__init__(ping)
        self.dm = [str(x) for x in (dm or []) if str(x).isdigit()][:50]


def pings_for(feed, items):
    """Ask the Aurix bot which members' #settings match each item. Returns one Pings per item."""
    res = worker_call("/match", {"feed": feed, "items": items}, timeout=20) if items else None
    p = (res or {}).get("pings")
    d = (res or {}).get("dms") or []
    if isinstance(p, list) and len(p) == len(items):
        return [Pings(p[i], d[i] if i < len(d) else []) for i in range(len(items))]
    return [Pings() for _ in items]


def send_dms(users, embed):
    """DM the deal to members who asked for DMs (their choice in #settings)."""
    dm = getattr(users, "dm", None)
    if dm:
        worker_call("/dm", {"users": dm, "embeds": [embed]}, timeout=30)


# logo shown as the avatar on every webhook post (served from this public repo)
AVATAR = "https://raw.githubusercontent.com/eshargorodsky27-collab/aurix-ticket-alerts/main/assets/aurix-icon.png"


def cart_link(text):
    """A one-tap add-to-cart link for the first product URL found (Amazon, Best Buy, Walmart)."""
    text = text or ""
    m = re.search(r"amazon\.com/(?:[^\s)\]]*?/)?(?:dp|gp/product)/([A-Z0-9]{10})", text)
    if m:
        return f"https://www.amazon.com/gp/aws/cart/add.html?ASIN.1={m.group(1)}&Quantity.1=1"
    m = re.search(r"bestbuy\.com/[^\s)\]]*?(?:skuId=|/sku/|/)(\d{7,8})(?:\.p)?", text)
    if m:
        return f"https://api.bestbuy.com/click/-/{m.group(1)}/cart"
    m = re.search(r"walmart\.com/ip/(?:[^\s)\]/]+/)?(\d{6,12})", text)
    if m:
        return f"https://affil.walmart.com/cart/addToCart?items={m.group(1)}"
    return None


def add_cart(embed):
    """Adds a '🛒 Add to cart' field when the deal links straight to a supported store."""
    try:
        if any("Add to cart" in str(f.get("value")) for f in embed.get("fields") or []):
            return embed
        blob = " ".join([str(embed.get("url") or ""), str(embed.get("description") or "")]
                        + [str(f.get("value")) for f in embed.get("fields") or []])
        link = cart_link(blob)
        if link:
            embed.setdefault("fields", []).append({"name": "Fast checkout", "value": f"[🛒 Add to cart]({link})", "inline": True})
    except Exception:
        pass
    return embed


def post_webhook(url, embed, username, content=None, role_id=None, users=None):
    asked = users
    add_cart(embed)
    users = [str(u) for u in (users or []) if str(u).isdigit()][:50]
    mentions = {"parse": []}
    if role_id:
        mentions["roles"] = [role_id]
    if users:
        mentions["users"] = users
        content = " ".join(x for x in [content, " ".join(f"<@{u}>" for u in users)] if x)
    body = {"username": username, "avatar_url": AVATAR, "embeds": [embed], "allowed_mentions": mentions}
    if content:
        body["content"] = content
    data = json.dumps(body).encode()
    for _ in range(3):
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Content-Type": "application/json", "User-Agent": UA})
        try:
            urllib.request.urlopen(req, timeout=20)
            send_dms(asked, embed)
            worker_call("/preview", {"embed": embed, "source": username}, timeout=15)  # candidate for #free-preview
            return True
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(float(e.headers.get("Retry-After", 2)) + 0.5)
                continue
            print(f"[error] Discord {e.code}: {e.read()[:200]}")
            return False
    return False


def first(d, *keys, default=None):
    """Return the first present, non-empty value among several possible field names
    (dotted paths allowed), since scraper output formats vary."""
    for k in keys:
        cur = d
        ok = True
        for part in k.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                ok = False
                break
        if ok and cur not in (None, "", [], {}):
            return cur
    return default


def money(v):
    """Parse '$1,299.00', 12.5, {'value': 3} etc. into a float (or None)."""
    if isinstance(v, dict):
        v = first(v, "value", "amount", "current", "price")
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = "".join(ch for ch in str(v) if ch.isdigit() or ch == ".")
    try:
        return float(s) if s else None
    except ValueError:
        return None


WORKER_URL = os.environ.get("WORKER_URL", "https://aurix-stock.ethan-b55.workers.dev")
NOTIFY_URL = WORKER_URL + "/notify"


def _key():
    token = os.environ.get("APIFY_TOKEN") or ""
    return hashlib.sha256(("aurix:" + token).encode()).hexdigest()[:24]


def worker_call(path, body, timeout=60):
    """Signed POST to the Aurix bot (Cloudflare Worker). Returns parsed JSON or None."""
    if not os.environ.get("APIFY_TOKEN"):
        return None
    req = urllib.request.Request(
        WORKER_URL + path, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": UA, "X-Aurix-Key": _key()})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode() or "{}")
    except Exception as e:
        print(f"[warn] worker {path}: {e}")
        return None


def bot_post(channel_id, embed, feed=None, item=None, users=None):
    """Post an embed into a channel as the Aurix bot (no webhook secret needed). users = members
    to reach; the bot pings or DMs each one as they chose in #settings."""
    add_cart(embed)
    who = [str(x) for x in (users or []) if str(x).isdigit()] + list(getattr(users, "dm", []) or [])
    res = worker_call("/post", {"channel": str(channel_id), "embeds": [embed], "ping": list(dict.fromkeys(who))[:50],
                                "feed": feed, "items": [item] if item else None})
    ok = bool(res and res.get("ok"))
    if not ok:
        print(f"[warn] bot post failed: {res}")
    return ok


def _post_price_error(feed, it, low, pct, why):
    """A posted deal is far below its own 30-day low: post it to #price-errors now."""
    hook = os.environ.get("PRICE_ERRORS_WEBHOOK_URL")
    if not hook:
        return False
    price = float(it["price"])
    title = re.sub(r"^\W+\s*", "", str(it.get("title") or "Item"))
    fields = [{"name": "Price", "value": f"${price:,.2f}", "inline": True},
              {"name": "30-day low", "value": f"${low:,.2f}", "inline": True},
              {"name": "Below that", "value": f"{pct}%", "inline": True}]
    if it.get("extra"):
        fields.append({"name": "Store", "value": str(it["extra"])[:100], "inline": True})
    fields.append({"name": "Why it flagged", "value": why[:200], "inline": False})
    embed = {"title": ("🚨 " + title)[:256], "url": it.get("url") or None, "color": 0xE53935, "fields": fields,
             "description": "Priced far below anything Aurix has seen for this item in 30 days.",
             "footer": {"text": "Order fast, use a card (not gift card/store credit), don't contact support, and expect some to cancel. Guide: #guides"}}
    if it.get("image"):
        embed["thumbnail"] = {"url": it["image"]}
    users = pings_for("errors", [{"title": title, "text": it.get("text") or title, "price": price}])[0]
    ok = post_webhook(hook, embed, "Aurix Price Errors", users=users)
    if ok:
        print(f"[info] price error from {feed} history: {title[:80]} ${price} vs 30-day low ${low}")
        notify("price-errors", [{**it, "title": title, "pct": pct, "color": 0xE53935}])
    return ok


def notify(feed, items):
    """Send new deals to the Aurix bot, which DMs members whose /alerts or /watch match.
    items: dicts with title, url, price, pct, text (searchable), image, extra, color.
    Also records each item's price so a later price far below it is caught as a price error.
    Never raises: personal alerts are a bonus, the channel post already went out."""
    items = [i for i in items if i.get("title")]
    try:
        from price_history import observe
        observe(feed, items, post=lambda it, low, pct, why: _post_price_error(feed, it, low, pct, why))
    except Exception as e:  # noqa: BLE001
        print(f"[warn] price history ({feed}): {e}")
    token = os.environ.get("APIFY_TOKEN")
    if not token or not items:
        return
    key = hashlib.sha256(("aurix:" + token).encode()).hexdigest()[:24]
    for i in items:
        i["text"] = (i.get("text") or i["title"]).lower()
    try:
        req = urllib.request.Request(
            NOTIFY_URL, data=json.dumps({"feed": feed, "items": items[:40]}).encode(), method="POST",
            headers={"Content-Type": "application/json", "User-Agent": UA, "X-Aurix-Key": key})
        with urllib.request.urlopen(req, timeout=30) as r:
            print(f"[info] alerts DMs for {feed}: {r.read().decode()[:80]}")
    except Exception as e:
        print(f"[warn] alerts notify ({feed}): {e}")


# ---- location helpers (clearance + local flips) ----
def km(a_lat, a_lon, b_lat, b_lon):
    import math
    p = math.pi / 180
    h = (math.sin((b_lat - a_lat) * p / 2) ** 2 +
         math.cos(a_lat * p) * math.cos(b_lat * p) * math.sin((b_lon - a_lon) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(h))


_ZIP = {}


def zip_point(z):
    """US ZIP -> (lat, lon) via the free zippopotam.us lookup (cached per run)."""
    z = str(z or "").strip()[:5]
    if not z.isdigit() or len(z) != 5:
        return None
    if z not in _ZIP:
        try:
            with urllib.request.urlopen(f"https://api.zippopotam.us/us/{z}", timeout=10) as r:
                p = json.loads(r.read().decode())["places"][0]
            _ZIP[z] = (float(p["latitude"]), float(p["longitude"]))
        except Exception:
            _ZIP[z] = None
    return _ZIP[z]


def panel_users(feed):
    """Members' saved filters for a channel panel (dict of user id -> settings)."""
    return (worker_call("/pf-users", {"feed": feed}) or {}).get("users") or {}
