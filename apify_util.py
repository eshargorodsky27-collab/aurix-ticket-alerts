"""Shared helpers for the Aurix feeds."""
import hashlib
import json
import os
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
    with urllib.request.urlopen(req, timeout=timeout + 30) as r:
        data = json.loads(r.read().decode())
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


def post_webhook(url, embed, username, content=None, role_id=None):
    body = {"username": username, "embeds": [embed],
            "allowed_mentions": {"roles": [role_id]} if role_id else {"parse": []}}
    if content:
        body["content"] = content
    data = json.dumps(body).encode()
    for _ in range(3):
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Content-Type": "application/json", "User-Agent": UA})
        try:
            urllib.request.urlopen(req, timeout=20)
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


NOTIFY_URL = os.environ.get("NOTIFY_URL", "https://aurix-stock.ethan-b55.workers.dev/notify")


def notify(feed, items):
    """Send new deals to the Aurix bot, which DMs members whose /alerts match.
    items: dicts with title, url, price, pct, text (searchable), image, extra, color.
    Never raises: personal alerts are a bonus, the channel post already went out."""
    token = os.environ.get("APIFY_TOKEN")
    items = [i for i in items if i.get("title")]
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
