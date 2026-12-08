"""Turn members' ZIP codes + driving ranges into as few Marketplace search areas as possible.

Members whose circles overlap share one search: the area is centred on the member with the
most neighbours and its radius is stretched just enough to cover every member's own range.
Each member is still only pinged for listings inside their own range (see who_to_ping), so a
bigger shared circle never means irrelevant pings, only fewer, cheaper searches.
"""
import math

MI = 1.609344


def miles_between(a_lat, a_lon, b_lat, b_lon):
    p = math.pi / 180
    h = (math.sin((b_lat - a_lat) * p / 2) ** 2
         + math.cos(a_lat * p) * math.cos(b_lat * p) * math.sin((b_lon - a_lon) * p / 2) ** 2)
    return 2 * 3959 * math.asin(math.sqrt(h))


def build_areas(users, max_radius_mi=60, join_mi=30, default_cats=None):
    """users: {uid: {lat, lon, miles, cats, paused, place, zip}} -> list of areas
    [{name, lat, lon, radius_km, cats:set, members:[uid]}]"""
    active = {uid: u for uid, u in users.items()
              if u.get("lat") is not None and not u.get("paused") and (u.get("cats") or default_cats)}
    left = set(active)

    def reach(c, u):  # how far from centre c this member's own circle extends
        return miles_between(c["lat"], c["lon"], u["lat"], u["lon"]) + float(u.get("miles") or 25)

    areas = []
    while left:
        # seed: the member with the most other members nearby (dense areas first)
        seed = max(left, key=lambda a: sum(
            1 for b in left if miles_between(active[a]["lat"], active[a]["lon"], active[b]["lat"], active[b]["lon"]) <= join_mi))
        c = active[seed]
        members = [seed]
        for uid in sorted(left - {seed}, key=lambda b: miles_between(c["lat"], c["lon"], active[b]["lat"], active[b]["lon"])):
            u = active[uid]
            if miles_between(c["lat"], c["lon"], u["lat"], u["lon"]) <= join_mi and reach(c, u) <= max_radius_mi:
                members.append(uid)
        radius = min(max_radius_mi, max(reach(c, active[m]) for m in members))
        cats = set()
        for m in members:
            cats |= set(active[m].get("cats") or default_cats or [])
        areas.append({"name": c.get("place") or c.get("zip") or seed, "lat": c["lat"], "lon": c["lon"],
                      "radius_km": round(radius * MI), "cats": cats, "members": members})
        left -= set(members)
    return areas


if __name__ == "__main__":  # quick self-check
    demo = {
        "a": {"lat": 40.31, "lon": -74.25, "miles": 25, "cats": ["gpu"], "place": "Colts Neck"},
        "b": {"lat": 40.36, "lon": -74.17, "miles": 20, "cats": ["console"], "place": "Holmdel"},
        "c": {"lat": 40.73, "lon": -73.99, "miles": 10, "cats": ["pokemon"], "place": "Manhattan"},
        "d": {"lat": 39.95, "lon": -75.16, "miles": 30, "cats": ["gpu", "tools"], "place": "Philadelphia"},
        "e": {"lat": 34.05, "lon": -118.24, "miles": 40, "cats": ["golf"], "place": "Los Angeles"},
        "f": {"lat": 40.30, "lon": -74.20, "miles": 25, "cats": ["gpu"], "paused": True},
    }
    for a in build_areas(demo):
        print(a["name"], a["radius_km"], "km", sorted(a["cats"]), a["members"])
