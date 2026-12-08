"""eBay sold-price comps (Apify caffein.dev/ebay-sold-listings), cached so each
search term costs at most once every few days."""
import re
from datetime import datetime, timedelta, timezone

from apify_util import load_json, run_actor, save_json

ACTOR = "caffein.dev/ebay-sold-listings"
CACHE = "comps_cache.json"
JUNK = re.compile(r"for parts|parts only|not working|broken|as[- ]is|\bpcb\b|\bboard only|box only|empty box|\bcase only|backplate|\bfan(s)? only|cooler only|no chip|replacement|bracket|heatsink|cable|\bdonor\b", re.I)


def _price(v):
    m = re.search(r"\d[\d,]*(?:\.\d+)?", str(v or ""))
    return float(m.group(0).replace(",", "")) if m else None


def real_sale(r):
    """Only sales whose price is what the buyer actually paid. eBay shows the ASKING price on
    accepted Best Offers (real price is lower and hidden), and a price range on multi-variant
    listings; both overstate value, so they are left out."""
    if r.get("isBestOfferAccepted") or r.get("listingType") == "best_offer_accepted":
        return False
    return not r.get("soldPriceMax")


# strict eBay condition ids: 1000 = New (sealed), 3000 = Used. "New other / open box" and
# "for parts" are left out so neither side gets dragged up or down.
COND_IDS = {"new": 1000, "used": 3000}
SEALED_WORDS = re.compile(r"\b(sealed|brand new|bnib|nisb|new in box|unopened|never opened)\b", re.I)
OPENED_WORDS = re.compile(r"\b(used|pre-?owned|open(ed)? box|opened|like new|refurbished|renewed|tested|no box)\b", re.I)


def ebay_comps(terms, days=30, max_results=20, condition="any", max_age_days=4, filters=None):
    """Return {term: {"median", "p25", "p75", "count"}} for each term (cached).
    filters: optional {term: {"must": [...], "not": [...]}} applied to eBay titles, so e.g.
    "rtx 4090" sales don't include 4090 laptops, coolers or prebuilt PCs."""
    filters = filters or {}
    cache = load_json(CACHE, {})
    now = datetime.now(timezone.utc)
    def key(t):
        k = t if condition == "any" else f"{t}|{condition}|c2"
        return k + "|f3" if t in filters else k

    def has(low, words):
        return any(re.search(r"\b" + re.escape(w) + r"\b", low) for w in words)

    def keep(t, title):
        low = (title or "").lower()
        f = filters.get(t) or {}
        # eBay sellers mislabel condition: keep sealed listings out of "used" sales and opened ones out of "new"
        if condition == "used" and SEALED_WORDS.search(low) or condition == "new" and OPENED_WORDS.search(low):
            return False
        if JUNK.search(low) or not all(any(a in low for a in w.split("|")) for w in f.get("must", [])) \
                or has(low, f.get("not", [])):
            return False
        return not (has(low, f.get("acc", [])) and not has(low, f.get("allow", [])))
    stale = [t for t in terms if key(t) not in cache or
             datetime.fromisoformat(cache[key(t)]["at"]) < now - timedelta(days=max_age_days)]
    if stale:
        try:
            rows = run_actor(ACTOR, {"keywords": stale, "ebaySite": "ebay.com", "daysToScrape": days,
                                     "count": max_results, "itemCondition": condition,
                                     **({"conditionId": COND_IDS[condition]} if condition in COND_IDS else {}),
                                     "itemLocation": "domestic"}, timeout=280)
        except Exception as e:
            print(f"[warn] eBay comps: {e}")
            rows = []
        for t in stale:
            prices = sorted(p for p in (_price(r.get("soldPrice")) for r in rows
                                        if (r.get("keyword") or r.get("input")) == t
                                        and real_sale(r) and keep(t, r.get("title"))) if p)
            if len(prices) >= 6:  # drop the cheapest and priciest 10%: mislabeled and bundle outliers
                cut = len(prices) // 10
                prices = prices[cut:len(prices) - cut] if cut else prices
            if prices:
                n = len(prices)
                cache[key(t)] = {"median": prices[n // 2], "p25": prices[n // 4], "p75": prices[(3 * n) // 4],
                            "low": prices[0], "high": prices[-1], "count": n, "at": now.isoformat()}
        save_json(CACHE, cache)
    return {t: cache[key(t)] for t in terms if key(t) in cache}
