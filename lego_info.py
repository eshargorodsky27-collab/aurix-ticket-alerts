"""LEGO set facts for #lego-deals posts: official US retail price, pieces, retiring date, and what the
sealed set resells for on eBay.

Retail price, pieces and dates come from Brickset (brickset.com), the main LEGO set database, through
its free official API. Set BRICKSET_API_KEY (request one at brickset.com/tools/webservices/requestkey).
Without a key, posts just skip those lines. Results are cached for 30 days (the free key allows
100 lookups a day; a set's facts rarely change).
"""
import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import date, datetime

from apify_util import UA, load_json, save_json

CACHE = "lego_cache.json"
API = "https://brickset.com/api/v3.asmx/getSets"


def set_number(title):
    """The set number in a deal title: '(42173)', 'set 10353', '75400 Plo Koon' -> '42173'."""
    m = re.search(r"\((\d{4,6})(?:-\d)?\)", title) or re.search(r"\b(?:set\s*#?\s*)?(\d{5})\b(?!\s*(?:pcs|pieces|piece|-piece))", title, re.I)
    return m.group(1) if m else None


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def key_ok():
    """True if BRICKSET_API_KEY is accepted by Brickset (prints the reason if not)."""
    key = os.environ.get("BRICKSET_API_KEY", "").strip()
    if not key:
        print("[info] BRICKSET_API_KEY not set")
        return False
    if key.startswith("http"):
        print("[warn] BRICKSET_API_KEY looks like a URL (a Discord webhook?), not a Brickset API key")
        return False
    try:
        d = _get("https://brickset.com/api/v3.asmx/checkKey?" + urllib.parse.urlencode({"apiKey": key}))
        print(f"[info] Brickset key check: {d.get('status')} {d.get('message') or ''}")
        return d.get("status") == "success"
    except Exception as e:
        print(f"[warn] Brickset key check failed: {e}")
        return False


# ---- LEGO.com catalog through Apify: the stand-in until the Brickset key works ----
CATALOG = "lego_catalog.json"
LEGO_ACTOR = "bakos_bence/lego-products"
RETIRING_URL = "https://www.lego.com/en-us/categories/retiring-soon"
THEMES = ["star-wars", "technic", "city", "icons", "harry-potter", "marvel", "ninjago", "minecraft", "speed-champions",
          "disney", "friends", "architecture", "ideas", "creator-3-in-1", "botanicals", "super-mario", "jurassic-world",
          "dc", "animal-crossing", "fortnite", "wicked", "formula-1", "art", "classic", "duplo", "dreamzzz", "sonic-the-hedgehog",
          "the-legend-of-zelda", "lord-of-the-rings", "bluey", "one-piece", "pokemon"]


def _rows_to_sets(rows, retiring=False):
    out = {}
    for r in rows or []:
        num = str(r.get("productCode") or r.get("sku") or "").strip()
        if not re.fullmatch(r"\d{4,6}", num):
            m = re.match(r"\s*(\d{4,6})\b", str(r.get("title") or "")) or re.search(r"-(\d{4,6})/?$", str(r.get("url") or ""))
            num = m.group(1) if m else ""
        try:
            price = float(r.get("price"))
        except (TypeError, ValueError):
            price = None
        if not num or not price or str(r.get("currency") or "USD").upper() != "USD":
            continue
        name = re.sub(r"^\s*\d{4,6}\s*", "", str(r.get("title") or "")).strip()
        out[num] = {"name": name, "price": price, "url": r.get("url"), "retiring": retiring}
    return out


def refresh_catalog(full_days=14, retiring_days=7, max_items=1500):
    """Pull official US prices from LEGO.com (and the Retiring Soon list) when the saved copy is old.
    Costs about $1.25 per 1,000 sets through Apify, so the full pull runs every two weeks only."""
    from apify_util import run_actor
    cat = load_json(CATALOG, {"sets": {}})
    if not os.environ.get("APIFY_TOKEN"):
        return cat
    now, changed = time.time(), False
    if now - cat.get("retiring_at", 0) > retiring_days * 86400:
        try:
            got = _rows_to_sets(run_actor(LEGO_ACTOR, {"startUrls": [{"url": RETIRING_URL}], "maxItems": 250}, timeout=280), retiring=True)
            if got:
                for s in cat["sets"].values():
                    s["retiring"] = False
                cat["sets"].update(got)
                cat["retiring_at"], changed = now, True
                print(f"[lego] LEGO.com retiring soon: {len(got)} sets")
        except Exception as e:
            print(f"[warn] LEGO.com retiring list: {e}")
    if now - cat.get("at", 0) > full_days * 86400:
        got = {}
        fails = 0
        for t in THEMES:                            # one theme per run: a bad page then costs one small run, not the batch
            if len(got) >= max_items or fails >= 3:
                break
            try:
                rows = run_actor(LEGO_ACTOR, {"startUrls": [{"url": f"https://www.lego.com/en-us/themes/{t}"}],
                                              "maxItems": 120}, timeout=200)
                got.update(_rows_to_sets(rows))
                fails = 0
            except Exception as e:
                fails += 1
                print(f"[warn] LEGO.com catalog ({t}): {str(e)[:160]}")
        if fails >= 3:
            print("[warn] LEGO.com theme pages keep failing, keeping the catalog as it is")
        if got:
            for num, s in got.items():
                s["retiring"] = bool(cat["sets"].get(num, {}).get("retiring"))
            cat["sets"].update(got)
            cat["at"], changed = now, True
            print(f"[lego] LEGO.com catalog: {len(got)} sets priced")
    if changed:
        save_json(CATALOG, cat)
    return cat


