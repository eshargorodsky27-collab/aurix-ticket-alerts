#!/usr/bin/env python3
"""
#local-flips: new Facebook Marketplace listings priced well under what the same
item, in the same condition, sold for on eBay in the last 30 days.

How it is personalised:
- Members tap "Set my area" on the pinned panel in #local-flips (ZIP, miles,
  minimum profit) and "What I flip" (categories). The Aurix bot keeps that.
- Each run turns members' locations into a few search "hubs" (Colts Neck is
  always one), so the scanner looks where members actually are.
- Every flip is posted once in #local-flips and @pings only the members it is
  within driving range of, in a category they picked, above their profit bar.

Apify: blackfalcondata/facebook-marketplace-scraper (incremental: only NEW
listings are returned and billed) + comps.py for eBay sold prices.
Settings: localflips_config.json.  Usage: python3 localflips.py [--dry-run] [--panel]
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from areas import build_areas
import json
import os
import math
import re
import time
import urllib.parse
import urllib.request

from apify_util import first, load_json, money, notify, run_actor, save_json, worker_call
from comps import ebay_comps

FB = "blackfalcondata/facebook-marketplace-scraper"
GEO = "localflips_geo.json"
SEALED = re.compile(r"\b(sealed|brand new|bnib|nib|new in box|unopened|never opened)\b", re.I)


def km(a_lat, a_lon, b_lat, b_lon):
    p = math.pi / 180
    h = (math.sin((b_lat - a_lat) * p / 2) ** 2 +
         math.cos(a_lat * p) * math.cos(b_lat * p) * math.sin((b_lon - a_lon) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(h))


USED_HINT = re.compile(r"\b(used|pre-?owned|opened|open box|like new|lightly used|barely used|works (great|perfect)|"
                       r"tested|refurb(ished)?|renewed|scratches|scuffs?|missing|no box|without box)\b", re.I)


def condition_of(r, title):
    """Read the condition the seller picked on Marketplace (returned on every listing), check it
    against the title, and return (kind, label, value_factor).
    kind: "new" -> compared with eBay sealed/new sales, "used" -> eBay used sales.
    Sellers often tick "New" on opened items, so anything the title says is used wins.
    "Used - fair" is worth less than a typical used sale, so its value is cut 15%."""
    cond = str(first(r, "condition", default="") or "").strip().lower()
    attrs = r.get("attributes")
    if not cond and isinstance(attrs, (list, dict)):
        items = attrs.items() if isinstance(attrs, dict) else [(a.get("name") or a.get("label") or "", a.get("value") or "")
                                                                for a in attrs if isinstance(a, dict)]
        cond = next((str(v).lower() for k, v in items if "condition" in str(k).lower()), "")
    low = title.lower()
    title_used = bool(USED_HINT.search(low))
    if cond.startswith("new") and not title_used:
        return "new", "New", 1.0
    if "fair" in cond or "for parts" in cond:
        return "used", "Used - fair", 0.85
    if "like new" in cond:
        return "used", "Used - like new", 1.0
    if "used" in cond or "good" in cond or title_used:
        return "used", "Used - good" if "good" in cond else "Used", 1.0
    if SEALED.search(low):  # no label from the seller, but the title says sealed
        return "new", "New (from title)", 1.0
    return "used", "Used (not stated)", 1.0  # unknown -> compare to used sales: the lower, safer value


def geocode(city, state, cache):
    """City + state -> (lat, lon) via the free zippopotam.us lookup, cached."""
    if not city or not state:
        return None
    k = f"{city}|{state}".lower()
    if k in cache:
        return cache[k]
    url = f"https://api.zippopotam.us/us/{urllib.parse.quote(str(state).lower())}/{urllib.parse.quote(str(city).lower())}"
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            places = json.loads(r.read().decode()).get("places") or []
        pts = [(float(p["latitude"]), float(p["longitude"])) for p in places]
        cache[k] = [sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)] if pts else None
    except Exception:
        cache[k] = None
    return cache[k]


def has_word(low, words):
    return any(re.search(r"\b" + re.escape(w) + r"\b", low) for w in words)


def title_ok(s, low):
    """must words present; no 'not' words; accessory words only if an allow word says it's the real thing."""
    if not all(any(a in low for a in w.split("|")) for w in s.get("must", [])) or has_word(low, s.get("not", [])):
        return False
    return not (has_word(low, s.get("acc", [])) and not has_word(low, s.get("allow", [])))


