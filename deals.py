#!/usr/bin/env python3
"""
Aurix price-error alerts (Slickdeals).

Reads Slickdeals' public RSS search feeds, keeps only posts that are
reported as a price mistake / pricing error / glitch, and posts them to a
Discord channel through a webhook. Already-posted deals are remembered in
deals_state.json so nothing is posted twice.

Environment:
  PRICE_ERRORS_WEBHOOK_URL  Discord webhook for #price-errors (required)
  PRICE_ERRORS_ROLE_ID      optional role to ping on big errors

  PRICE_ERRORS_EVERY_SEC    seconds between checks in --loop mode (default 30, min 15)
  PRICE_ERRORS_LOOP_MIN     how long one --loop run lasts before it exits (default 30)

Speed: on the server this runs with --loop, reading every search at once each cycle and
posting each new error the moment it's found. Members' DMs and pings ride alongside in the
background so they never hold up the next post. Each post logs a [timing] line (seconds from
listing to post) and the last 50 are kept in deals_state.json under "timing".

Usage:
  python3 deals.py                  # one check (GitHub Actions backup)
  python3 deals.py --loop           # keep checking every 30s for 30 min (the server's mode)
  python3 deals.py --dry-run        # print what would be posted, post nothing
"""
from apify_util import AVATAR
import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

UA = "Mozilla/5.0 (compatible; AurixDealsBot/1.0)"

DEFAULT_CFG = {
    "searches": ["price mistake", "price error", "pricing error", "glitch", "PM"],
    "max_age_hours": 24,
    "min_thumbs": -5,
    "ping_thumbs": 25,
    "max_posts_per_run": 8,
    "exclude": [],
}

# Phrases that mean "this is a price error", not just a good sale.
STRONG = re.compile(
    r"price\s*(mistake|error|mizsteak|mistak|glitch)"
    r"|pricing\s*(error|mistake|glitch)"
    r"|\b(app|site|checkout|promo|coupon|cart|stacking)\s+glitch"
    r"|glitch(ed)?\s+(price|deal|pricing)"
    r"|[\(\[]\s*(ymmv\s*[,/]?\s*)?(possible\s+)?pm\s*[\)\]]"
    r"|\bpossible\s+pm\b|\bpm\s*\?|\bYMMV\s+PM\b",
    re.I,
)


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


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def tag(block, name):
    m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", block, re.S)
    if not m:
        return ""
    v = m.group(1).strip()
    if v.startswith("<![CDATA["):
        v = v[9:-3]
    return v.strip()


def strip_html(s):
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"\[[a-z0-9.\-]+\.(com|net|org|co)\]", "", s)  # "[amazon.com]"
    return re.sub(r"[ \t]+", " ", s).strip()


def parse_feed(xml):
    items = []
    for block in re.findall(r"<item>(.*?)</item>", xml, re.S):
        content = tag(block, "content:encoded")
        guid = tag(block, "guid") or tag(block, "link")
        score = re.search(r"Thumb Score:\s*([+-]?\d+)", content)
        img = re.search(r'<img src="([^"]+)"', content)
        store = re.search(r'data-store-slug="([^"]+)"', content)
        try:
            when = parsedate_to_datetime(tag(block, "pubDate"))
        except (TypeError, ValueError):
            when = None
        link = html.unescape(tag(block, "link")).split("?")[0]
        items.append({
            "id": re.sub(r"\D", "", guid) or guid,
            "title": html.unescape(tag(block, "title")),
            "link": link,
            "desc": strip_html(tag(block, "description")),
            "score": int(score.group(1)) if score else 0,
            "image": img.group(1) if img else None,
            "store": store.group(1).replace("-", " ").title() if store else None,
            "when": when,
        })
    return items


def search_url(q):
    return "https://slickdeals.net/newsearch.php?" + urllib.parse.urlencode(
        {"q": q, "searcharea": "deals", "searchin": "first", "rss": 1})


def price_in(title):
    m = re.search(r"\$\s?\d[\d,]*(\.\d{2})?", title)
    return m.group(0).replace(" ", "") if m else None


RISKY_STORES = ("walmart", "target", "best buy", "newegg", "dell", "hp", "lenovo", "samsung", "kohl", "macy")


