"""Daily run: discover -> score -> verify -> write data and site/deals.json.

    python -m collector.run            # real run, spends SerpApi searches
    python -m collector.run --dry-run  # print today's plan, spend nothing
    python -m collector.run --build    # rebuild deals.json from stored data only
    python -m collector.run --watches-only  # check just the watchlist trips (one search each)
"""

import json
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import plan, score, serp

ROOT = Path(__file__).resolve().parent.parent
OBS_DIR = ROOT / "data" / "observations"
VER_DIR = ROOT / "data" / "verified"
WATCH_DIR = ROOT / "data" / "watches"
# One-airline prices run higher than a route's cheapest fare, so they get their own history.
FARE_OBS_DIR = ROOT / "data" / "fare_watches" / "observations"
FARE_VER_DIR = ROOT / "data" / "fare_watches" / "verified"
DEALS = ROOT / "site" / "deals.json"

HISTORY_DAYS = 90
DEAL_TTL_DAYS = 3
MENTION_MAX_POSITION = 0.35   # honorable mention: within the bottom 35% of the typical range
MENTION_LIMIT = 6
SPARK_POINTS = 30         # days of price history sent to the page per card
MAX_DETOUR = 1.75         # skip itineraries this many times longer than the fastest option
TRIP_DAYS = {1: 3, 2: 7, 3: 14}
DURATION_LABEL = {1: "weekend", 2: "week", 3: "two weeks"}


def _read(dirpath, since):
    rows = []
    for f in sorted(dirpath.glob("*.jsonl")):
        if f.stem < since.strftime("%Y-%m"):
            continue
        with f.open() as fh:
            rows += [r for r in map(json.loads, fh) if r["date"] >= since.isoformat()]
    return rows


def _append(dirpath, rows, today):
    if not rows:
        return
    dirpath.mkdir(parents=True, exist_ok=True)
    with (dirpath / f"{today:%Y-%m}.jsonl").open("a") as fh:
        for r in rows:
            fh.write(json.dumps(r, separators=(",", ":")) + "\n")


def parse_explore(body, query, today):
    rows = []
    for d in body.get("destinations", []):
        code = (d.get("destination_airport") or {}).get("code")
        gps = d.get("gps_coordinates") or {}
        if not (code and d.get("flight_price") and d.get("start_date") and "latitude" in gps):
            continue
        start = date.fromisoformat(d["start_date"])
        end = d.get("end_date") or (start + timedelta(days=TRIP_DAYS[query["travel_duration"]])).isoformat()
        rows.append({
            "date": today.isoformat(),
            "origin": query["origin"],
            "dest": code,
            "name": d.get("name"),
            "country": d.get("country"),
            "miles": round(score.miles_from_nyc(gps["latitude"], gps["longitude"])),
            "price": d["flight_price"],
            "start": d["start_date"],
            "end": end,
            "duration": query["travel_duration"],
            "airline": d.get("airline"),
            "airline_code": d.get("airline_code"),
            "stops": d.get("number_of_stops"),
            "thumbnail": d.get("thumbnail"),
        })
    return rows


def route_history(observations):
    """(origin, dest, duration) -> daily-minimum effective prices. Weekends and week-long trips price differently."""
    daily = defaultdict(dict)
    for o in observations:
        p = score.effective_price(o["price"], o.get("airline_code"))
        day = daily[(o["origin"], o["dest"], o["duration"])]
        day[o["date"]] = min(p, day.get(o["date"], p))
    return {k: list(v.values()) for k, v in daily.items()}


def route_daily(observations):
    """(origin, dest, duration) -> {date: lowest listed price that day}, for showing movement."""
    daily = defaultdict(dict)
    for o in observations:
        day = daily[(o["origin"], o["dest"], o["duration"])]
        day[o["date"]] = min(o["price"], day.get(o["date"], o["price"]))
    return daily


def movement(series, latest_date, latest_price):
    """Price movement fields for a card. series is {date: price}; the latest point overrides that day's entry."""
    # Listings newer than the card's own check are left out, so the last point is always the price shown.
    series = {d: p for d, p in series.items() if d < latest_date}
    points = sorted({**series, latest_date: latest_price}.items())[-SPARK_POINTS:]
    earlier = [(d, p) for d, p in points if d < latest_date]
    prev = earlier[-1] if earlier else None
    return {
        "history": [[d, p] for d, p in points],
        "change": latest_price - prev[1] if prev else None,
        "change_since": prev[0] if prev else None,
        "change_total": latest_price - points[0][1] if len(earlier) > 1 else None,
        "first_date": points[0][0],
    }


