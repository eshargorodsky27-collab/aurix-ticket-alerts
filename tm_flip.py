#!/usr/bin/env python3
"""
Aurix ticket flip finder (no Ticketmaster API key needed).

1. Vivid Seats (Apify: jamhimself/vividseats-events-scraper) gives each upcoming
   event's resale market: lowest / median price, tickets listed, and its
   presale + on-sale dates.
2. For the hottest events, Ticketmaster (Apify: lentic_clockss/ticketmaster-scraper)
   gives the lowest price on Ticketmaster's primary sale, used as face value.
3. Flip potential = what a ticket resells for after ~15% seller fees, minus face.

Posts to #presale-alerts (DISCORD_WEBHOOK_URL), at most once per event per week.

Environment: APIFY_TOKEN, DISCORD_WEBHOOK_URL, DISCORD_ROLE_ID (optional ping on HOT)
Usage: python3 tm_flip.py [--dry-run] [--raw]
"""
import argparse
import os
import re
from datetime import datetime, timedelta, timezone

from apify_util import first, load_json, money, post_webhook, run_actor, save_json

DEFAULT_CFG = {
    "vivid_pages": ["https://www.vividseats.com/concerts", "https://www.vividseats.com/sports"],
    "vivid_max_per_page": 25,
    "check_face_top": 8,
    "seller_fee": 0.15,
    "min_median": 80,
    "hot_margin_pct": 60,
    "max_posts": 6,
}


def parse_dt(v):
    if not v:
        return None
    try:
        s = str(v).replace("Z", "+00:00")
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def face_value(ev, raw):
    """Look the event up on Ticketmaster and return its lowest primary price."""
    perf = ev.get("performers")
    q = (perf[0] if isinstance(perf, list) and perf else None) or ev.get("name")
    if isinstance(q, dict):
        q = first(q, "name", default=ev.get("name"))
    try:
        rows = run_actor("lentic_clockss/ticketmaster-scraper", {
            "mode": "search", "query": str(q)[:60], "market": "us", "maxResults": 5,
            "detailLevel": "fast", "enrichDetails": False}, timeout=120)
    except Exception as e:
        print(f"  [warn] TM lookup {q}: {e}")
        return None, None
    if raw:
        print("  TM RAW:", str(rows[:1])[:600])
    day = str(ev.get("localDate") or "")[:10]
    venue = norm(ev.get("venueName"))
    for r in rows:
        if str(first(r, "datetimeLocal", default=""))[:10] != day:
            continue
        if venue and norm(first(r, "venueName"))[:6] not in venue and venue[:6] not in norm(first(r, "venueName")):
            continue
        if first(r, "inventorySystem") == "TMR":   # resale-only on TM, no face value
            return None, first(r, "url")
        return money(first(r, "lowestPrice")), first(r, "url")
    return None, None


def build_embed(ev, face, tm_url, cfg, now):
    median = money(ev.get("medianPrice"))
    low = money(ev.get("minPrice"))
    net = median * (1 - cfg["seller_fee"]) if median else None
    lines = [f"📅 {str(ev.get('localDate') or '')[:16].replace('T', ' ')} · {ev.get('venueName', '')}, "
             f"{ev.get('venueCity', '')} {ev.get('venueState', '')}".strip()]
    lines.append(f"Resale: median **${median:,.0f}**" + (f" · lowest ${low:,.0f}" if low else "")
                 + (f" · {ev.get('ticketCount')} tickets listed" if ev.get("ticketCount") else ""))
    margin_pct = None
    if face and net:
        margin = net - face
        margin_pct = margin / face * 100
        lines.append(f"Face value from **${face:,.0f}** → about **{'+' if margin >= 0 else ''}${margin:,.0f}** "
                     f"per ticket after {int(cfg['seller_fee'] * 100)}% seller fees ({margin_pct:+.0f}%)")
    else:
        lines.append("Face value: not on Ticketmaster's primary sale right now")
    for label, key in (("Presale", "presale1Date"), ("Presale 2", "presale2Date"), ("On sale", "onsaleDate")):
        d = parse_dt(ev.get(key))
        if d and d > now:
            lines.append(f"⏰ {label}: <t:{int(d.timestamp())}:F> (<t:{int(d.timestamp())}:R>)")
    hot = margin_pct is not None and margin_pct >= cfg["hot_margin_pct"]
    tag = "🔥 HOT FLIP" if hot else ("💰 FLIP WATCH" if margin_pct and margin_pct > 15 else "📊 RESALE CHECK")
    links = f"[Resale on Vivid Seats]({ev.get('url')})" + (f" · [Ticketmaster]({tm_url})" if tm_url else "")
    lines.append(links)
    return {
        "title": f"{tag} · {ev.get('name', 'Event')}"[:256],
        "url": tm_url or ev.get("url"),
        "description": "\n".join(lines),
        "color": 0xEF4444 if hot else (0xF59E0B if tag.startswith("💰") else 0x64748B),
        "footer": {"text": "Resale prices move fast and are not guaranteed. Check the event's transfer and resale rules before buying."},
    }, hot


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--raw", action="store_true")
    args = ap.parse_args()
    cfg = {**DEFAULT_CFG, **load_json("flip_config.json", {})}
    state = load_json("flip_state.json", {"posted": {}})
    if not os.environ.get("APIFY_TOKEN"):
        print("[skip] APIFY_TOKEN is not set yet")
        return
    now = datetime.now(timezone.utc)

    events = []
    try:
        events = run_actor("jamhimself/vividseats-events-scraper", {
            "startUrls": [{"url": u} for u in cfg["vivid_pages"]],
            "maxResults": cfg["vivid_max_per_page"] * len(cfg["vivid_pages"])}, timeout=280)
    except Exception as e:
        print(f"[warn] Vivid Seats: {e}")
    if args.raw and events:
        print("VIVID RAW:", str(events[0])[:1200])
    print(f"[info] {len(events)} Vivid Seats events")

    cands = []
    for ev in events:
        d = parse_dt(ev.get("utcDate") or ev.get("localDate"))
        med = money(ev.get("medianPrice"))
        key = str(ev.get("eventId") or ev.get("url"))
        last = state["posted"].get(key)
        if last and datetime.fromisoformat(last) > now - timedelta(days=7):
            continue
        if not med or med < cfg["min_median"] or (d and d < now):
            continue
        ev["_key"] = key
        cands.append(ev)
    # hottest first: high median + many tickets moving
    cands.sort(key=lambda e: -(money(e.get("medianPrice")) or 0))
    cands = cands[:cfg["check_face_top"]]

    posts = []
    for ev in cands:
        face, tm_url = face_value(ev, args.raw)
        embed, hot = build_embed(ev, face, tm_url, cfg, now)
        posts.append((hot, embed, ev))
    posts.sort(key=lambda p: not p[0])
    posts = posts[:cfg["max_posts"]]

    webhook = os.environ.get("DISCORD_WEBHOOK_URL")
    role = os.environ.get("DISCORD_ROLE_ID") or None
    for hot, embed, ev in posts:
        if args.dry_run or not webhook:
            print("  WOULD POST:", embed["title"], "|", embed["description"].split("\n")[2][:120])
            continue
        if post_webhook(webhook, embed, "Aurix Flip Finder",
                        f"<@&{role}> hot flip" if (hot and role) else None, role if hot else None):
            state["posted"][ev["_key"]] = now.isoformat()
    state["posted"] = {k: v for k, v in state["posted"].items()
                       if datetime.fromisoformat(v) > now - timedelta(days=30)}
    if not args.dry_run:
        save_json("flip_state.json", state)


if __name__ == "__main__":
    main()