def _from_catalog(num):
    s = (load_json(CATALOG, {"sets": {}}).get("sets") or {}).get(str(num))
    if not s:
        return None
    return {"name": s.get("name"), "theme": None, "year": None, "pieces": None, "msrp": s.get("price"), "exit": None,
            "availability": "retiring soon" if s.get("retiring") else "available", "image": None, "retiring": bool(s.get("retiring")),
            "url": s.get("url"), "source": "lego.com"}


def lookup(num, cache=None):
    """{name, theme, year, pieces, msrp, exit, status, image} for a set, or None."""
    key = os.environ.get("BRICKSET_API_KEY", "").strip()
    cache = cache if cache is not None else load_json(CACHE, {})
    hit = cache.get(num)
    if hit and hit.get("info") and time.time() - hit.get("_at", 0) < 30 * 86400:
        return hit.get("info")
    if not key or key.startswith("http"):
        return _from_catalog(num)      # no Brickset key yet: use LEGO.com prices
    info = None
    try:
        q = urllib.parse.urlencode({"apiKey": key, "userHash": "", "params": json.dumps({"setNumber": f"{num}-1"})})
        d = _get(f"{API}?{q}")
        if d.get("status") != "success":
            print(f"[warn] Brickset said: {d.get('status')} {str(d.get('message'))[:120]} (check BRICKSET_API_KEY)")
            return _from_catalog(num)  # bad key or limit: don't cache, use LEGO.com prices meanwhile
        s = (d.get("sets") or [None])[0]
        if s:
            us = (s.get("LEGOCom") or {}).get("US") or {}
            exit_ = s.get("exitDate") or us.get("dateLastAvailable")
            info = {"name": s.get("name"), "theme": s.get("theme"), "year": s.get("year"),
                    "pieces": s.get("pieces"), "msrp": us.get("retailPrice"), "exit": (exit_ or "")[:10] or None,
                    "availability": s.get("availability"),
                    "image": (s.get("image") or {}).get("thumbnailURL")}
    except Exception as e:
        print(f"[warn] Brickset {num}: {e}")
        return _from_catalog(num)  # don't cache errors
    cache[num] = {"info": info, "_at": time.time()}
    return info


def status(info):
    """'Retired', 'Retiring Mar 2027' or 'Available' from the set's exit date."""
    if not info:
        return None
    ex = info.get("exit")
    if ex:
        try:
            d = datetime.strptime(ex, "%Y-%m-%d").date()
            if d <= date.today():
                return "🔴 Retired: no longer sold by LEGO"
            if (d - date.today()).days <= 200:
                return f"🟠 Retiring {d:%b %Y}: resale usually climbs after"
        except ValueError:
            pass
    if info.get("retiring"):
        return "🟠 On LEGO.com's Retiring Soon list: resale usually climbs after"
    if "retired" in str(info.get("availability") or "").lower():
        return "🔴 Retired: no longer sold by LEGO"
    return "🟢 Still sold by LEGO"


def resale(num):
    """Median recent eBay sale of this set NEW/sealed (uses the shared eBay cache; needs Apify)."""
    try:
        from comps import ebay_comps
        c = ebay_comps([f"lego {num}"], condition="new", max_results=10, max_age_days=7,
                       filters={f"lego {num}": {"must": ["lego", num], "not": ["used", "built", "incomplete", "no box", "minifig", "lot"]}})
        r = c.get(f"lego {num}") or {}
        return float(r["median"]) if r.get("median") and (r.get("count") or 0) >= 3 else None
    except Exception as e:
        print(f"[warn] eBay resale {num}: {e}")
        return None


def enrich(title, price, cache):
    """Facts + numbers for one deal. Returns {} when the title has no set number."""
    num = set_number(title)
    if not num:
        return {}
    info = lookup(num, cache)
    out = {"num": num, "info": info, "status": status(info)}
    if info and info.get("msrp") and price:
        out["msrp"] = float(info["msrp"])
        out["off"] = round((1 - price / out["msrp"]) * 100)
    if os.environ.get("APIFY_TOKEN"):
        out["resale"] = resale(num)
    return out


def save(cache):
    save_json(CACHE, cache)