def _alts(k):
    return [a.strip() for a in k.split("|") if a.strip()]


def matched_keys(s, low):
    """Which model keys this listing names. Each key may list spellings: 'elite trainer box|etb'.
    key_groups: every group must match once when require_key is set (e.g. Pokémon set + product)."""
    groups = s.get("key_groups") or ([s["keys"]] if s.get("keys") else [])
    hits, ok = [], True
    for g in groups:
        got = [k for k in g if has_word(low, _alts(k))]
        hits += got
        ok = ok and bool(got)
    if s.get("key_regex"):  # e.g. LEGO set numbers: the exact set is the only fair comparison
        m = re.search(s["key_regex"], low)
        if m:
            hits.append(m.group(1))
        else:
            ok = False
    return hits, ok


def precise(s, low):
    """eBay search + title rules for the exact model in this listing, e.g. 'PS5 slim disc'
    only compares against slim disc sales, never Pro, digital or bundles."""
    keys, _ = matched_keys(s, low)
    q = " ".join([s["comp"]] + [_alts(k)[0] for k in keys])
    hit = set(keys)
    rules = {"must": s.get("comp_must", s.get("must", [])) + keys, "acc": s.get("acc", []), "allow": s.get("allow", []),
             "not": s.get("not", []) + [a for x in s.get("exclusive", []) if x not in hit for a in _alts(x)]}
    return q, rules


def verify(cands, cfg):
    """Re-price each candidate against eBay sales of the same model and condition (real sale
    prices only), then keep it only if it still clears the ratio and profit bars."""
    by_kind = {}
    for p in cands:
        q, rules = precise(p["s"], p["title"].lower())
        p["q"] = q
        by_kind.setdefault(p["kind"], {})[q] = rules
    got = {k: ebay_comps(list(v), condition=k, max_results=cfg.get("verify_listings", 30),
                         filters=v, max_age_days=cfg.get("comp_cache_days", 7)) for k, v in by_kind.items()}
    out = []
    for p in cands:
        c = got.get(p["kind"], {}).get(p["q"])
        if not c or (c.get("count") or 0) < cfg.get("min_matches", 5):
            print(f"  [drop] {p['title'][:50]}: under {cfg.get('min_matches', 5)} matching eBay sales")
            continue
        ship = cfg.get("ship_cost", {}).get(p["s"].get("cat"), 20)
        value = float(c["median"]) * p.get("factor", 1.0)
        if value < p["s"].get("floor", 0):
            print(f"  [drop] {p['title'][:50]}: eBay ${value:,.0f} is under the ${p['s']['floor']} sanity floor")
            continue
        profit = value * 0.87 - ship - p["price"]
        ratio = p["price"] / value
        if not (cfg["min_ratio"] <= ratio <= cfg["max_ratio"]) or profit < cfg.get("min_profit", 40):
            print(f"  [drop] {p['title'][:50]}: ${p['price']:,.0f} vs ${value:,.0f} matched, profit ${profit:,.0f}")
            continue
        p.update(value=value, profit=profit, ratio=ratio, ship=ship, comp=c)
        out.append(p)
    out.sort(key=lambda p: p["ratio"])
    print(f"[info] verified {len(out)} of {len(cands)} candidates against exact-model eBay sales")
    return out


def make_hubs(cfg, users):
    """Home hub plus up to max_hubs-1 more, centred on where members actually are."""
    hubs = [{"name": cfg["home_label"], "lat": cfg["latitude"], "lon": cfg["longitude"]}]
    join_km = cfg.get("hub_join_km", 35)
    active = [u for u in users.values() if u.get("lat") and not u.get("paused")]
    # biggest clusters first so the cap keeps the areas with the most members
    active.sort(key=lambda u: -sum(1 for v in active if km(u["lat"], u["lon"], v["lat"], v["lon"]) <= join_km))
    for u in active:
        if any(km(u["lat"], u["lon"], h["lat"], h["lon"]) <= join_km for h in hubs):
            continue
        if len(hubs) >= cfg.get("max_hubs", 3):
            break
        hubs.append({"name": u.get("place") or u.get("zip"), "lat": u["lat"], "lon": u["lon"]})
    return hubs