def cancel_risk(d):
    """Rough cancel-risk estimate for a price error, with the reasons, so members can decide fast.
    Based on how deep the cut is, who sells it, and how the deal works."""
    text = f"{d['title']} {d['desc']}".lower()
    score, why = 0, []
    now_p = price_in(d["title"])
    was = re.search(r"(?:was|reg(?:ularly)?|list(?:ed)?|orig(?:inally)?)\.?:?\s*\$\s?(\d[\d,]*(?:\.\d{2})?)", text)
    pct = re.search(r"(\d{2})\s?%\s?off", text)
    off = None
    if now_p and was:
        a, b = float(now_p.strip("$").replace(",", "")), float(was.group(1).replace(",", ""))
        off = round((1 - a / b) * 100) if b > a > 0 else None
    elif pct:
        off = int(pct.group(1))
    if off is not None and off >= 90:
        score += 2
        why.append(f"{off}% off is extreme")
    elif off is not None and off >= 70:
        score += 1
        why.append(f"{off}% off")
    if re.search(r"third[- ]party|3rd[- ]party|marketplace seller|sold by (?!amazon)", text):
        score += 2
        why.append("third-party seller")
    store = (d.get("store") or "").lower()
    if any(s in store or s in text[:80] for s in RISKY_STORES):
        score += 1
        why.append(f"{d.get('store') or 'this store'} often cancels pricing errors")
    if re.search(r"coupon|promo code|stack|glitch", text):
        score += 1
        why.append("needs a code or stacking trick")
    if re.search(r"ymmv|in[- ]store only|select stores", text):
        why.append("in-store / varies by location")
    level = "🔴 High" if score >= 3 else ("🟡 Medium" if score == 2 else "🟢 Lower")
    return level, why


