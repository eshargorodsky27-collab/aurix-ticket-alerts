"""eBay sold-price comps (Apify alextyt/ebay-sold-listings-scraper), cached so each
search term costs at most once every few days (~$0.05 per refresh)."""
from datetime import datetime, timedelta, timezone

from apify_util import load_json, run_actor, save_json

ACTOR = "alextyt/ebay-sold-listings-scraper"
CACHE = "comps_cache.json"


def ebay_comps(terms, days=30, max_results=20, condition="any", max_age_days=4):
    """Return {term: {"median", "p25", "p75", "count"}} for each term (cached)."""
    cache = load_json(CACHE, {})
    now = datetime.now(timezone.utc)
    stale = [t for t in terms if t not in cache or
             datetime.fromisoformat(cache[t]["at"]) < now - timedelta(days=max_age_days)]
    if stale:
        try:
            rows = run_actor(ACTOR, {"keywords": stale, "marketplace": "ebay.com", "condition": condition,
                                     "maxResults": max_results * len(stale), "daysBack": days,
                                     "withAnalytics": True}, timeout=280)
        except Exception as e:
            print(f"[warn] eBay comps: {e}")
            rows = []
        for r in rows:
            if r.get("_type") == "price_distribution_summary" and r.get("keyword", r.get("query")) in stale:
                k = r.get("keyword", r.get("query"))
                cache[k] = {"median": r.get("median"), "p25": r.get("p25"), "p75": r.get("p75"),
                            "count": r.get("count"), "at": now.isoformat()}
        # fallback when the summary record has no keyword field: compute from rows
        for t in stale:
            if t in cache and datetime.fromisoformat(cache[t]["at"]) >= now - timedelta(minutes=30):
                continue
            prices = sorted(float(r["soldPrice"]) for r in rows
                            if r.get("keyword") == t and r.get("soldPrice") is not None)
            if prices:
                n = len(prices)
                cache[t] = {"median": prices[n // 2], "p25": prices[n // 4], "p75": prices[(3 * n) // 4],
                            "count": n, "at": now.isoformat()}
        save_json(CACHE, cache)
    return {t: cache[t] for t in terms if t in cache}