def best_nyc_price(observations, dest, since):
    prices = [score.effective_price(o["price"], o.get("airline_code")) for o in observations
              if o["origin"] == "NYC" and o["dest"] == dest and o["date"] >= since.isoformat()]
    return min(prices) if prices else None


def pick_candidates(todays, observations, verified, slots, today, min_price=0):
    """Rank today's observations and choose which to spend verification calls on. Fares must be over min_price."""
    history = route_history(observations)
    curve = score.fit_distance_curve(todays)

    recent = {}
    for v in verified:
        if v["date"] >= (today - timedelta(days=DEAL_TTL_DAYS)).isoformat():
            recent[(v["origin"], v["dest"])] = v["price"]

    ranked = []
    for o in todays:
        key = (o["origin"], o["dest"])
        if o["price"] <= min_price:
            continue
        if key in recent and o["price"] > 0.9 * recent[key]:
            continue  # checked recently and it hasn't dropped another 10%
        if o["origin"] == "EWR":
            nyc = best_nyc_price(observations, o["dest"], today - timedelta(days=7))
            eff = score.effective_price(o["price"], o.get("airline_code"))
            if not score.ewr_passes(eff, "great", nyc):
                continue
        s = score.candidate_score(o, history.get((*key, o["duration"]), []), curve)
        ranked.append((s, o))
    ranked.sort(key=lambda t: t[0])

    chosen, seen, ewr = [], set(), 0
    for _, o in ranked:
        key = (o["origin"], o["dest"])
        if key in seen:
            continue
        if o["origin"] == "EWR":
            if ewr >= plan.VERIFY_EWR_MAX:
                continue
            ewr += 1
        seen.add(key)
        chosen.append(o)
        if len(chosen) >= slots:
            break
    return chosen


def _departs_from(option):
    return ((option.get("flights") or [{}])[0].get("departure_airport") or {}).get("id")


def best_itinerary(body, airports=None):
    """Cheapest itinerary that isn't a long detour, optionally limited to some departure airports."""
    options = (body.get("best_flights") or []) + (body.get("other_flights") or [])
    options = [o for o in options if o.get("price") and o.get("total_duration")]
    if not options:
        return None
    # Judge detours against the fastest option from any airport, so a slow-only airport doesn't get a pass.
    fastest = min(o["total_duration"] for o in options)
    ok = [o for o in options if o["total_duration"] <= MAX_DETOUR * fastest
          and (airports is None or _departs_from(o) in airports)]
    return min(ok, key=lambda o: o["price"]) if ok else None


def _airline_code(legs):
    codes = {(leg.get("flight_number") or "").split(" ")[0] for leg in legs}
    ulcc = sorted(codes & score.ULCC)
    return ulcc[0] if ulcc else (legs[0].get("flight_number") or "").split(" ")[0]


def parse_watch(body, watch, today):
    """One row per daily check of a watched trip: best JFK/LGA fare, and EWR's only if it clearly wins.

    A watch with its own departure_id doesn't start in New York, so the best fare from any of its airports wins.
    """
    if "departure_id" in watch:
        nyc, ewr, pick = None, None, best_itinerary(body)
    else:
        nyc, ewr = best_itinerary(body, {"JFK", "LGA"}), best_itinerary(body, {"EWR"})
        pick = nyc
    saving = None
    if ewr and (not nyc or score.ewr_passes(_eff(ewr), "great", _eff(nyc))):
        pick, saving = ewr, (_eff(nyc) - _eff(ewr) if nyc else None)
    if not pick:
        return None
    legs = pick["flights"]
    insights = body.get("price_insights") or {}
    # The detour filter can hide a much cheaper long-layover option; for a trip you're set on, that's worth knowing.
    options = [o for o in (body.get("best_flights") or []) + (body.get("other_flights") or []) if o.get("price")]
    cheapest = min(options, key=lambda o: o["price"])
    alt = None
    if cheapest["price"] < pick["price"]:
        alt = {"price": cheapest["price"], "airport": _departs_from(cheapest),
               "stops": len(cheapest["flights"]) - 1, "minutes": cheapest.get("total_duration")}
    return {
        "date": today.isoformat(),
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "id": watch["id"],
        "price": pick["price"],
        "airport": _departs_from(pick),
        "arrives": (legs[-1].get("arrival_airport") or {}).get("id"),
        "ewr_saving": saving,
        "alt": alt,
        "nyc_price": nyc["price"] if nyc else None,
        "ewr_price": ewr["price"] if ewr else None,
        "airline": legs[0].get("airline"),
        "airline_code": _airline_code(legs),
        "stops": len(legs) - 1,
        "insights": {k: insights.get(k) for k in ("lowest_price", "price_level", "typical_price_range")},
        "url": (body.get("search_metadata") or {}).get("google_flights_url"),
    }