def who_to_ping(users, cat, point, profit):
    out = []
    for uid, u in users.items():
        if u.get("paused") or not u.get("lat") or not point:
            continue
        if u.get("cats") and cat not in u["cats"]:
            continue
        if profit < float(u.get("minProfit") or 0):
            continue
        if km(u["lat"], u["lon"], point[0], point[1]) * 0.621 <= float(u.get("miles") or 25):
            out.append(uid)
    return out


def apify_usage():
    """(used $, cycle end epoch) for this Apify billing month, or (None, None)."""
    tok = os.environ.get("APIFY_TOKEN")
    if not tok:
        return None, None
    try:
        req = urllib.request.Request("https://api.apify.com/v2/users/me/limits", headers={"Authorization": f"Bearer {tok}"})
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.loads(r.read().decode()).get("data") or {}
        end = (d.get("monthlyUsageCycle") or {}).get("endAt")
        end_ts = time.mktime(time.strptime(end[:19], "%Y-%m-%dT%H:%M:%S")) if end else None
        return float((d.get("current") or {}).get("monthlyUsageUsd") or 0), end_ts
    except Exception as e:
        print(f"[warn] Apify usage: {e}")
        return None, None


def month_key():
    return time.strftime("%Y-%m")


def member_ledger(state):
    """This month's Marketplace spend per member ($). Older months are dropped."""
    led = state.setdefault("member_spend", {})
    for k in list(led):
        if k != month_key():
            del led[k]
    return led.setdefault(month_key(), {})


