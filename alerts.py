#!/usr/bin/env python3
"""
Aurix Ticket Alerts
Pulls upcoming presales from the Ticketmaster Discovery API, scores them for
flip potential, and posts alerts to Discord through a webhook.

Env vars:
  TM_API_KEY            Ticketmaster Discovery API key (free: developer.ticketmaster.com)
  DISCORD_WEBHOOK_URL   Webhook for #presale-alerts
  DISCORD_ROLE_ID       (optional) role to ping on HOT alerts, e.g. your Premium role id

Usage:
  python3 alerts.py                 # normal run (posts to Discord)
  python3 alerts.py --dry-run       # print what would be posted
  python3 alerts.py --mock file.json --dry-run   # use a saved API response
"""
from apify_util import AVATAR
import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
TM_URL = "https://app.ticketmaster.com/discovery/v2/events.json"

PLAYOFF_WORDS = ["playoff", "finals", "world series", "super bowl", "championship",
                 "stanley cup", "all-star", "wildcard", "wild card", "conference"]


def load_json(name, default):
    p = HERE / name
    if not p.exists():
        return default
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_json(name, data):
    with open(HERE / name, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")


def parse_dt(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def http_get_json(url):
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "aurix-ticket-alerts/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_events(api_key, cfg):
    """Events whose public on-sale is today or later, sorted by on-sale date."""
    events = {}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for country in cfg["countries"]:
        for segment in cfg["segments"]:
            for page in range(cfg["max_pages"]):
                params = {
                    "apikey": api_key,
                    "countryCode": country,
                    "segmentName": segment,
                    "onsaleOnAfterStartDate": today,
                    "sort": "onSaleStartDate,asc",
                    "size": 200,
                    "page": page,
                }
                url = TM_URL + "?" + urllib.parse.urlencode(params)
                try:
                    data = http_get_json(url)
                except Exception as e:  # noqa: BLE001
                    print(f"[warn] Ticketmaster request failed ({segment} p{page}): {e}", file=sys.stderr)
                    break
                batch = data.get("_embedded", {}).get("events", [])
                for ev in batch:
                    events[ev["id"]] = ev
                total_pages = data.get("page", {}).get("totalPages", 0)
                time.sleep(0.25)  # stay under 5 req/sec
                if page + 1 >= total_pages:
                    break
    return list(events.values())


def attraction_names(ev):
    return [a.get("name", "") for a in ev.get("_embedded", {}).get("attractions", [])]


def venue_info(ev):
    vs = ev.get("_embedded", {}).get("venues", [])
    if not vs:
        return "TBA"
    v = vs[0]
    city = v.get("city", {}).get("name", "")
    state = v.get("state", {}).get("stateCode", "")
    loc = ", ".join(x for x in [city, state] if x)
    return f"{v.get('name', 'Venue')} — {loc}" if loc else v.get("name", "Venue")


def best_image(ev):
    imgs = [i for i in ev.get("images", []) if i.get("ratio") == "16_9"] or ev.get("images", [])
    if not imgs:
        return None
    return max(imgs, key=lambda i: i.get("width", 0)).get("url")


def price_text(ev):
    pr = ev.get("priceRanges") or []
    if not pr:
        return None, None
    lo = min(p.get("min", 0) for p in pr)
    hi = max(p.get("max", 0) for p in pr)
    cur = pr[0].get("currency", "USD")
    sym = "$" if cur == "USD" else cur + " "
    return f"{sym}{lo:,.0f} – {sym}{hi:,.0f}", hi


def score_event(ev, watchlist, tour_counts):
    """Rough flip-potential score. Higher = more demand signals."""
    score, reasons = 0, []
    names = [ev.get("name", "")] + attraction_names(ev)
    blob = " ".join(names).lower()

    hits = [w for w in watchlist if w.lower() in blob]
    if hits:
        score += 4
        reasons.append(f"watchlist: {hits[0]}")

    n_pre = len(ev.get("sales", {}).get("presales", []))
    if n_pre >= 3:
        score += 2
        reasons.append(f"{n_pre} presale windows")
    elif n_pre == 2:
        score += 1
        reasons.append("2 presale windows")

    if any(w in blob for w in PLAYOFF_WORDS):
        score += 3
        reasons.append("playoff/championship")

    _, hi = price_text(ev)
    if hi and hi >= 200:
        score += 1
        reasons.append(f"face value up to ${hi:,.0f}")

    for a in attraction_names(ev)[:1]:
        if tour_counts.get(a, 0) >= 8:
            score += 1
            reasons.append(f"big tour ({tour_counts[a]} dates on sale)")

    return score, reasons


def tier(score):
    if score >= 5:
        return "🔥 HOT FLIP", 0xFF4500
    if score >= 3:
        return "💰 FLIP WATCH", 0xF5B700
    return "🎟️ PRESALE", 0x5865F2


def match_code(presale_name, codes):
    """codes.json: {"codes": {"pattern": "CODE or how-to"}} — case-insensitive substring."""
    pn = (presale_name or "").lower()
    for pattern, value in codes.get("codes", {}).items():
        if pattern.lower() in pn:
            return value
    for pattern, value in codes.get("how_to", {}).items():
        if pattern.lower() in pn:
            return value
    return None


def ts(dt, style="F"):
    return f"<t:{int(dt.timestamp())}:{style}>"


def build_embed(ev, presale, score, reasons, kind, codes):
    label, color = tier(score)
    start = parse_dt(presale.get("startDateTime"))
    end = parse_dt(presale.get("endDateTime"))
    ev_date = ev.get("dates", {}).get("start", {})
    when = ev_date.get("dateTime")
    when_txt = ts(parse_dt(when), "f") if when else ev_date.get("localDate", "TBA")
    prices, _ = price_text(ev)
    code = match_code(presale.get("name"), codes)
    public = parse_dt(ev.get("sales", {}).get("public", {}).get("startDateTime"))

    title_prefix = "⏰ STARTING SOON · " if kind == "soon" else ""
    fields = [
        {"name": "Presale", "value": presale.get("name", "Presale")[:256], "inline": True},
        {"name": "Starts", "value": f"{ts(start)}\n{ts(start, 'R')}" if start else "TBA", "inline": True},
        {"name": "Ends", "value": ts(end, "f") if end else "—", "inline": True},
        {"name": "Event date", "value": when_txt, "inline": True},
        {"name": "Venue", "value": venue_info(ev)[:256], "inline": True},
    ]
    if public:
        fields.append({"name": "Public on-sale", "value": ts(public, "f"), "inline": True})
    if prices:
        fields.append({"name": "Face value", "value": prices, "inline": True})
    fields.append({"name": "Code / access",
                   "value": (f"`{code}`" if code and " " not in code else code) or
                            "No code on file. Check the presale page or #presale-codes.",
                   "inline": False})
    fields.append({"name": f"{label} · score {score}",
                   "value": ", ".join(reasons) if reasons else "standard presale",
                   "inline": False})

    embed = {
        "title": (title_prefix + ev.get("name", "Event"))[:256],
        "url": presale.get("url") or ev.get("url"),
        "color": color,
        "fields": fields,
        "footer": {"text": "Aurix · Ticket Alerts · data: Ticketmaster · New to presales? Read the ticket guide in #guides"},
    }
    if not embed["url"]:
        del embed["url"]
    img = best_image(ev)
    if img:
        embed["thumbnail"] = {"url": img}
    return embed


def post_webhook(url, embeds, content=None, role_id=None):
    payload = {"username": "Aurix Tickets", "avatar_url": AVATAR, "embeds": embeds}
    if content:
        payload["content"] = content
    payload["allowed_mentions"] = {"roles": [role_id]} if role_id else {"parse": []}
    body = json.dumps(payload).encode("utf-8")
    for attempt in range(3):
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "User-Agent": "aurix-ticket-alerts/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=30):
                return True
        except urllib.error.HTTPError as e:
            if e.code == 429:
                retry = float(json.loads(e.read().decode() or "{}").get("retry_after", 2))
                time.sleep(retry + 0.5)
                continue
            print(f"[warn] webhook HTTP {e.code}: {e.read()[:200]!r}", file=sys.stderr)
            return False
        except Exception as e:  # noqa: BLE001
            print(f"[warn] webhook failed: {e}", file=sys.stderr)
            time.sleep(2)
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--mock", help="path to a saved Discovery API events response")
    args = ap.parse_args()

    cfg = {"countries": ["US"], "segments": ["Music", "Sports"], "max_pages": 5,
           "announce_hours": 72, "reminder_minutes": 30, "min_score": 2,
           "always_post_watchlist": True}
    cfg.update(load_json("config.json", {}))
    watchlist = load_json("watchlist.json", {"names": []}).get("names", [])
    codes = load_json("codes.json", {})
    state = load_json("state.json", {"posted": {}})

    now = datetime.now(timezone.utc)

    if args.mock:
        with open(args.mock, encoding="utf-8") as f:
            events = json.load(f).get("_embedded", {}).get("events", [])
    else:
        key = os.environ.get("TM_API_KEY")
        if not key:
            print("[skip] TM_API_KEY is not set yet - skipping presale check")
            return
        events = fetch_events(key, cfg)
    print(f"[info] {len(events)} events with upcoming on-sales")

    tour_counts = {}
    for ev in events:
        for a in attraction_names(ev)[:1]:
            tour_counts[a] = tour_counts.get(a, 0) + 1

    to_post = []  # (sort_time, kind, embed, hot)
    announce_until = now + timedelta(hours=cfg["announce_hours"])
    remind_until = now + timedelta(minutes=cfg["reminder_minutes"])

    for ev in events:
        presales = ev.get("sales", {}).get("presales", [])
        if not presales:
            continue
        score, reasons = score_event(ev, watchlist, tour_counts)
        on_watch = any("watchlist" in r for r in reasons)
        if score < cfg["min_score"] and not (on_watch and cfg["always_post_watchlist"]):
            continue
        for p in presales:
            start = parse_dt(p.get("startDateTime"))
            end = parse_dt(p.get("endDateTime"))
            if not start or (end and end < now):
                continue
            base = f"{ev['id']}|{p.get('name', '')}|{p.get('startDateTime', '')}"
            if now <= start <= announce_until and base + "|new" not in state["posted"]:
                to_post.append((start, "new", build_embed(ev, p, score, reasons, "new", codes), score >= 5))
                state["posted"][base + "|new"] = now.isoformat()
            if now <= start <= remind_until and base + "|soon" not in state["posted"]:
                to_post.append((start, "soon", build_embed(ev, p, score, reasons, "soon", codes), score >= 5))
                state["posted"][base + "|soon"] = now.isoformat()

    to_post.sort(key=lambda x: x[0])
    print(f"[info] {len(to_post)} alerts to post")

    webhook = os.environ.get("DISCORD_WEBHOOK_URL")
    role_id = os.environ.get("DISCORD_ROLE_ID") or None
    if not args.dry_run and not webhook:
        print("[skip] DISCORD_WEBHOOK_URL is not set")
        return

    for _, kind, embed, hot in to_post:
        content = None
        if hot and role_id and kind == "soon":
            content = f"<@&{role_id}> hot presale starting soon"
        if args.dry_run:
            print(json.dumps({"kind": kind, "content": content, "embed": embed}, indent=2))
            continue
        post_webhook(webhook, [embed], content, role_id if content else None)
        time.sleep(1.2)  # gentle on Discord rate limits

    # forget entries older than 14 days so state.json stays small
    cutoff = now - timedelta(days=14)
    state["posted"] = {k: v for k, v in state["posted"].items()
                       if (parse_dt(v) or now) >= cutoff}
    if not args.dry_run:
        save_json("state.json", state)


if __name__ == "__main__":
    main()