def _eff(option):
    return score.effective_price(option["price"], _airline_code(option["flights"]))


def build_watches(watch_rows, today):
    """Latest check per active watch plus how the price has moved since we started looking."""
    out = []
    for w in plan.active_watches(today):
        rows = [r for r in watch_rows if r["id"] == w["id"]]
        if not rows:
            out.append({**w, "pending": True})
            continue
        latest, low = rows[-1], min(rows, key=lambda r: r["price"])
        rng = latest["insights"].get("typical_price_range")
        eff = score.effective_price(latest["price"], latest.get("airline_code"))
        out.append({
            **w, **{k: latest[k] for k in ("price", "airport", "arrives", "ewr_saving", "airline", "stops", "url", "checked_at")},
            "is_ewr": latest["airport"] == "EWR",
            "alt": latest.get("alt"),
            "bare_fare": latest.get("airline_code") in score.ULCC,
            "level": latest["insights"].get("price_level"),
            "typical": rng,
            "tier": score.tier(eff, latest["insights"]),
            "under_pct": round(100 * (rng[0] - eff) / rng[0]) if rng and rng[0] else None,
            **movement({r["date"]: r["price"] for r in rows}, latest["date"], latest["price"]),
            "lowest_seen": low["price"],
            "lowest_seen_on": low["date"],
            "days_tracked": len({r["date"] for r in rows}),
            "days_out": (date.fromisoformat(w["start"]) - today).days,
        })
    return out


def parse_flights(body, obs, today):
    best = best_itinerary(body)
    if not best:
        return None
    legs = best.get("flights") or [{}]
    return {
        "date": today.isoformat(),
        "verified_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "origin": obs["origin"],
        "airport": (legs[0].get("departure_airport") or {}).get("id"),
        "dest": obs["dest"],
        "name": obs["name"],
        "country": obs["country"],
        "miles": obs["miles"],
        "price": best["price"],
        "start": obs["start"],
        "end": obs["end"],
        "duration": obs["duration"],
        "airline": legs[0].get("airline") or obs.get("airline"),
        "airline_code": _airline_code(legs),
        "stops": len(legs) - 1,
        "insights": {k: (body.get("price_insights") or {}).get(k)
                     for k in ("lowest_price", "price_level", "typical_price_range")},
        "url": (body.get("search_metadata") or {}).get("google_flights_url"),
        "thumbnail": obs.get("thumbnail"),
    }


def _cards(observations, verified, today):
    """One card per recently verified route, tier set to None when it misses the bar. Applies the EWR gate."""
    history, daily = route_history(observations), route_daily(observations)
    cutoff = (today - timedelta(days=DEAL_TTL_DAYS)).isoformat()
    latest = {}
    for v in verified:
        if v["date"] >= cutoff and v["start"] > today.isoformat():
            latest[(v["origin"], v["dest"])] = v  # rows are in date order, last one wins

    cards = []
    for (origin, dest), v in latest.items():
        eff = score.effective_price(v["price"], v.get("airline_code"))
        z = score.robust_z(eff, history.get((origin, dest, v["duration"]), []))
        t = score.tier(eff, v.get("insights"), z)
        saving = None
        if origin == "EWR":
            nyc = latest.get(("NYC", dest))
            nyc_price = (score.effective_price(nyc["price"], nyc.get("airline_code")) if nyc
                         else best_nyc_price(observations, dest, today - timedelta(days=7)))
            if not score.ewr_passes(eff, "great", nyc_price):
                continue  # doesn't beat JFK/LGA by enough to show anywhere
            if t == "good":
                t = None  # EWR needs great+ to be a deal; a merely good one can still earn a mention
            saving = nyc_price - eff if nyc_price else None
        rng = (v.get("insights") or {}).get("typical_price_range")
        cards.append({
            "tier": t,
            "origin": v.get("airport") or ("EWR" if origin == "EWR" else "JFK/LGA"),
            "is_ewr": origin == "EWR",
            "ewr_saving": saving,
            "dest": dest,
            "name": v["name"],
            "country": v["country"],
            "domestic": v["country"] == "United States",
            "price": v["price"],
            "typical": rng,
            "under_pct": round(100 * (rng[0] - eff) / rng[0]) if rng and rng[0] else None,
            "position": round((eff - rng[0]) / (rng[1] - rng[0]), 2) if rng and rng[1] > rng[0] else None,
            "z": round(z, 1) if z is not None else None,
            "start": v["start"],
            "end": v["end"],
            "trip": DURATION_LABEL[v["duration"]],
            "airline": v["airline"],
            "stops": v["stops"],
            "bare_fare": v.get("airline_code") in score.ULCC,
            "url": v["url"],
            "thumbnail": v.get("thumbnail"),
            "verified_at": v["verified_at"],
            **movement(daily.get((origin, dest, v["duration"]), {}), v["date"], v["price"]),
        })
    return cards


