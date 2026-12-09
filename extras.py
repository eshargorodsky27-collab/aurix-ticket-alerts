#!/usr/bin/env python3
"""
Extra free feeds for Aurix (no Apify cost). Each one posts into its own channel as the Aurix bot:

  bank      bank + credit card signup bonuses (Doctor of Credit RSS)
  class     open class-action settlements you can claim (Top Class Actions RSS)
  gov       government surplus auctions worth flipping (GSA Auctions API)
  tcg       Pokemon cards and sealed product whose price jumped or dropped (TCGCSV / TCGplayer data)
  lego      LEGO sets retiring soon (Brickset API, needs BRICKSET_API_KEY)
  ebay      new eBay listings priced well under what others ask (eBay Browse API, needs EBAY_CLIENT_ID/SECRET)
  tickets   resale price moves for watched artists (SeatGeek API, needs SEATGEEK_CLIENT_ID)

Channels and settings live in extras_config.json; what was already posted is in extras_state.json.

Usage: python3 extras.py [--only bank,class] [--dry-run]
"""
import argparse
import base64
import html
import json
import os
import re
import statistics
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from apify_util import bot_post, load_json, save_json
from deals import fetch, tag

UA = "Mozilla/5.0 (compatible; AurixBot/1.0)"
NOW = datetime.now(timezone.utc)


def get_json(url, headers=None, data=None, timeout=40):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def clean(s, n=400):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"\s*(Read More|The post .* appeared first on .*)$", "", s).strip()
    return s if len(s) <= n else s[: n - 1].rsplit(" ", 1)[0] + "…"


def rss(url):
    out = []
    for b in re.findall(r"<item>(.*?)</item>", fetch(url), re.S):
        try:
            from email.utils import parsedate_to_datetime
            when = parsedate_to_datetime(tag(b, "pubDate"))
        except (TypeError, ValueError):
            when = None
        desc = tag(b, "description")
        out.append({"id": tag(b, "guid") or tag(b, "link"), "title": html.unescape(tag(b, "title")),
                    "link": html.unescape(tag(b, "link")), "desc": clean(desc.split("<p>The post")[0]), "when": when})
    return out


class Poster:
    def __init__(self, state, dry):
        self.state, self.dry, self.sent = state, dry, 0

    def seen(self, feed, key):
        return str(key) in self.state.setdefault(feed, {})

    def post(self, feed, key, channel, embed):
        if self.dry or not channel:
            print(f"[dry] {feed}: {embed.get('title')}" + ("" if channel else "  (no channel set)"))
            ok = self.dry
        else:
            ok = bot_post(channel, embed, feed=feed, item={"title": embed.get("title"), "url": embed.get("url")})
            time.sleep(1.2)
        if ok:
            self.state.setdefault(feed, {})[str(key)] = int(time.time())
            self.sent += 1
        return ok


# ---------------------------------------------------------------- bank / card bonuses
def run_bank(cfg, P):
    c = cfg["bank"]
    n = 0
    for kind, url in c["feeds"].items():
        for it in rss(url):
            if n >= c.get("max_posts", 5) or P.seen("bank", it["id"]):
                continue
            if it["when"] and it["when"] < NOW - timedelta(days=c.get("max_age_days", 3)):
                continue
            if any(w in it["title"].lower() for w in c.get("exclude", [])):
                continue
            amount = re.search(r"\$[\d,]+(?:\.\d+)?|\b[\d,]{2,3}(?:,\d{3})?\s*(?:points|miles)\b", it["title"], re.I)
            emb = {"title": ("🏦 " if kind == "bank" else "💳 ") + it["title"][:240], "url": it["link"],
                   "color": 0x16A34A if kind == "bank" else 0x7C3AED,
                   "description": it["desc"] + f"\n\n[Full details and how to qualify]({it['link']})",
                   "fields": [{"name": "Type", "value": "Bank account bonus" if kind == "bank" else "Credit card bonus", "inline": True}]
                   + ([{"name": "Bonus", "value": amount.group(0), "inline": True}] if amount else []),
                   "footer": {"text": "18+ · read the terms before you apply · not financial advice"}}
            if P.post("bank", it["id"], c["channel_id"], emb):
                n += 1
    print(f"[bank] posted {n}")


# ---------------------------------------------------------------- class actions
def run_class(cfg, P):
    c = cfg["class"]
    n = 0
    for it in rss(c["feed"]):
        if n >= c.get("max_posts", 5) or P.seen("class", it["id"]):
            continue
        if it["when"] and it["when"] < NOW - timedelta(days=c.get("max_age_days", 4)):
            continue
        total = re.search(r"\$[\d.,]+\s?[MBK]?(?:illion)?", it["title"])
        due = re.search(r"(?:by|before|deadline[^.]{0,20}?)\s+([A-Z][a-z]{2,8}\.? \d{1,2},? \d{4})", it["desc"])
        fields = []
        if total:
            fields.append({"name": "Settlement", "value": total.group(0), "inline": True})
        if due:
            fields.append({"name": "Claim by", "value": due.group(1), "inline": True})
        emb = {"title": "⚖️ " + it["title"][:240], "url": it["link"], "color": 0xF59E0B,
               "description": f"**What it's for:** {it['desc']}\n\n[Who qualifies and how to file a claim]({it['link']})",
               "fields": fields,
               "footer": {"text": "Only claim if you truly qualify"}}
        if P.post("class", it["id"], c["channel_id"], emb):
            n += 1
    print(f"[class] posted {n}")


# ---------------------------------------------------------------- government surplus
BROKEN = re.compile(r"inoperable|not (?:working|operational|functional)|non[- ]?(?:working|operational|functional)|for parts|parts only|"
                    r"salvage|scrap|damaged|broken|cracked|missing|as[- ]is condition unknown|condition (?:is )?unknown|untested|"
                    r"not tested|unable to test|could not be tested|no power|does not power|repairs? (?:needed|required)|needs repair|"
                    r"water damage|bios lock|locked|no hard drive|hard drives? (?:have been )?removed|no charger|no battery", re.I)
MULTI = re.compile(r"\blots?\b|\bvarious\b|\bassorted\b|\bmisc|\bmixed\b|\bpallets?\b|\bqty\b|\bquantity\b|\b(?:[2-9]|\d{2,})\s*(?:ea|each|units?|pcs|pieces)\b|"
                   r"\((?:[2-9]|\d{2,})\)|\b(?:two|three|four|five|six|seven|eight|nine|ten)\b", re.I)
NEWISH = re.compile(r"\bnew in (?:the )?box\b|\bnib\b|\bunused\b|\bfactory sealed\b|\bbrand new\b|\bunopened\b", re.I)