def plan_speeds(hubs, n_queries, cfg, state, used, cycle_end):
    """Spread what's left of the month's Apify budget over the areas: each area gets checks in
    proportion to its members, and each check is priced at the learned cost per search."""
    lo, hi = cfg.get("min_every_min", 15), cfg.get("max_every_min", 240)
    cost_q = state.get("cost_per_search", 0.005)
    if used is None:  # can't see usage: play safe
        return {h["key"]: 60 for h in hubs}
    days_left = max(1.0, ((cycle_end or time.time() + 15 * 86400) - time.time()) / 86400)
    daily = max(0.0, cfg.get("apify_budget_month", 150) - used) * cfg.get("fb_share", 0.75) / days_left
    weights = {h["key"]: max(1, len(h["members"])) for h in hubs}
    per_check = {h["key"]: 0.005 + n_queries.get(h["key"], 0) * cost_q for h in hubs}
    denom = sum(weights[k] * per_check[k] for k in weights) or 1
    rate = daily / denom  # checks per day per member
    cap = cfg.get("member_month_usd")
    spent = member_ledger(state)
    out = {}
    for h in hubs:
        k = h["key"]
        per_day = rate * weights[k]
        if cap and h["members"]:
            # never faster than the members' own monthly allowances can pay for
            left = sum(max(0.0, cap - spent.get(m, 0.0)) for m in h["members"])
            per_day = min(per_day, left / days_left / per_check[k])
        out[k] = hi if per_day <= 0 else int(min(hi, max(lo, 1440 / per_day)))
    print(f"[budget] used ${used:,.2f} of ${cfg.get('apify_budget_month', 150)} · {days_left:.0f} days left · "
          f"${daily:,.2f}/day for Marketplace · ~${cost_q:.4f} per search")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--panel", action="store_true", help="post + pin the settings panel in #local-flips")
    args = ap.parse_args()
    if args.panel:
        print(worker_call("/lf-panel", {"pin": True}))
        return
    cfg = load_json("localflips_config.json", {})
    if cfg.get("paused") and not args.panel:
        print("[info] Local flips (Facebook Marketplace) is paused: set \"paused\": false in localflips_config.json to turn it back on")
        return
    state = load_json("localflips_state.json", {"posted": {}})
    geo = load_json(GEO, {})
    users = (worker_call("/lf-users", {}) or {}).get("users") or {}
    cap = cfg.get("member_month_usd")
    if cap:
        spent = member_ledger(state)
        out_of = [u for u in users if spent.get(u, 0.0) >= cap]
        if out_of:
            print(f"[limit] {len(out_of)} members used their ${cap:.2f} Marketplace allowance for {month_key()}; "
                  "they're paused until the 1st")
        users = {u: v for u, v in users.items() if u not in out_of}
    if users:
        hubs = build_areas(users, cfg.get("max_area_mi", 60), cfg.get("join_mi", 30))
    else:  # nobody set up yet: just the home area, every category
        hubs = [{"name": cfg["home_label"], "lat": cfg["latitude"], "lon": cfg["longitude"],
                 "radius_km": cfg["radius_km"], "cats": None, "members": []}]
    print(f"[info] {len(users)} members set up · {len(hubs)} search areas: "
          + " | ".join(f"{h['name']} ({h['radius_km']} km, {len(h['members'])} members)" for h in hubs))

    searches = cfg["searches"]
    terms = [s["comp"] for s in searches]
    # like with like: used listings vs used eBay sales, sealed/new vs new sales
    flt = {s["comp"]: s for s in searches}
    n_comp = cfg.get("comp_listings", 40)
    comps = {k: ebay_comps(terms, condition=k, max_results=n_comp, filters=flt, max_age_days=cfg.get("comp_cache_days", 7)) for k in ("used", "new")}
    bad = re.compile("|".join(re.escape(w) for w in cfg["exclude"]), re.I)
    min_profit = cfg.get("min_profit", 40)
    posts, seen_now = [], set()
    month = time.localtime().tm_mon
    active = [s for s in searches if not s.get("months") or month in s["months"]]
    vals_by = {}
    for s in active:
        if s.get("require_key"):
            continue  # priced per listing against its exact model only (no category average)
        vals = {}
        for k in ("used", "new"):
            c = comps[k].get(s["comp"])
            # lower quartile of real sales: conservative, so bundles and premium models don't inflate value
            if c and c.get("median") and (c.get("count") or 0) >= 5:
                v = float(c.get("p25") or c["median"])
                if v >= s.get("floor", 0):
                    vals[k] = v
                else:
                    print(f"[skip] {s['query']} {k}: eBay value ${v:,.0f} looks wrong (under ${s['floor']:,}), not posting")
        if vals:
            vals_by[s["query"]] = vals
        else:
            print(f"[skip] {s['query']}: not enough eBay sales to compare")

    def wanted(hub):
        return [s for s in active if (hub.get("cats") is None or s.get("cat") in hub["cats"])
                and (s.get("require_key") or s["query"] in vals_by)]

    def window(s):
        vals = vals_by.get(s["query"], {})
        lo = min(vals.values()) * cfg["min_ratio"] if vals else s.get("floor", 0) * 0.25
        hi = max(vals.values()) * cfg["max_ratio"] if vals else s.get("max_price", 5000)
        return lo, hi

    def fb(hub):
        """One Apify run per area covering every search its members want (the run fee is per run,
        so batching ~15 searches into one run is ~15x cheaper). Rows are matched back to their search."""
        ss = wanted(hub)
        if not ss:
            return hub, ss, []
        lo = min(window(s)[0] for s in ss)
        hi = max(window(s)[1] for s in ss)
        try:
            rows = run_actor(FB, {
                "query": [s["query"] for s in ss], "latitude": hub["lat"], "longitude": hub["lon"],
                "radiusKm": hub.get("radius_km", cfg["radius_km"]), "sortBy": "newest", "maxResults": cfg["max_results"],
                "minPrice": int(lo), "maxPrice": int(hi), "daysSinceListed": 2, "incrementalMode": True,
                "stateKey": "aurix-area-" + re.sub(r"\W+", "-", f"{hub['lat']:.2f}-{hub['lon']:.2f}"),
                "includeDetails": False, "excludeKeywords": cfg["exclude"]}, timeout=280)
        except Exception as e:
            print(f"[warn] FB @ {hub['name']}: {e}")
            rows = []
        return hub, ss, rows

    def which_search(ss, low):
        for s in ss:
            if title_ok(s, low) and matched_keys(s, low)[1] if s.get("require_key") else title_ok(s, low):
                return s
        return None

    placeholder = {0, 1, 2, 5, 10, 11, 12, 99, 100, 111, 123, 999, 1111, 1234, 9999}
    for h in hubs:
        h["key"] = f"{h['lat']:.2f},{h['lon']:.2f}"
    used, cycle_end = apify_usage()
    every = plan_speeds(hubs, {h["key"]: len(wanted(h)) for h in hubs}, cfg, state, used, cycle_end)
    last = state.setdefault("area_last", {})
    now = time.time()
    due = [h for h in hubs if now - last.get(h["key"], 0) >= every[h["key"]] * 60 - 90]
    for h in hubs:
        print(f"[speed] {h['name']}: {len(h['members'])} members, {len(wanted(h))} searches, every {every[h['key']]} min"
              + ("  <- checking now" if h in due else ""))
    if not due:
        print("[info] no area due yet")
    n_searches = sum(len(wanted(h)) for h in due)
    with ThreadPoolExecutor(max_workers=cfg.get("parallel", 8)) as pool:
        batches = list(pool.map(fb, due))
    for h in due:
        last[h["key"]] = now
    used_after, _ = apify_usage()
    if used is not None and used_after is not None and n_searches and used_after > used:
        # learn the real cost per Marketplace search from what Apify actually billed
        c = (used_after - used) / n_searches
        state["cost_per_search"] = round(0.7 * state.get("cost_per_search", 0.005) + 0.3 * c, 5)
    if cfg.get("member_month_usd"):
        spent, cq = member_ledger(state), state.get("cost_per_search", 0.005)
        for h in due:
            if h["members"]:
                share = (0.005 + len(wanted(h)) * cq) / len(h["members"])  # members of an area split its cost
                for m in h["members"]:
                    spent[m] = round(spent.get(m, 0.0) + share, 4)
    results = []
    for hub, ss, rows in batches:
        per = {}
        for r in rows:
            s = which_search(ss, str(first(r, "title", default="")).lower())
            if s:
                per.setdefault(s["query"], (s, []))[1].append(r)
        results += [((s, hub), rs) for s, rs in per.values()]
        print(f"[info] {hub['name']}: {len(ss)} searches in one run, {len(rows)} new listings")
    for (s, hub), rows in results:
        vals = vals_by.get(s["query"], {})
        n = 0
        for r in rows:
            lid = str(first(r, "listingId", "url", default=""))
            title = str(first(r, "title", default=""))
            price = money(first(r, "priceValue", "priceText"))
            if not lid or lid in state["posted"] or lid in seen_now or not price or bad.search(title):
                continue
            low = title.lower()
            lo_s, hi_s = window(s)
            if not title_ok(s, low) or not (lo_s <= price <= hi_s):
                continue
            # a real asking price only: no $1 / $123 placeholders, nothing far under what the item could be
            if s.get("strict_price") and (int(price) in placeholder or price < s.get("floor", 0) * 0.4):
                continue
            keys, ok = matched_keys(s, low)
            if s.get("require_key") and not ok:
                continue
            kind, cond_label, factor = condition_of(r, title)
            if "fair" in cond_label.lower() and s.get("cat") in ("gpu", "console", "handheld"):
                continue  # "fair" electronics are usually faulty or heavily worn: not worth the risk
            if s.get("always_new") and kind != "new":
                continue  # sealed-only items (LEGO, Pokémon): anything opened or used is skipped
            if s.get("require_key"):
                value, ratio, profit = None, 0.0, 0.0  # the exact-model check below decides
            else:
                if kind not in vals:
                    continue
                value = vals[kind] * factor
                ratio = price / value
                profit = value * 0.87 - price
                # rough screen only; every candidate is re-priced against its exact model below
                if not (cfg["min_ratio"] <= ratio <= cfg["max_ratio"] + 0.15):
                    continue
            seen_now.add(lid)
            n += 1
            posts.append({"ratio": ratio, "s": s, "r": r, "lid": lid, "title": title, "price": price,
                          "value": value, "kind": kind, "profit": profit, "hub": hub,
                          "cond": cond_label, "factor": factor})
        print(f"[info] {s['query']} @ {hub['name']}: {len(rows)} new, {n} candidates")

    posts.sort(key=lambda p: p["ratio"])
    posts = verify(posts[:cfg.get("max_verify", 10)], cfg)
    sent = 0
    for p in posts[:cfg["max_posts"]]:
        r, s, title = p["r"], p["s"], p["title"]
        city, st = first(r, "city"), first(r, "state")
        where = ", ".join(str(x) for x in (city, st) if x) or first(r, "locationText", default="")
        point = geocode(city, st, geo)
        if not point and first(r, "distanceKm") is not None:
            point = [p["hub"]["lat"], p["hub"]["lon"]]  # rough: near the hub it was found from
        pings = who_to_ping(users, s.get("cat", ""), point, p["profit"])
        label = "sealed/new" if p["kind"] == "new" else "used"
        comp_url = ("https://www.ebay.com/sch/i.html?LH_Sold=1&LH_Complete=1&LH_ItemCondition="
                    + ("1000" if p["kind"] == "new" else "3000") + "&_nkw=" + urllib.parse.quote(p["q"]))
        c = p["comp"]
        lines = [f"**${p['price']:,.0f}** on Marketplace",
                 f"📊 {c['count']} {label} eBay sales of *{p['q']}* (30 days): median **${p['value']:,.0f}**, "
                 f"most between ${c['p25']:,.0f} and ${c['p75']:,.0f}",
                 f"💰 Est. profit: **~${p['profit']:,.0f}** after 13% eBay fees and ~${p['ship']} shipping",
                 f"📍 {where}"]
        seller = first(r, "condition")
        lines.append(f"🏷️ Condition: **{p.get('cond', 'Used')}**" + (f" (seller marked: {seller})" if seller and seller != p.get('cond') else "")
                     + f" · compared with eBay **{'new/sealed' if p['kind'] == 'new' else 'used'}** sales"
                     + (", value cut 15% for fair condition" if p.get("factor", 1) < 1 else ""))
        embed = {"title": title[:256], "url": first(r, "url"), "description": "\n".join(lines), "color": 0x1877F2,
                 "footer": {"text": "Local flip · auto-removed after 24h · check it in person, test it, make sure it isn't stolen"}}
        if first(r, "imageUrl"):
            embed["thumbnail"] = {"url": r["imageUrl"]}
        buttons = [{"type": 2, "style": 5, "label": "Open listing", "url": first(r, "url")},
                   {"type": 2, "style": 5, "label": f"eBay {label} sales", "url": comp_url}]
        item = {"title": title, "url": first(r, "url"), "price": p["price"], "pct": round((1 - p["ratio"]) * 100),
                "text": f"{title} {s['query']} {where}", "image": first(r, "imageUrl")}
        if args.dry_run:
            print("  WOULD POST:", f"${p['price']:,.0f} vs {label} ${p['value']:,.0f}", title[:60], "| ping", len(pings))
            continue
        res = worker_call("/post", {"channel": cfg["channel_id"], "embeds": [embed],
                                    "components": [{"type": 1, "components": [b for b in buttons if b["url"]]}],
                                    "ping": pings, "feed": "local-flips", "items": [item]})
        if res and res.get("ok"):
            state["posted"][p["lid"]] = int(time.time())
            sent += 1
            notify("local-flips", [item])
        else:
            print(f"[warn] post failed: {res}")
        time.sleep(1)
    cut = time.time() - 30 * 86400
    state["posted"] = {k: v for k, v in state["posted"].items() if v > cut}
    if not args.dry_run:
        save_json("localflips_state.json", state)
        save_json(GEO, geo)
    print(f"[info] posted {sent}")


if __name__ == "__main__":
    main()
