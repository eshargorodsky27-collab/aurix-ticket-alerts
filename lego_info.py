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


def lookup(num, cache=None):
    """{name, theme, year, pieces, msrp, exit, status, image} for a set, or None."""
    key = os.environ.get("BRICKSET_API_KEY")
    cache = cache if cache is not None else load_json(CACHE, {})
    hit = cache.get(num)
    if hit and time.time() - hit.get("_at", 0) < 30 * 86400:
        return hit.get("info")
    if not key:
        return None
    info = None
    try:
        q = urllib.parse.urlencode({"apiKey": key, "userHash": "", "params": json.dumps({"setNumber": f"{num}-1"})})
        d = _get(f"{API}?{q}")
        if d.get("status") != "success":
            print(f"[warn] Brickset said: {d.get('status')} {str(d.get('message'))[:120]} (check BRICKSET_API_KEY)")
            return None  # bad key or limit: don't cache, try again next run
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
        return None  # don't cache errors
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