def build_embed(d, now):
    age = now - d["when"] if d["when"] else None
    age_txt = ""
    if age is not None:
        mins = int(age.total_seconds() // 60)
        age_txt = f"{mins} min ago" if mins < 60 else f"{mins // 60} hr ago"
    desc = d["desc"]
    if len(desc) > 350:
        desc = desc[:347].rsplit(" ", 1)[0] + "..."
    fields = []
    p = price_in(d["title"])
    if p:
        fields.append({"name": "Price", "value": p, "inline": True})
    if d["store"]:
        fields.append({"name": "Store", "value": d["store"], "inline": True})
    fields.append({"name": "Thumbs", "value": f"{d['score']:+d}", "inline": True})
    if d["when"]:
        fields.append({"name": "Found", "value": f"<t:{int(d['when'].timestamp())}:R>", "inline": True})
    elif age_txt:
        fields.append({"name": "Found", "value": age_txt, "inline": True})
    level, why = cancel_risk(d)
    fields.append({"name": "Cancel risk (estimate)", "value": level + (f": {', '.join(why)}" if why else ""), "inline": False})
    e = {
        "title": ("🚨 " + d["title"])[:256],
        "url": d["link"],
        "description": desc,
        "color": 0xE53935,
        "fields": fields,
        "footer": {"text": "Order fast, use a card (not gift card/store credit), don't contact support, and expect some to cancel. Guide: #guides"},
    }
    if d["when"]:
        e["timestamp"] = d["when"].isoformat()
    if d["image"]:
        e["thumbnail"] = {"url": d["image"]}
    return e


def post(url, embed, content=None, role_id=None, users=None, background=None):
    """Post the alert to the channel first. The follow-up work (members' DMs, the free-preview
    queue) runs in `background` when given, so the next alert never waits on it."""
    asked = users
    users = [str(u) for u in (users or []) if str(u).isdigit()][:50]
    if users:
        content = " ".join(x for x in [content, " ".join(f"<@{u}>" for u in users)] if x)
    body = {"username": "Aurix Price Errors", "avatar_url": AVATAR, "embeds": [embed]}
    if content:
        body["content"] = content
    body["allowed_mentions"] = {"parse": [], "roles": [role_id] if role_id else [], "users": users}
    data = json.dumps(body).encode()
    for _ in range(3):
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Content-Type": "application/json", "User-Agent": UA})
        try:
            urllib.request.urlopen(req, timeout=20)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(float(e.headers.get("Retry-After", 2)) + 0.5)
                continue
            print(f"[error] Discord {e.code}: {e.read()[:200]}")
            return False
        except Exception as e:  # network blip: try again
            print(f"[warn] Discord post: {e}")
            time.sleep(1)
            continue

        def after():
            from apify_util import send_dms, worker_call
            send_dms(asked, embed)
            worker_call("/preview", {"embed": embed, "source": "price-errors"}, timeout=15)
        if background:
            background.submit(after)
        else:
            after()
        return True
    return False


def notify_item(d):
    p = price_in(d["title"])
    return {"title": d["title"], "url": d["link"], "image": d["image"],
            "price": float(p.replace("$", "").replace(",", "")) if p else None,
            "text": d["title"] + " " + (d["store"] or ""), "extra": d["store"] or "", "color": 0xE53935}


class Fetcher:
    """Reads every search feed at once (one slow feed never holds up the others) and backs a
    feed off for a few minutes if the site starts refusing it."""

    def __init__(self, searches):
        self.searches = list(searches)
        self.backoff = {}  # query -> unix time it may be tried again

    def run(self, pool):
        now = time.time()
        live = [q for q in self.searches if self.backoff.get(q, 0) <= now]
        found = {}
        futs = {pool.submit(lambda q=q: parse_feed(fetch(search_url(q)))): q for q in live}
        for fut, q in futs.items():
            try:
                for d in fut.result(timeout=30):
                    found.setdefault(d["id"], d)
            except urllib.error.HTTPError as e:
                if e.code in (403, 429, 503):
                    self.backoff[q] = now + 300
                    print(f"[warn] search '{q}' refused ({e.code}), pausing it 5 min")
                else:
                    print(f"[warn] search '{q}' failed: {e}")
            except Exception as e:  # one bad feed shouldn't stop the run
                print(f"[warn] search '{q}' failed: {e}")
        return found


def pick_new(found, state, cfg, now):
    cutoff = now - timedelta(hours=cfg["max_age_hours"])
    exclude = [x.lower() for x in cfg["exclude"]]
    hits = []
    for d in found.values():
        text = d["title"] + " " + d["desc"]
        if d["id"] in state["posted"]:
            continue
        if not STRONG.search(text):
            continue
        if d["when"] and d["when"] < cutoff:
            continue
        if d["score"] < cfg["min_thumbs"]:
            continue
        if any(x in text.lower() for x in exclude):
            continue
        hits.append(d)
    hits.sort(key=lambda d: d["when"] or now)
    return hits[-cfg["max_posts_per_run"]:]


def check_once(fetcher, state, cfg, pool, bg, webhook, role, dry_run, match_timeout=20):
    """One pass: read the feeds, post anything new right away. Returns the deals posted."""
    started = datetime.now(timezone.utc)
    hits = pick_new(fetcher.run(pool), state, cfg, started)
    if not hits:
        return []
    try:
        from apify_util import Pings, worker_call
        res = None if dry_run else worker_call("/match", {"feed": "errors", "items": [
            {"title": d["title"], "text": f"{d['title']} {d.get('store') or ''}", "price": None} for d in hits]},
            timeout=match_timeout)
        p, dm = (res or {}).get("pings"), (res or {}).get("dms") or []
        who = ([Pings(p[i], dm[i] if i < len(dm) else []) for i in range(len(hits))]
               if isinstance(p, list) and len(p) == len(hits) else [[] for _ in hits])
    except Exception:
        who = [[] for _ in hits]
    sent = []
    for d, users in zip(hits, who):
        now = datetime.now(timezone.utc)
        embed = build_embed(d, now)
        ping = role and d["score"] >= cfg["ping_thumbs"]
        content = f"<@&{role}> big one" if ping else None
        if dry_run:
            print("  WOULD POST:", d["title"][:90], d["link"])
            continue
        if post(webhook, embed, content, role if ping else None, users=users, background=bg):
            state["posted"][d["id"]] = now.isoformat()
            lag = int((now - d["when"]).total_seconds()) if d["when"] else None
            check = int((now - started).total_seconds())
            print(f"[timing] posted {d['id']} {lag if lag is not None else '?'}s after it was listed, "
                  f"{check}s after this check started: {d['title'][:70]}")
            if lag is not None:
                state.setdefault("timing", []).append([d["id"], lag, now.isoformat()])
                state["timing"] = state["timing"][-50:]
            sent.append(d)
            # members' /watch and /alerts DMs go out now, not after the rest of the batch
            from apify_util import notify
            bg.submit(notify, "price-errors", [notify_item(d)])
    if sent:
        keep = datetime.now(timezone.utc) - timedelta(days=14)
        state["posted"] = {k: v for k, v in state["posted"].items() if datetime.fromisoformat(v) > keep}
        save_json("deals_state.json", state)  # save after every post so a restart never repeats one
    return sent


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--loop", action="store_true",
                    help="keep checking every PRICE_ERRORS_EVERY_SEC seconds (default 30) until --minutes is up")
    ap.add_argument("--minutes", type=float, default=float(os.environ.get("PRICE_ERRORS_LOOP_MIN", "30")))
    args = ap.parse_args()

    cfg = {**DEFAULT_CFG, **load_json("deals_config.json", {})}
    state = load_json("deals_state.json", {"posted": {}})
    state.setdefault("posted", {})
    webhook = os.environ.get("PRICE_ERRORS_WEBHOOK_URL")
    role = os.environ.get("PRICE_ERRORS_ROLE_ID") or None
    if not args.dry_run and not webhook:
        print("[skip] PRICE_ERRORS_WEBHOOK_URL is not set")
        return
    every = max(15, int(os.environ.get("PRICE_ERRORS_EVERY_SEC", cfg.get("every_seconds", 30))))
    fetcher = Fetcher(cfg["searches"])
    end = time.time() + args.minutes * 60
    with ThreadPoolExecutor(max_workers=len(cfg["searches"]) or 1) as pool, ThreadPoolExecutor(max_workers=4) as bg:
        while True:
            t0 = time.time()
            sent = check_once(fetcher, state, cfg, pool, bg, webhook, role, args.dry_run,
                              match_timeout=4 if args.loop else 20)
            print(f"[info] check took {time.time() - t0:.1f}s, {len(sent)} posted")
            if not args.loop or time.time() + every > end:
                break
            time.sleep(max(1.0, every - (time.time() - t0)))
    lags = sorted(x[1] for x in state.get("timing", []))
    if lags:
        print(f"[info] last {len(lags)} price errors: median {lags[len(lags) // 2]}s from listing to post")
    if not args.dry_run:
        save_json("deals_state.json", state)


if __name__ == "__main__":
    sys.exit(main())