def run_gov(cfg, P):
    """Only lots that name ONE exact model, in working order, where real eBay sold prices for the
    same condition leave clear profit at the current bid. Anything vague, broken, untested or
    multi-item is skipped: no post beats a bad post."""
    from comps import ebay_comps
    c = cfg["gov"]
    key = os.environ.get("DATA_GOV_API_KEY") or "DEMO_KEY"
    rows = get_json(f"https://api.gsa.gov/assets/gsaauctions/v2/auctions?api_key={key}&format=JSON", timeout=90).get("Results", [])
    models = [(re.compile(m["match"], re.I), m) for m in c["models"]]
    cands = []
    for r in rows:
        name = (r.get("itemName") or "").strip()
        info = clean(r.get("lotInfo"), 3000)
        lot = f"{r.get('saleNo')}-{r.get('lotNo')}"
        if P.seen("gov", lot) or r.get("auctionStatus") != "Active":
            continue
        hit = next(((rx.search(name), m) for rx, m in models if rx.search(name)), None)
        if not hit or MULTI.search(name) or BROKEN.search(name) or BROKEN.search(info):
            continue
        if MULTI.search(info[:400]):   # the description opens by saying it's several items
            continue
        try:
            end = datetime.strptime(r["aucEndDt"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except (KeyError, TypeError, ValueError):
            continue
        days = (end - NOW).days + 1
        if not 0 <= days <= c.get("ends_within_days", 5):
            continue
        m, spec = hit
        q = re.sub(r"\s+", " ", m.group(1 if m.groups() else 0)).strip().lower()
        if len(re.findall(r"\d", q)) < spec.get("min_digits", 1):
            continue                    # no model number in the title: can't price it honestly
        cond = "new" if NEWISH.search(name + " " + info) else "used"
        cands.append({"r": r, "lot": lot, "name": name, "info": info, "q": q, "cond": cond, "end": end, "days": days, "spec": spec})
    cands = cands[: c.get("max_lookups", 8)]
    print(f"[gov] {len(rows)} active lots, {len(cands)} name one exact working item")
    n = 0
    for cond in ("used", "new"):
        group = [x for x in cands if x["cond"] == cond]
        if not group:
            continue
        flt = {x["q"]: {"must": x["q"].split()} for x in group}
        comps = ebay_comps([x["q"] for x in group], condition=cond, max_results=c.get("comp_listings", 12),
                           filters=flt, max_age_days=c.get("comp_cache_days", 7))
        for x in group:
            cp = comps.get(x["q"])
            if not cp or cp["count"] < c.get("min_sales", 5):
                print(f"[gov] skip {x['name'][:50]}: not enough matching eBay {cond} sales")
                continue
            r, value = x["r"], cp["p25"]            # lower quartile: conservative on purpose
            bid = float(r.get("highBidAmount") or 0)
            ship = x["spec"].get("ship", 25)
            max_bid = value * 0.87 - ship - c.get("min_profit", 75)
            profit = value * 0.87 - ship - bid
            if max_bid <= 0 or bid > max_bid or (bid and bid > value * c.get("max_ratio", 0.5)):
                print(f"[gov] skip {x['name'][:50]}: bid ${bid:,.0f} vs eBay ${value:,.0f}, no room")
                continue
            where = ", ".join(v for v in [(r.get("propertyCity") or "").strip(), (r.get("propertyState") or "").strip()] if v)
            sold_url = ("https://www.ebay.com/sch/i.html?LH_Sold=1&LH_Complete=1&LH_ItemCondition="
                        + ("1000" if cond == "new" else "3000") + "&_nkw=" + urllib.parse.quote(x["q"]))
            emb = {"title": "🏛️ " + x["name"][:240], "url": r.get("itemDescURL"), "color": 0x0EA5E9,
                   "description": f"**{'No bids yet' if not bid else f'Current bid ${bid:,.0f}'}** · ends {x['end'].strftime('%b %d')} ({x['days']}d)\n"
                                  f"📊 {cp['count']} {cond} eBay sales of *{x['q']}* (30 days): median **${cp['median']:,.0f}**, "
                                  f"most between ${cp['p25']:,.0f} and ${cp['p75']:,.0f}\n"
                                  f"💰 Stay under **${max_bid:,.0f}** to keep ~${c.get('min_profit', 75)}+ profit after 13% eBay fees and ~${ship} shipping"
                                  + (f" (at today's bid: ~${profit:,.0f})" if bid else "")
                                  + f"\n\n{x['info'][:260]}\n\n[View the lot and bid]({r.get('itemDescURL')}) · [eBay {cond} sales]({sold_url})",
                   "fields": [{"name": "Condition", "value": "New / unused (per listing)" if cond == "new" else "Used, listed as working", "inline": True},
                              {"name": "Pickup", "value": where or "See listing", "inline": True},
                              {"name": "Seller", "value": (r.get("agencyName") or "US Government")[:80], "inline": True}],
                   "footer": {"text": "GSA Auctions · bids usually rise near the end · most lots are pickup only · read the full listing before bidding"}}
            if r.get("imageURL"):
                emb["thumbnail"] = {"url": r["imageURL"]}
            if n < c.get("max_posts", 4) and P.post("gov", x["lot"], c["channel_id"], emb):
                n += 1
    print(f"[gov] posted {n}")


# ---------------------------------------------------------------- Pokemon price movers
SEALED_RE = re.compile(r"booster|elite trainer|collection|bundle|display|\btin\b|\bcase\b|blister|build & battle|\bbox\b|\bpack\b|code card|binder|sleeves|playmat|deck", re.I)
SEALED_KINDS = [("Booster Box", re.compile(r"booster box$", re.I)), ("ETB", re.compile(r"elite trainer box$", re.I)),
                ("Bundle", re.compile(r"booster bundle$", re.I))]


def tcg_digest(c, P, items, week, today, prev_day):
    """Once a day, built around the sets people are opening right now: the newest set's chase cards, what is
    moving, what sealed product of current sets costs, and singles listed under market."""
    if P.seen("tcg", "digest2:" + today) or not items:
        return
    short = lambda n: re.sub(r"^(SV\d*|ME\d*|SWSH\d*)\s*[:\-]\s*", "", n)[:28]
    link = lambda x, n=52: f"[{x['name'].replace(' (Holofoil)', '')[:n]}]({x['url']})"
    sets = sorted({(x["rel"], x["set"]) for x in items}, reverse=True)
    current = [n for _, n in sets[: c.get("digest_sets", 5)]]
    cards = [x for x in items if not SEALED_RE.search(x["name"])]
    parts = []
    if sets:
        rel, newest = sets[0]
        top = sorted([x for x in cards if x["set"] == newest], key=lambda x: -x["m"])[:5]
        if top:
            parts.append(f"**🆕 Newest set: {short(newest)}** (out {rel[5:]})\n" + "\n".join(f"{link(x)} · **${x['m']:,.0f}**" for x in top))

    def movers(old, label):
        ups = [dict(x, pct=(x["m"] - old[x["k"]]) / old[x["k"]] * 100, was=old[x["k"]]) for x in cards
               if old.get(x["k"]) and x["m"] >= c.get("digest_min", 15) and x["set"] in current]
        up = sorted([x for x in ups if x["pct"] >= 8], key=lambda x: -x["pct"])[:5]
        dn = sorted([x for x in ups if x["pct"] <= -8], key=lambda x: x["pct"])[:3]
        fmt = lambda x: f"{link(x, 44)} · ${x['was']:,.0f} → **${x['m']:,.0f}** ({x['pct']:+.0f}%)"
        if up:
            parts.append(f"**📈 Heating up {label}**\n" + "\n".join(fmt(x) for x in up))
        if dn:
            parts.append(f"**📉 Cooling off {label}**\n" + "\n".join(fmt(x) for x in dn))

    base = (week.get("before") or {}) if week.get("day") == today else week
    if (base or {}).get("prices") and base.get("day") != today:
        movers(base["prices"], f"since {base['day'][5:]}")
    elif prev_day.get("prices") and prev_day.get("day") != today:
        movers(prev_day["prices"], "since yesterday")
    # worth a look: two independent signals agreeing (price climbing AND a copy listed under market), mid-priced cards only
    old_any = ((base or {}).get("prices") if (base or {}).get("day") != today else None) or (prev_day.get("prices") if prev_day.get("day") != today else None) or {}
    look = sorted([dict(x, pct=(x["m"] - old_any[x["k"]]) / old_any[x["k"]] * 100) for x in cards
                   if old_any.get(x["k"]) and c.get("under_min", 25) <= x["m"] <= c.get("under_max", 300) and x.get("low")
                   and x["m"] >= old_any[x["k"]] * 1.05 and x["low"] <= x["m"] * 0.9], key=lambda x: -x["pct"])[:5]
    if look:
        parts.append("**🎯 Worth a look** (price rising and a copy listed under market)\n" + "\n".join(
            f"{link(x, 40)} · market **${x['m']:,.0f}** ({x['pct']:+.0f}%) · cheapest ${x['low']:,.0f}" for x in look))
    chase = []
    for n in current[1:]:
        best = max([x for x in cards if x["set"] == n], key=lambda x: x["m"], default=None)
        if best:
            chase.append(f"*{short(n)}*: {link(best, 40)} · **${best['m']:,.0f}**")
    if chase:
        parts.append("**💎 Top card in each current set**\n" + "\n".join(chase))
    rows = []
    for n in current:
        got = []
        for label, rx in SEALED_KINDS:
            hit = [x for x in items if x["set"] == n and x["m"] >= 15 and rx.search(x["name"].strip()) and "pokemon center" not in x["name"].lower()]
            if hit:
                got.append(f"{label} **${min(h['m'] for h in hit):,.0f}**")
        if got:
            rows.append(f"*{short(n)}*: " + " · ".join(got))
    if rows:
        parts.append("**📦 Sealed, current sets** (what they resell for; compare with the store price)\n" + "\n".join(rows))
    under = sorted([x for x in cards if x.get("low") and x["set"] in current and c.get("under_min", 25) <= x["m"] <= c.get("under_max", 300)
                    and x["low"] <= x["m"] * c.get("under_ratio", 0.8)], key=lambda x: -(x["m"] - x["low"]))[:5]
    if under:
        parts.append("**🏷️ Listed under market right now**\n" + "\n".join(
            f"{link(x, 44)} · from **${x['low']:,.0f}** vs ${x['m']:,.0f} ({(1 - x['low'] / x['m']) * 100:.0f}% under)" for x in under))
    if not parts:
        return
    desc = ""
    for p in parts:                                  # stay inside Discord's embed limit
        if len(desc) + len(p) + 2 <= 4000:
            desc += ("\n\n" if desc else "") + p
    emb = {"title": f"🎴 Pokémon card market · {NOW.strftime('%b %d')}", "color": 0xFACC15, "description": desc,
           "footer": {"text": "Near-mint market prices for the current sets · price data, not financial advice · the cheapest copies are often played condition"}}
    P.post("tcg", "digest2:" + today, c["channel_id"], emb)
    print(f"[tcg] digest posted ({len(parts)} sections)")
    if P.dry:
        print(desc[:1800])


def tcg_upcoming(c, P, base, coming):
    """Announce sets that are on the way: once when they first appear, and again in the last week before release."""
    for g in sorted(coming, key=lambda g: g["publishedOn"])[: c.get("upcoming_max", 4)]:
        rel = datetime.fromisoformat(g["publishedOn"][:10])
        days = (rel.date() - NOW.date()).days
        stage = "soon" if days <= 7 else "new"
        if P.seen("tcg", f"upcoming:{stage}:{g['groupId']}"):
            continue
        lines = []
        try:
            prods = get_json(f"{base}/{g['groupId']}/products")["results"]
            price = {p["productId"]: p.get("marketPrice") for p in get_json(f"{base}/{g['groupId']}/prices")["results"] if p.get("marketPrice")}
            for p in prods:
                if any(rx.search(p["name"].strip()) for _, rx in SEALED_KINDS) or re.search(r"elite trainer box|booster box|booster bundle", p["name"], re.I):
                    pre = price.get(p["productId"])
                    lines.append(f"[{p['name'][:70]}]({p.get('url')})" + (f" · presale **${pre:,.0f}**" if pre else ""))
        except Exception as e:
            print(f"[warn] tcg upcoming {g['name']}: {e}")
        name = re.sub(r"^(SV\d*|ME\d*|SWSH\d*)\s*[:\-]\s*", "", g["name"])
        emb = {"title": (f"⏰ {name} releases in {days} day{'s' if days != 1 else ''}" if stage == "soon" else f"📅 New Pokémon set coming: {name}"),
               "color": 0xA855F7,
               "description": f"**Release date: {rel.strftime('%A, %b %d')}** ({days} days away)\n"
                              + ("\n**Products so far**\n" + "\n".join(lines[:8]) if lines else "\nProduct list not posted yet.")
                              + "\n\nStores usually open preorders weeks ahead and restock on release morning. Watch #restocks.",
               "footer": {"text": "Release dates can shift · presale prices usually drop after release day"}}
        P.post("tcg", f"upcoming:{stage}:{g['groupId']}", c["channel_id"], emb)


def run_tcg(cfg, P):
    c = cfg["tcg"]
    base = "https://tcgcsv.com/tcgplayer/3"
    not_a_set = re.compile(r"miscellaneous|promo|pop series|trainer kit|league|energ|deck|championship|jumbo|prize pack|mcdonald|"
                           r"first partner|trick or trade|battle academy|my first|sample|best of|celebrations|classic|trading card game", re.I)
    oldest = (NOW - timedelta(days=c.get("set_days", 540))).isoformat()
    every = get_json(f"{base}/groups")["results"]
    groups = [g for g in every
              if oldest <= (g.get("publishedOn") or "") <= NOW.isoformat() and not g.get("isSupplemental") and not not_a_set.search(g.get("name") or "")]
    tcg_upcoming(c, P, base, [g for g in every if NOW.isoformat() < (g.get("publishedOn") or "") <= (NOW + timedelta(days=c.get("upcoming_days", 150))).isoformat()
                              and not not_a_set.search(g.get("name") or "")])
    known, fresh = P.state.setdefault("track_tcgprod", {}), []
    seeding = not known
    groups.sort(key=lambda g: g.get("publishedOn") or "", reverse=True)
    prev = load_json("tcg_prices.json", {})
    today, cur, movers, items = NOW.strftime("%Y-%m-%d"), {}, [], []
    for g in groups[: c.get("sets", 14)]:
        gid = g["groupId"]
        try:
            prods = {p["productId"]: p for p in get_json(f"{base}/{gid}/products")["results"]}
            prices = get_json(f"{base}/{gid}/prices")["results"]
        except Exception as e:  # one set failing shouldn't stop the rest
            print(f"[warn] tcg {g['name']}: {e}")
            continue
        time.sleep(0.4)
        for pid, p in prods.items():               # sealed product that was not in the catalog last time = a new release
            if SEALED_RE.search(p.get("name") or "") and "code card" not in p["name"].lower() and str(pid) not in known:
                known[str(pid)] = int(time.time())
                if not seeding:
                    fresh.append({"name": p["name"], "url": p.get("url"), "set": g["name"]})
        for pr in prices:
            m = pr.get("marketPrice")
            p = prods.get(pr["productId"])
            if not m or not p:
                continue
            k = f"{pr['productId']}|{pr.get('subTypeName')}"
            cur[k] = m
            sub0 = pr.get("subTypeName") or ""
            items.append({"k": k, "m": m, "low": pr.get("lowPrice"), "url": p.get("url"), "set": g["name"], "rel": (g.get("publishedOn") or "")[:10],
                          "name": p["name"] + (f" ({sub0})" if sub0 and sub0 != "Normal" else "")})
            old = (prev.get("prices") or {}).get(k)
            if old and m >= c.get("min_price", 10) and abs(m - old) >= c.get("min_change", 5):
                pct = (m - old) / old * 100
                if abs(pct) >= c.get("min_pct", 15):
                    sub = pr.get("subTypeName") or ""
                    movers.append({"pct": pct, "old": old, "new": m, "url": p.get("url"), "set": g["name"], "k": k,
                                   "name": p["name"] + (f" ({sub})" if sub and sub != "Normal" else "")})
    week = prev.get("week") or {}
    if prev.get("day") != today:  # compare against yesterday, so only roll the snapshot once a day
        if not week or (NOW.date() - datetime.strptime(week["day"], "%Y-%m-%d").date()).days >= 7:
            week = {"day": today, "prices": cur, "before": week.get("prices") and {"day": week["day"], "prices": week["prices"]}}
        save_json("tcg_prices.json", {"day": today, "prices": cur, "week": week})
    if fresh and not P.seen("tcg", "newprod:" + today):
        emb = {"title": f"🆕 New Pokémon products listed · {NOW.strftime('%b %d')}", "color": 0x3B82F6,
               "description": "\n".join(f"[{x['name'][:80]}]({x['url']}) · *{x['set'][:40]}*" for x in fresh[:12])[:4000],
               "footer": {"text": "Just added to the card market catalog · stores usually stock these around the same time"}}
        P.post("tcg", "newprod:" + today, c["channel_id"], emb)
    sealed = {}                                    # current resale price of sealed product, for the deal feeds to compare against
    for x in items:
        for label, rx in SEALED_KINDS:
            if x["m"] >= 15 and rx.search(x["name"].strip()) and "pokemon center" not in x["name"].lower():
                key = re.sub(r"^(SV\d*|ME\d*|SWSH\d*)\s*[:\-]\s*", "", x["set"]).lower()
                cur_p = sealed.setdefault(key, {}).get(label)
                sealed[key][label] = min(cur_p, x["m"]) if cur_p else x["m"]
    snap = load_json("tcg_prices.json", {})
    snap["sealed"] = sealed
    save_json("tcg_prices.json", snap)
    tcg_digest(c, P, items, week, today, prev)
    # out-of-the-blue jumps get their own alert the moment they show up, instead of waiting for the daily list
    spikes = sorted([x for x in movers if x["pct"] >= c.get("spike_pct", 40) and x["new"] - x["old"] >= c.get("spike_min", 15)
                     and x["new"] >= c.get("spike_price", 25)], key=lambda x: -x["pct"])
    for x in spikes[: c.get("spike_max", 5)]:
        emb = {"title": f"🚀 Price spike · {x['name'][:200]}", "url": x["url"], "color": 0xF97316,
               "description": f"**${x['old']:,.2f} → ${x['new']:,.2f}** ({x['pct']:+.0f}%) since yesterday\n*{x['set']}*\n"
                              f"[See listings]({x['url']})",
               "footer": {"text": "Market price jump · sudden spikes often cool off, check recent sales before buying"}}
        P.post("tcg", f"spike:{x['k']}:{today}", c["channel_id"], emb)
    if spikes:
        print(f"[tcg] {len(spikes)} spikes")
    if not prev.get("prices"):
        return print(f"[tcg] first run: saved {len(cur)} prices, movers start tomorrow")
    if P.seen("tcg", today) or not movers:
        return print(f"[tcg] {len(movers)} movers, nothing new to post")
    line = lambda x: f"[{x['name'][:70]}]({x['url']}) · ${x['old']:,.2f} → **${x['new']:,.2f}** ({x['pct']:+.0f}%)\n*{x['set']}*"
    up = sorted([x for x in movers if x["pct"] > 0], key=lambda x: -x["pct"])[:8]
    down = sorted([x for x in movers if x["pct"] < 0], key=lambda x: x["pct"])[:5]
    parts = []
    if up:
        parts.append("**📈 Rising**\n" + "\n".join(line(x) for x in up))
    if down:
        parts.append("**📉 Dropping**\n" + "\n".join(line(x) for x in down))
    emb = {"title": f"🎴 Pokémon price movers · {NOW.strftime('%b %d')}", "color": 0xEF4444,
           "description": "\n\n".join(parts)[:4000],
           "footer": {"text": "Market price vs yesterday · newest sets · prices can swing back"}}
    P.post("tcg", today, c["channel_id"], emb)
    print(f"[tcg] {len(movers)} movers")


# ---------------------------------------------------------------- LEGO retiring soon
def run_lego_catalog(cfg, P):
    """Until the Brickset key works: LEGO.com's own Retiring Soon list (through Apify), once a week."""
    import lego_info
    c = cfg["lego"]
    cat = lego_info.refresh_catalog(c.get("catalog_days", 14), c.get("retiring_days", 7), c.get("catalog_max", 1500))
    week = NOW.strftime("%G-W%V")
    soon = sorted(((n, s) for n, s in (cat.get("sets") or {}).items() if s.get("retiring") and s.get("price", 0) >= c.get("min_price", 20)),
                  key=lambda x: -x[1]["price"])
    if not soon:
        return print("[lego] no LEGO.com retiring list yet (needs Apify credit)")
    if P.seen("lego", week):
        return print("[lego] already posted this week")
    lines = [f"**[{n} {s['name'][:60]}]({s.get('url')})** · ${s['price']:,.2f}" for n, s in soon[:25]]
    emb = {"title": "🧱 LEGO sets retiring soon", "color": 0xFACC15, "url": lego_info.RETIRING_URL,
           "description": "These are on LEGO.com's Retiring Soon list. Sets often climb in price once LEGO stops selling them, "
                          "so the play is buying at or under retail while you still can.\n\n" + "\n".join(lines)[:3700],
           "footer": {"text": f"{len(soon)} sets · prices from LEGO.com (US) · LEGO can change the list without notice"}}
    P.post("lego", week, c["channel_id"], emb)
    print(f"[lego] {len(soon)} sets on LEGO.com's retiring list")


def run_lego(cfg, P):
    c = cfg["lego"]
    key = os.environ.get("BRICKSET_API_KEY", "").strip()
    if not key or key.startswith("http"):
        return run_lego_catalog(cfg, P)
    week = NOW.strftime("%G-W%V")
    if P.seen("lego", week):
        return print("[lego] already posted this week")
    soon = []
    for year in (NOW.year - 2, NOW.year - 1, NOW.year):
        q = urllib.parse.urlencode({"apiKey": key, "userHash": "", "params": json.dumps({"year": str(year), "pageSize": 500})})
        d = get_json("https://brickset.com/api/v3.asmx/getSets?" + q)
        if d.get("status") != "success":
            print(f"[lego] Brickset said: {d.get('status')} {str(d.get('message'))[:100]}; using LEGO.com instead")
            return run_lego_catalog(cfg, P)
        for s in d.get("sets") or []:
            us = ((s.get("LEGOCom") or {}).get("US") or {})
            raw = s.get("exitDate") or us.get("dateLastAvailable")
            price = us.get("retailPrice")
            if not raw or not price:
                continue
            try:
                end = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                end = end if end.tzinfo else end.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            days = (end - NOW).days
            if 0 <= days <= c.get("within_days", 90) and price >= c.get("min_price", 20):
                soon.append((days, s, price, end))
        time.sleep(1)
    if not soon:
        return print("[lego] no sets retiring soon found")
    soon.sort(key=lambda x: x[0])
    lines = [f"**[{s.get('number')} {s.get('name')}]({s.get('bricksetURL')})** · ${price:,.2f} · {s.get('pieces') or '?'} pcs · "
             f"{s.get('theme')} · leaves **{end.strftime('%b %d')}**" for _, s, price, end in soon[:20]]
    emb = {"title": f"🧱 LEGO sets retiring in the next {c.get('within_days', 90)} days", "color": 0xFACC15,
           "description": "Sets often climb in price after LEGO stops selling them. Buy at or under retail while you can.\n\n"
                          + "\n".join(lines)[:3800],
           "footer": {"text": "US retail prices · retirement dates can move"}}
    P.post("lego", week, c["channel_id"], emb)
    print(f"[lego] {len(soon)} sets retiring soon")


# ---------------------------------------------------------------- eBay underpriced new listings
def ebay_token():
    cid, sec = os.environ.get("EBAY_CLIENT_ID", "").strip(), os.environ.get("EBAY_CLIENT_SECRET", "").strip()
    if not cid or not sec:
        return None
    auth = base64.b64encode(f"{cid}:{sec}".encode()).decode()
    try:
        d = get_json("https://api.ebay.com/identity/v1/oauth2/token",
                     headers={"Authorization": "Basic " + auth, "Content-Type": "application/x-www-form-urlencoded"},
                     data=b"grant_type=client_credentials&scope=https%3A%2F%2Fapi.ebay.com%2Foauth%2Fapi_scope")
    except urllib.error.HTTPError as e:
        # say what eBay objected to, and the shape of the keys (never the keys themselves)
        print(f"[ebay] sign-in refused ({e.code}): {e.read().decode('utf-8', 'replace')[:200]}")
        print(f"[ebay] key shapes: id {len(cid)} chars, has '-PRD-': {'-PRD-' in cid}, has '-SBX-': {'-SBX-' in cid}; "
              f"secret {len(sec)} chars, starts 'PRD-': {sec.startswith('PRD-')}, has spaces/dots: {bool(re.search(r'[\\s\u2022.]', sec))}")
        return None
    return d.get("access_token")


def run_ebay(cfg, P):
    c = cfg["ebay"]
    tok = ebay_token()
    if not tok:
        return print("[ebay] skipped: EBAY_CLIENT_ID / EBAY_CLIENT_SECRET not set")
    H = {"Authorization": "Bearer " + tok, "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}
    api = "https://api.ebay.com/buy/browse/v1/item_summary/search?"
    total = lambda i: float(i["price"]["value"]) + float(((i.get("shippingOptions") or [{}])[0].get("shippingCost") or {}).get("value") or 0)
    n = lookups = 0
    for s in c["searches"]:
        cond = "conditionIds:{%s}" % (s.get("conditions") or ("1000" if s.get("new") else "3000"))   # 2750 = graded card, 4000 = raw card
        flt = f"buyingOptions:{{FIXED_PRICE}},{cond},price:[{s['min']}..{s['max']}],priceCurrency:USD,itemLocationCountry:US"
        must = [w.lower() for w in s.get("must", s["q"].split())]
        bad = re.compile("|".join(c["exclude"] + s.get("exclude", []) + (c.get("card_exclude", []) if s.get("card") else [])), re.I)
        ok = lambda i: all(w in i["title"].lower() for w in must) and not bad.search(i["title"])
        try:
            market = [i for i in get_json(api + urllib.parse.urlencode({"q": s["q"], "filter": flt, "limit": 100}), H).get("itemSummaries", []) if ok(i)]
            fresh = [i for i in get_json(api + urllib.parse.urlencode({"q": s["q"], "filter": flt, "limit": 50, "sort": "newlyListed"}), H).get("itemSummaries", []) if ok(i)]
        except Exception as e:
            print(f"[warn] ebay {s['q']}: {e}")
            continue
        if len(market) < c.get("min_listings", 12):
            continue
        prices = sorted(total(i) for i in market)
        med = prices[len(prices) // 4]          # the cheap end of what complete, working ones are listed at
        sold = None
        for i in fresh:
            t = total(i)
            if n >= c.get("max_posts", 6) or P.seen("ebay", i["itemId"]) or t > med * c.get("max_ratio", 0.65):
                continue
            if int((i.get("seller") or {}).get("feedbackScore") or 0) < c.get("min_feedback", 20):
                continue  # brand-new sellers with too-good prices are usually scams
            if sold is None:                      # first candidate for this search: pull what it actually SELLS for
                sold = {}
                if lookups < c.get("sold_lookups", 6) and os.environ.get("APIFY_TOKEN") and not P.dry:
                    lookups += 1
                    from comps import ebay_comps
                    plain = (c.get("card_sold_not", []) if s.get("card") or s.get("conditions") == "2750" else c.get("sold_not", []))
                    try:
                        sold = ebay_comps([s["q"]], condition="any" if s.get("conditions") else ("new" if s.get("new") else "used"),
                                          max_results=c.get("sold_listings", 20), max_age_days=c.get("sold_days", 4),
                                          filters={s["q"]: {"must": must, "not": plain}}).get(s["q"]) or {}
                    except Exception as e:
                        print(f"[warn] ebay sold comps {s['q']}: {str(e)[:120]}")
            if not sold or sold.get("count", 0) < c.get("min_sales", 5) or t > sold["median"] * c.get("sold_ratio", 0.8):
                if sold:
                    print(f"  [skip] {i['title'][:60]}: ${t:,.0f} vs sold ${sold.get('median', 0):,.0f} ({sold.get('count', 0)} sales)")
                continue                          # never post on asking prices alone
            med = sold["median"]
            emb = {"title": "🔎 " + i["title"][:240], "url": i["itemWebUrl"], "color": 0xE53238,
                   "description": f"**${t:,.2f}** shipped · recent ones **sold for about ${med:,.0f}** ({(1 - t / med) * 100:.0f}% under)\n"
                                  f"[Open on eBay]({i['itemWebUrl']})",
                   "fields": [{"name": "Condition", "value": i.get("condition") or "?", "inline": True},
                              {"name": "Seller", "value": f"{i['seller'].get('username')} ({i['seller'].get('feedbackScore')}, {i['seller'].get('feedbackPercentage')}%)", "inline": True},
                              {"name": "Compared with", "value": f"{sold['count']} recent sales of *{s['q']}*", "inline": True}],
                   "footer": {"text": "Compared with recent sold prices. Check photos, exact version and seller before buying."}}
            if (i.get("image") or {}).get("imageUrl"):
                emb["thumbnail"] = {"url": i["image"]["imageUrl"]}
            if P.post("ebay", i["itemId"], c["channel_id"], emb):
                n += 1
        time.sleep(0.5)
    print(f"[ebay] posted {n}")


# ---------------------------------------------------------------- ticket resale prices
def _ticket_events(c, cid, P):
    """Upcoming events with resale prices: SeatGeek's own API when the key is set, otherwise the scraper."""
    out = []
    if cid:
        for name in (load_json("watchlist.json", {}).get("names") or [])[: c.get("max_artists", 25)]:
            try:
                q = urllib.parse.urlencode({"client_id": cid, "q": name, "per_page": 15, "sort": "datetime_utc.asc", "venue.country": "US"})
                events = get_json("https://api.seatgeek.com/2/events?" + q).get("events", [])
            except Exception as e:
                print(f"[warn] tickets {name}: {e}")
                continue
            time.sleep(0.4)
            for e in events:
                st, v = e.get("stats") or {}, e.get("venue") or {}
                out.append({"id": str(e["id"]), "title": e.get("short_title") or e.get("title") or name, "url": e.get("url"),
                            "low": st.get("lowest_price"), "avg": st.get("average_price"), "cnt": st.get("listing_count") or 0,
                            "when": (e.get("datetime_local") or "")[:10],
                            "venue": f"{v.get('name', '?')}, {v.get('city', '')} {v.get('state', '')}"})
        return out
    if not c.get("apify_fallback", True) or not os.environ.get("APIFY_TOKEN"):
        print("[tickets] waiting for the SeatGeek key (scraper fallback is off)")
        return None
    if time.time() - P.state.get("ticket_prices", {}).get("_at", {}).get("t", 0) < c.get("scrape_hours", 12) * 3600:
        print("[tickets] checked recently, next look later today")
        return None
    from apify_util import run_actor
    P.state.setdefault("ticket_prices", {})["_at"] = {"low": 0, "t": int(time.time())}
    for srch in c.get("searches", [{"query": "concert", "taxonomy": "concert"}, {"query": "nba", "taxonomy": "sports"}]):
        inp = {"mode": "search", "searchType": "events", "query": srch["query"], "sort": "score.desc",
               "dateFrom": NOW.date().isoformat(), "dateTo": (NOW.date() + timedelta(days=c.get("days_ahead", 120))).isoformat(),
               "maxItems": c.get("max_per_search", 40)}
        if srch.get("taxonomy"):
            inp["taxonomy"] = srch["taxonomy"]
        try:
            rows = run_actor("abotapi/seatgeek-events-scraper", inp, timeout=240)
        except Exception as e:
            print(f"[warn] tickets '{srch['query']}': {str(e)[:160]}")
            continue
        for r in rows:
            eid = r.get("eventId") or r.get("recordId")
            if not eid:
                continue
            out.append({"id": str(eid), "title": r.get("shortTitle") or r.get("title") or "Event", "url": r.get("url"),
                        "low": r.get("lowestPrice"), "avg": r.get("averagePrice") or r.get("medianPrice"),
                        "cnt": r.get("listingCount") or r.get("ticketCount"),
                        "when": str(r.get("startDateTimeLocal") or "")[:10],
                        "venue": f"{r.get('venueName') or '?'}, {r.get('venueCity') or ''} {r.get('venueState') or ''}"})
    return out


def run_tickets(cfg, P):
    c = cfg["tickets"]
    events = _ticket_events(c, os.environ.get("SEATGEEK_CLIENT_ID", ""), P)
    if events is None:
        return
    snap = P.state.setdefault("ticket_prices", {})
    n = 0
    for e in events:
        low, avg, cnt, eid = e["low"], e["avg"], e["cnt"], e["id"]
        if not low or (cnt is not None and cnt < c.get("min_listings", 20)):
            continue
        cnt = cnt or 0
        old = snap.get(eid)
        snap[eid] = {"low": low, "t": int(time.time())}
        if not old or n >= c.get("max_posts", 6):
            continue
        pct = (low - old["low"]) / old["low"] * 100
        if abs(pct) < c.get("min_pct", 20) or abs(low - old["low"]) < c.get("min_change", 15):
            continue
        emb = {"title": ("📈 " if pct > 0 else "📉 ") + e["title"][:230], "url": e["url"],
               "color": 0x22C55E if pct > 0 else 0xEF4444,
               "description": f"Cheapest resale ticket went from **${old['low']:,.0f}** to **${low:,.0f}** ({pct:+.0f}%).\n"
                              + ("Prices are climbing: good sign if you're holding tickets." if pct > 0 else "Prices are falling: careful if you planned to flip this one.")
                              + f"\n[See listings]({e['url']})",
               "fields": [{"name": "Date", "value": e["when"] or "?", "inline": True},
                          {"name": "Venue", "value": e["venue"][:100], "inline": True},
                          {"name": "Average / listings", "value": (f"${avg:,.0f}" + (f" · {cnt}" if cnt else "")) if avg else (str(cnt) if cnt else "?"), "inline": True}],
               "footer": {"text": "Resale prices, fees not included · pairs with #presale-alerts"}}
        if P.post("tickets", f"{eid}:{NOW.strftime('%Y-%m-%d')}", c["channel_id"], emb):
            n += 1
    for k in [k for k, v in snap.items() if v["t"] < time.time() - 21 * 86400]:
        del snap[k]
    print(f"[tickets] {len(events)} events read, tracking {len(snap)}, posted {n}")


# ---------------------------------------------------------------- tracked events (price by seating area)
SEAT_NAMES = {"any": "Any seat", "floor": "Floor / courtside", "lower": "Lower level", "middle": "Middle / club level",
              "upper": "Upper level", "suite": "Suites / boxes"}
FLOOR_RE = re.compile(r"floor|court|\bpit\b|\bga\b|general admission|\bfield\b|\bflr\b|riser|\bvip\b|ringside|on ?ice|glass", re.I)
SUITE_RE = re.compile(r"suite|\bbox\b|loge|lounge|\bclub\b|balcony box|cabana|terrace table", re.I)


def seat_tiers(sections):
    """Sort a venue's section names into floor / lower / middle / upper / suite."""
    out, levels = {}, set()
    for sec in sections:
        m = re.search(r"\d{1,3}", sec)
        if m and not FLOOR_RE.search(sec) and not SUITE_RE.search(sec):
            levels.add(max(1, int(m.group(0)) // 100))
    lo, hi = (min(levels), max(levels)) if levels else (0, 0)
    for sec in sections:
        m = re.search(r"\d{1,3}", sec)
        if FLOOR_RE.search(sec):
            t = "floor"
        elif SUITE_RE.search(sec):
            t = "suite"
        elif m:
            lv = max(1, int(m.group(0)) // 100)
            t = "lower" if lv == lo else "upper" if lv == hi else "middle"
        else:
            t = "lower"
        out[sec] = t
    return out


def run_track(cfg, P):
    c = cfg.get("track") or {}
    if c.get("paused"):
        return print("[track] paused in extras_config.json")
    if not os.environ.get("APIFY_TOKEN"):
        return print("[track] skipped: APIFY_TOKEN not set")
    from apify_util import run_actor, worker_call
    src = c.get("source", "seatgeek")
    st = P.state.setdefault(f"track_{src}_v3", {})
    P.state.pop(f"track_{src}_v2", None)
    P.state.pop("track_events", None)
    res = worker_call("/tk-users", {}) or {}
    wants = [(uid, t) for uid, ts in (res.get("users") or {}).items() for t in ts]
    wants += [(str(t.get("user") or ""), t) for t in load_json("tracked_events.json", {}).get("events", [])]
    by_q = {}
    for uid, t in wants:
        by_q.setdefault(re.sub(r"\s+", " ", t["q"].strip().lower()), []).append((uid, t))
    done, looked = [], 0
    for q, group in by_q.items():
        ev = st.setdefault(q, {"t": 0, "last": {}})
        if ev.get("when") and ev["when"] < NOW.isoformat():            # event is over
            done += [[uid, t["q"]] for uid, t in group if uid]
            st.pop(q, None)
            continue
        soon = ev.get("when") and ev["when"] < (NOW + timedelta(hours=36)).isoformat()
        if time.time() - ev["t"] < (c.get("hours_soon", 2.5) if soon else c.get("hours", 6)) * 3600 or looked >= c.get("max_lookups", 12):
            continue
        looked += 1
        first = not ev.get("id")
        tiers_wanted = {t.get("seats", "any") for _, t in group}
        secs = [x for x, t in (ev.get("sections") or {}).items() if t in tiers_wanted]
        qtys = {int(t.get("qty") or 2) for _, t in group}
        rows = []
        if src == "seatgeek":
            inp = {"includeListings": True, "maxResults": c.get("first_rows", 150)}
            if first:
                m = re.search(r"https?://\S*seatgeek\.com/\S+", group[0][1]["q"])
                inp.update({"eventUrl": m.group(0)} if m else {"query": q})
            else:
                inp["eventId"] = ev["id"]
                if "any" not in tiers_wanted and secs:      # later checks only pull the cheapest seats in the areas people asked for
                    inp.update({"maxResults": c.get("rows", 15), "listingFilters": {"sections": secs[:80], "sort": "price"}})
                else:
                    inp.update({"maxResults": c.get("rows_any", 30), "listingFilters": {"sort": "price"}})
            try:
                raw = run_actor("lentic_clockss/seatgeek-scraper", inp, timeout=240)
            except Exception as e:
                print(f"[warn] track '{q}': {str(e)[:200]}")
                continue
            for r in raw:
                utc = str(r.get("datetimeUtc") or "")[:19]
                if not r.get("section") or not (r.get("priceWithFees") or r.get("price")) or (first and utc and utc < NOW.isoformat()[:19]):
                    continue
                try:
                    et = datetime.fromisoformat(utc) - timedelta(hours=5)
                    day, tm = et.strftime("%Y-%m-%d"), et.strftime("%-I:%M %p ET")
                except ValueError:
                    day, tm = utc[:10], ""
                rows.append({"eventId": str(r.get("eventId")), "title": r.get("title"), "day": day, "time": tm, "utc": utc,
                             "venueName": r.get("venueName"), "section": str(r.get("section")).strip(), "row": r.get("row"),
                             "priceWithFees": r.get("priceWithFees") or r.get("price"), "quantity": r.get("quantity") or 1,
                             "splitQuantities": r.get("splitQuantities") or None,
                             "url": re.sub(r"[?#].*$", "", str(r.get("url") or "")) or None})
            rows.sort(key=lambda r: r["utc"])       # the soonest matching event wins
            pricey = tiers_wanted & {"floor", "suite"}
            if rows and pricey and not any(t in pricey for t in seat_tiers(sorted({r["section"] for r in rows})).values()):
                # floor and suite seats are the dearest in the building, so they sit past the cheap listings: read from the top
                try:
                    top = run_actor("lentic_clockss/seatgeek-scraper", {"includeListings": True, "eventId": rows[0]["eventId"],
                                    "maxResults": c.get("top_rows", 200), "listingFilters": {"sort": "priceDesc"}}, timeout=240)
                except Exception as e:
                    top = []
                    print(f"[warn] track '{q}' (top seats): {str(e)[:160]}")
                print(f"[track] '{q}': top-seat pull returned {len(top)} rows")
                for r in top:
                    if r.get("section") and (r.get("priceWithFees") or r.get("price")):
                        rows.append({**rows[0], "section": str(r.get("section")).strip(), "row": r.get("row"),
                                     "priceWithFees": r.get("priceWithFees") or r.get("price"), "quantity": r.get("quantity") or 1,
                                     "splitQuantities": r.get("splitQuantities") or None})
        else:
            inp = {"mode": "listings", "maxEvents": 1, "maxResults": c.get("first_rows", 150)}
            if len(qtys) == 1:
                inp["quantity"] = qtys.pop()
            if first:
                m = re.search(r"https?://\S*stubhub\.com/\S+", group[0][1]["q"])
                inp.update({"startUrls": [{"url": m.group(0)}]} if m else {"searchQueries": [q]})
            else:
                inp["startUrls"] = [{"url": ev["url"]}]
                if "any" not in tiers_wanted and secs:      # later checks only pull the sections people asked for
                    inp.update({"maxResults": c.get("rows", 40), "sections": secs[:80]})
                else:
                    inp["maxResults"] = c.get("rows_any", 100)
            try:
                raw = run_actor("scrapersdelight/stubhub-scraper", inp, timeout=240)
            except Exception as e:
                print(f"[warn] track '{q}': {str(e)[:200]}")
                continue
            for r in raw:
                m = re.search(r"/event/(\d+)", str(r.get("listingUrl") or ""))
                if r.get("recordType") == "event" or not m or not r.get("price"):
                    continue
                rows.append({"eventId": m.group(1), "title": r.get("eventName"), "day": str(r.get("eventDate") or ""),
                             "time": str(r.get("eventTime") or ""), "venueName": r.get("venueName"),
                             "section": r.get("section") or r.get("zone"), "row": r.get("row"), "priceWithFees": r.get("price"),
                             "quantity": r.get("ticketsAvailable") or r.get("maxQuantity") or 1, "splitQuantities": r.get("splits") or None,
                             "url": str(r.get("listingUrl"))[: m.end()]})
        ev["t"] = int(time.time())
        if first:
            if not rows:
                print(f"[track] '{q}': no event with listings found ({len(raw)} rows back)")
                continue
            one = rows[0]
            day = None
            for fmt in ("%Y-%m-%d", "%b %d, %Y", "%a, %b %d, %Y", "%B %d, %Y", "%m/%d/%Y", "%a %b %d %Y"):
                try:
                    day = datetime.strptime(one["day"][:10] if fmt == "%Y-%m-%d" else one["day"], fmt)
                    break
                except ValueError:
                    pass
            ev.update({"id": one["eventId"], "title": one["title"] or q.title(), "venue": one["venueName"] or "", "url": one["url"],
                       "day": (day.strftime("%a %b %-d") if day else one["day"]) + (f", {one['time']}" if one["time"] else ""),
                       # stays tracked until the morning after the event (or a week when the date can't be read)
                       "when": ((day + timedelta(days=1, hours=9)) if day else (NOW.replace(tzinfo=None) + timedelta(days=7))).isoformat()})
        rows = [r for r in rows if str(r.get("eventId")) == ev["id"]]
        known = set(ev.get("sections") or {}) | {str(r.get("section") or "").strip() for r in rows if r.get("section")}
        ev["sections"] = seat_tiers(sorted(known))
        best = {}                                        # tier -> {qty needed -> cheapest listing}
        for r in rows:
            price = r.get("priceWithFees") or r.get("price")
            sec = str(r.get("section") or "").strip()
            if not price or not sec:
                continue
            tier = ev["sections"].get(sec) or seat_tiers([sec])[sec]
            for tk in (tier, "any"):
                for n in range(1, 9):
                    if (r.get("quantity") or 1) >= n and (n in (r.get("splitQuantities") or [n]) or (r.get("quantity") or 1) == n):
                        cur = best.setdefault(tk, {}).get(n)
                        if not cur or price < cur[0]:
                            best[tk][n] = (float(price), sec, str(r.get("row") or ""))
        when = ev.get("day") or ev["when"][:10]
        handled, olds = set(), {}
        for uid, t in sorted(group, key=lambda g: not g[0]):      # members first; the owner's unpinged copy is skipped if a member has the same ask
            tier, n = t.get("seats", "any"), int(t.get("qty") or 2)
            if not uid and (tier, n) in handled:
                continue
            handled.add((tier, n))
            hit = (best.get(tier) or {}).get(n)
            key = f"{tier}:{n}"
            old = olds.setdefault(key, ev["last"].get(key))
            if not hit:
                if first:
                    print(f"[track] '{q}': no {tier} seats listed for {n} together")
                continue
            price, sec, row = hit
            ev["last"][key] = price
            pct = (price - old) / old * 100 if old else 0
            under = t.get("max") and price <= float(t["max"]) and not (old and old <= float(t["max"]))
            if old and abs(pct) < c.get("min_pct", 8) and not under:
                continue
            others = [f"{SEAT_NAMES[k]}: **${v[n][0]:,.0f}**" for k, v in best.items() if k not in (tier, "any") and n in v]
            head = "🎟️ Now tracking" if not old else ("🎯 Under your price" if under else "📉 Price drop" if pct < 0 else "📈 Price up")
            emb = {"title": f"{head} · {ev['title']}"[:250], "url": ev.get("url"),
                   "color": 0x3B82F6 if not old else 0x22C55E if (pct < 0 or under) else 0xEF4444,
                   "description": f"Cheapest **{SEAT_NAMES[tier].lower()}** for {n} together: **${price:,.0f} each** with fees"
                                  + (f" (was ${old:,.0f}, {pct:+.0f}%)" if old else "") + f"\nSection {sec}" + (f", row {row}" if row else "")
                                  + (f"\n[See the listings]({ev['url']})" if ev.get("url") else ""),
                   "fields": [{"name": "Date", "value": when, "inline": True}, {"name": "Venue", "value": (ev.get("venue") or "?")[:100], "inline": True}]
                             + ([{"name": "Other areas", "value": " · ".join(others)[:1000], "inline": False}] if others else []),
                   "footer": {"text": "Resale price per ticket, fees included · stop with /track remove"}}
            if P.dry:
                print(f"[dry] track: {emb['title']} | {emb['description'][:120]}")
            elif bot_post(c.get("channel_id") or cfg["tickets"]["channel_id"], emb, users=[uid] if uid else None):
                P.sent += 1
                time.sleep(1.2)
    if done:
        worker_call("/tk-users", {"done": done})
    print(f"[track] {len(by_q)} events tracked, {looked} checked")


RUNNERS = {"bank": run_bank, "class": run_class, "gov": run_gov, "tcg": run_tcg, "lego": run_lego, "ebay": run_ebay, "tickets": run_tickets, "track": run_track}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    cfg = load_json("extras_config.json", {})
    state = load_json("extras_state.json", {})
    P = Poster(state, a.dry_run)
    for name in [x for x in a.only.split(",") if x] or list(RUNNERS):
        if cfg.get(name, {}).get("off"):
            continue
        try:
            RUNNERS[name](cfg, P)
        except Exception as e:  # one feed failing must not stop the others
            print(f"[error] {name}: {type(e).__name__}: {e}")
    cut = time.time() - 60 * 86400
    for feed, seen in state.items():
        if feed != "ticket_prices" and not feed.startswith("track_") and isinstance(seen, dict):
            for k in [k for k, v in seen.items() if isinstance(v, int) and v < cut]:
                del seen[k]
    if not a.dry_run:
        save_json("extras_state.json", state)
    print(f"[done] {P.sent} posts")


if __name__ == "__main__":
    main()