def build_deals(observations, verified, today):
    deals = [c for c in _cards(observations, verified, today) if c["tier"]]
    deals.sort(key=lambda d: (score.TIER_RANK[d["tier"]], d["is_ewr"], -(d["under_pct"] or 0)))
    return deals


def build_mentions(observations, verified, today):
    """Near misses for days with no deals: checked fares sitting in the low end of Google's typical range."""
    near = [c for c in _cards(observations, verified, today)
            if not c["tier"] and c["position"] is not None and c["position"] <= MENTION_MAX_POSITION]
    near.sort(key=lambda c: (c["is_ewr"], c["position"]))
    return near[:MENTION_LIMIT]


def check_fare_watch(watch, observations, verified, today):
    """Spend two searches on a fare watch: list the airline's fares, then verify the most promising one.

    Returns (new observations, new verified rows), both tagged with the watch id.
    """
    q = plan.fare_watch_query(watch, today)
    body = serp.explore(q["departure_id"], q["travel_duration"], q["month"], q["arrival_area_id"], airline=watch["airline"])
    found = [{**r, "id": watch["id"]} for r in parse_explore(body, q, today)]
    print(f"fare watch {watch['id']} -> {q['area'] or 'North America'} dur={q['travel_duration']}: {len(found)} destinations, "
          f"{sum(r['price'] > watch['min_price'] for r in found)} over ${watch['min_price']}")
    past = [r for r in observations if r["id"] == watch["id"]]
    checked = [r for r in verified if r["id"] == watch["id"]]
    new = []
    for o in pick_candidates(found, past + found, checked, 1, today, watch["min_price"]):
        try:
            v = parse_flights(serp.flights(q["departure_id"], o["dest"], o["start"], o["end"], airline=watch["airline"]), o, today)
        except serp.SerpError as e:
            print(f"fare watch {watch['id']} verify failed {o['dest']}: {e}", file=sys.stderr)
            continue
        if v:
            print(f"fare watch {watch['id']}: {v['airport']}-{v['dest']} ${v['price']} level={v['insights']['price_level']} "
                  f"typical={v['insights']['typical_price_range']}")
            new.append({**v, "id": watch["id"]})
    return found, new


def build_fare_watches(observations, verified, today):
    """Each fare watch with the verified fares that are over its minimum and clear the usual deal bar."""
    out = []
    for w in plan.fare_watches():
        obs = [r for r in observations if r["id"] == w["id"]]
        ver = [r for r in verified if r["id"] == w["id"] and r["price"] > w["min_price"]]
        out.append({**w, "last_checked": max((r["date"] for r in obs), default=None), "deals": build_deals(obs, ver, today)})
    return out


def write_deals(observations, verified, today, watch_rows=(), fare_obs=(), fare_ver=()):
    DEALS.parent.mkdir(parents=True, exist_ok=True)
    deals = build_deals(observations, verified, today)
    DEALS.write_text(json.dumps({
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "routes_tracked": len({(o["origin"], o["dest"]) for o in observations}),
        "watches": build_watches(list(watch_rows), today),
        "fare_watches": build_fare_watches(fare_obs, fare_ver, today),
        "deals": deals,
        "honorable_mentions": [] if deals else build_mentions(observations, verified, today),
    }, indent=1))
    return deals


