#!/usr/bin/env python3
"""
Aurix travel deals: cheap flights (and hotel / cruise / vacation deals) from
The Flight Deal and Slickdeals' travel searches, posted to #flight-deals.

Free sources, no API keys. Deals leaving from the "home" cities in
travel_config.json are marked with a star and can ping a role.

Environment:
  TRAVEL_WEBHOOK_URL   Discord webhook for #flight-deals
  TRAVEL_ROLE_ID       optional role to ping for home-airport deals and error fares
"""
import html
import os
import re
import time
from datetime import datetime, timedelta, timezone

from apify_util import load_json, notify, pings_for, post_webhook, save_json
from deals import fetch, parse_feed, search_url, tag

DEFAULT_CFG = {
    "home_cities": ["New York City", "Newark", "Philadelphia"],
    "home_words": ["new york", "new jersey", "newark", "philadelphia", "jfk", "ewr", "laguardia", "nyc"],
    "slickdeals_searches": ["airfare", "error fare", "round trip flight", "hotel deal", "cruise"],
    "travel_words": ["airfare", "flight", "round trip", "roundtrip", "nonstop", "one way",
                     "error fare", "hotel", "resort", "cruise", "vacation", "airline", "points"],
    "exclude": ["sweepstakes", "giveaway", "luggage", "suitcase", "backpack"],
    "max_age_hours": 12,
    "max_posts_per_run": 12,
}

ERROR_FARE = re.compile(r"error fare|mistake fare|price (mistake|error)|glitch", re.I)


def flight_deal_items():
    xml = fetch("https://www.theflightdeal.com/feed/")
    out = []
    for block in re.findall(r"<item>(.*?)</item>", xml, re.S):
        title = html.unescape(tag(block, "title"))
        cats = [html.unescape(c.replace("<![CDATA[", "").replace("]]>", "")).strip()
                for c in re.findall(r"<category>(.*?)</category>", block, re.S)]
        img = re.search(r'<img[^>]+src="([^"]+)"', block)
        try:
            from email.utils import parsedate_to_datetime
            when = parsedate_to_datetime(tag(block, "pubDate"))
        except Exception:
            when = None
        link = html.unescape(tag(block, "link"))
        out.append({"id": "tfd|" + link, "title": title, "link": link, "when": when,
                    "image": img.group(1) if img else None, "cities": cats,
                    "source": "The Flight Deal", "desc": ""})
    return out


def slickdeals_items(cfg):
    out = {}
    for q in cfg["slickdeals_searches"]:
        try:
            for d in parse_feed(fetch(search_url(q))):
                d["source"] = "Slickdeals"
                d["cities"] = []
                out.setdefault("sd|" + d["id"], {**d, "id": "sd|" + d["id"]})
        except Exception as e:
            print(f"[warn] slickdeals '{q}': {e}")
        time.sleep(1)
    words = [w.lower() for w in cfg["travel_words"]]
    keep = []
    for d in out.values():
        t = d["title"].lower()
        if any(w in t for w in words):
            keep.append(d)
    return keep


def build_embed(d, home):
    price = re.search(r"\$\s?\d[\d,]*", d["title"])
    lines = []
    if price:
        lines.append(f"**{price.group(0)}**")
    if d.get("cities"):
        lines.append("From: " + ", ".join(d["cities"][:3]))
    if d.get("desc"):
        lines.append(d["desc"][:250])
    prefix = "🚨 ERROR FARE · " if ERROR_FARE.search(d["title"]) else ("⭐ " if home else "✈️ ")
    e = {
        "title": (prefix + d["title"])[:256],
        "url": d["link"],
        "description": "\n".join(lines),
        "color": 0x0EA5E9 if not home else 0xFACC15,
        "footer": {"text": f"{d['source']} · fares change fast, book soon and check the dates"},
    }
    if d.get("when"):
        e["timestamp"] = d["when"].isoformat()
    if d.get("image"):
        e["thumbnail"] = {"url": d["image"]}
    return e


def flight_item(d):
    p = re.search(r"\$\s?(\d[\d,]*)", d["title"])
    return {"title": d["title"], "url": d["link"], "image": d.get("image"),
            "price": float(p.group(1).replace(",", "")) if p else None,
            "text": d["title"] + " from: " + ", ".join(d.get("cities", [])),
            "extra": ("From " + ", ".join(d["cities"][:3])) if d.get("cities") else "",
            "color": 0x0EA5E9}


def main():
    cfg = {**DEFAULT_CFG, **load_json("travel_config.json", {})}
    state = load_json("travel_state.json", {"posted": {}})
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=cfg["max_age_hours"])

    items = []
    try:
        items += flight_deal_items()
    except Exception as e:
        print(f"[warn] The Flight Deal: {e}")
    items += slickdeals_items(cfg)

    excl = [x.lower() for x in cfg["exclude"]]
    homes = [c.lower() for c in cfg["home_cities"]]
    fresh = []
    for d in items:
        if d["id"] in state["posted"] or (d.get("when") and d["when"] < cutoff):
            continue
        if any(x in d["title"].lower() for x in excl):
            continue
        d["home"] = any(c.lower() in homes for c in d.get("cities", [])) or \
            any(h in d["title"].lower() for h in [w.lower() for w in cfg.get("home_words", [])])
        fresh.append(d)
    fresh.sort(key=lambda d: (not ERROR_FARE.search(d["title"]), not d["home"],
                              -(d["when"].timestamp() if d.get("when") else 0)))
    fresh = fresh[:cfg["max_posts_per_run"]]
    print(f"[info] {len(items)} travel items, {len(fresh)} new")

    webhook = os.environ.get("TRAVEL_WEBHOOK_URL")
    role = os.environ.get("TRAVEL_ROLE_ID") or None
    sent = []
    order = list(reversed(fresh))  # oldest first so the newest ends up at the bottom
    users = pings_for("flights", [flight_item(d) for d in order]) if webhook else [[] for _ in order]
    for d, who in zip(order, users):
        if not webhook:
            print("  WOULD POST:", ("⭐ " if d["home"] else "") + d["title"][:90])
            continue
        ping = role and (d["home"] or ERROR_FARE.search(d["title"]))
        if post_webhook(webhook, build_embed(d, d["home"]), "Aurix Flight Deals",
                        f"<@&{role}>" if ping else None, role if ping else None, users=who):
            state["posted"][d["id"]] = now.isoformat()
            sent.append(d)
        time.sleep(1)
    if sent:
        notify("flights", [flight_item(d) for d in sent])

    keep = now - timedelta(days=14)
    state["posted"] = {k: v for k, v in state["posted"].items()
                       if datetime.fromisoformat(v) > keep}
    if webhook:
        save_json("travel_state.json", state)


if __name__ == "__main__":
    main()