def main(argv):
    today = date.today()
    since = today - timedelta(days=HISTORY_DAYS)
    observations, verified, watch_rows = _read(OBS_DIR, since), _read(VER_DIR, since), _read(WATCH_DIR, since)
    fare_obs, fare_ver = _read(FARE_OBS_DIR, since), _read(FARE_VER_DIR, since)

    if "--build" in argv:
        print(f"{len(write_deals(observations, verified, today, watch_rows, fare_obs, fare_ver))} deals written")
        return 0

    watches, queries = plan.due_watches(today), plan.discovery_queries(today)
    fare_watches = plan.due_fare_watches(today)
    if "--only" in argv:  # e.g. --watches-only --only manila-mar, to check a newly added trip right away
        only = argv[argv.index("--only") + 1]
        watches = [w for w in plan.active_watches(today) if w["id"] == only]
        fare_watches = [w for w in plan.fare_watches() if w["id"] == only]
    elif "--watches-only" in argv:
        fare_watches = []   # these cost two searches, so by hand they only run when named
    if "--dry-run" in argv:
        watches, queries, slots = plan.fit_budget(watches, queries, 250)
        for w in watches:
            print("watch  ", w)
        for q in queries:
            print("explore", q)
        fare_watches = fare_watches[:slots // plan.FARE_WATCH_COST]
        for w in fare_watches:
            print("fares  ", w, plan.fare_watch_query(w, today))
        slots -= plan.FARE_WATCH_COST * len(fare_watches)
        print(f"+ up to {slots} verifications = {len(watches) + len(queries) + plan.FARE_WATCH_COST * len(fare_watches) + slots} calls max")
        return 0

    left = serp.searches_left()
    for gone in plan.prune_watchlist(today):
        print(f"watch {gone} has departed; removed from watchlist.json")
    if "--watches-only" in argv:
        queries = []
    watches, queries, slots = plan.fit_budget(watches, queries, left)
    fare_watches = fare_watches[:slots // plan.FARE_WATCH_COST]   # skipped on days without room for both searches
    slots -= plan.FARE_WATCH_COST * len(fare_watches)
    if "--watches-only" in argv:
        slots = 0
    print(f"{left} searches left; running {len(watches)} watches, {len(queries)} discovery, {len(fare_watches)} fare watches, up to {slots} verification")

    checked = []
    for w in watches:
        try:
            row = parse_watch(serp.flights(w.get("departure_id", plan.ALL_NYC), w["arrival_id"], w["start"], w.get("end")), w, today)  # no end: one way
        except serp.SerpError as e:
            print(f"watch failed {w['id']}: {e}", file=sys.stderr)
            continue
        if row:
            split = "" if "departure_id" in w else f" (JFK/LGA ${row['nyc_price']}, EWR ${row['ewr_price']})"
            print(f"watch {w['id']}: {row['airport']}-{row['arrives']} ${row['price']} level={row['insights']['price_level']}{split}")
            checked.append(row)
    _append(WATCH_DIR, checked, today)
    watch_rows += checked

    todays = []
    for q in queries:
        try:
            rows = parse_explore(serp.explore(q["departure_id"], q["travel_duration"], q["month"], q["arrival_area_id"]), q, today)
        except serp.SerpError as e:
            print(f"explore failed {q}: {e}", file=sys.stderr)
            continue
        print(f"explore {q['origin']} -> {q['area'] or 'North America'} dur={q['travel_duration']}: {len(rows)} destinations")
        todays += rows
    _append(OBS_DIR, todays, today)
    observations += todays

    for w in fare_watches:
        try:
            found, confirmed = check_fare_watch(w, fare_obs, fare_ver, today)
        except serp.SerpError as e:
            print(f"fare watch failed {w['id']}: {e}", file=sys.stderr)
            continue
        _append(FARE_OBS_DIR, found, today)
        _append(FARE_VER_DIR, confirmed, today)
        fare_obs += found
        fare_ver += confirmed

    new = []
    for o in pick_candidates(todays, observations, verified, slots, today):
        try:
            v = parse_flights(serp.flights(plan.ORIGINS[o["origin"]], o["dest"], o["start"], o["end"]), o, today)
        except serp.SerpError as e:
            print(f"verify failed {o['origin']}-{o['dest']}: {e}", file=sys.stderr)
            continue
        if v:
            print(f"verified {v['airport']}-{v['dest']} ${v['price']} level={v['insights']['price_level']} "
                  f"typical={v['insights']['typical_price_range']}")
            new.append(v)
    _append(VER_DIR, new, today)
    verified += new

    print(f"{len(write_deals(observations, verified, today, watch_rows, fare_obs, fare_ver))} deals on the site")
    return 0 if todays or checked or not queries else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
