"""Decide which queries to spend today's SerpApi budget on."""

import json
from datetime import date
from pathlib import Path

ORIGINS = {"NYC": "JFK,LGA", "EWR": "EWR"}

# Explore with no area only returns North America, so other regions need their own call.
# Values are Google Knowledge Graph ids.
REGIONS = {"Europe": "/m/02j9z", "Caribbean": "/m/0261m", "South America": "/m/06n3y", "Asia": "/m/0j0k"}

WEEKEND, WEEK = 1, 2
ANY_MONTH = 0             # cheapest dates in the next 6 months

DAILY_BUDGET = 8          # 8 x 31 = 248, just under the free tier's 250 a month
WATCHLIST = Path(__file__).resolve().parent.parent / "watchlist.json"
ALL_NYC = "JFK,LGA,EWR"   # a watch checks all three in one call, unless it sets its own departure_id; EWR still has to clearly win to be shown
VERIFY_EWR_MAX = 1        # EWR never takes more than one verification slot
RESERVE = 2               # never spend the last few searches
FARE_WATCH_COST = 2       # one airline-only explore call plus one verification


def _query(origin, duration, area=None):
    return {"origin": origin, "departure_id": ORIGINS[origin], "travel_duration": duration,
            "month": ANY_MONTH, "area": area, "arrival_area_id": REGIONS.get(area)}


def _wide_cycle():
    """Weekend and week-long North America, then each far region: a full tour, one query at a time."""
    return [(WEEKEND, None), (WEEK, None)] + [(WEEK, r) for r in REGIONS]


def discovery_queries(today=None):
    """Three calls a day: NYC to North America, NYC to one rotating region, and one EWR call.

    North America alternates weekend/week-long daily; far regions are week-long only and come
    round every 4 days. EWR walks through all six of those in turn.
    """
    today = today or date.today()
    day = today.toordinal()
    regions = list(REGIONS)
    ewr_cycle = _wide_cycle()
    return [
        _query("NYC", (WEEKEND, WEEK)[day % 2]),
        _query("NYC", WEEK, regions[day % len(regions)]),
        _query("EWR", *ewr_cycle[day % len(ewr_cycle)]),
    ]


def _departed(watch, today):
    return "start" in watch and watch["start"] <= today.isoformat()   # fare watches have no dates and never depart


def _due(watch, today):
    return (today.toordinal() + watch.get("offset", 0)) % watch.get("every", 1) == 0


def active_watches(today=None):
    """Fixed-date trips from watchlist.json that haven't departed yet, in departure order."""
    today = today or date.today()
    if not WATCHLIST.exists():
        return []
    watches = [w for w in json.loads(WATCHLIST.read_text()) if "start" in w and not _departed(w, today)]
    return sorted(watches, key=lambda w: (w["start"], w.get("end", "")))  # soonest departure first, whatever the file order


def prune_watchlist(today=None):
    """Delete departed trips from watchlist.json. Returns the ids removed; their price history stays in data/watches."""
    today = today or date.today()
    if not WATCHLIST.exists():
        return []
    watches = json.loads(WATCHLIST.read_text())
    gone = [w["id"] for w in watches if _departed(w, today)]
    if gone:
        kept = [w for w in watches if not _departed(w, today)]
        WATCHLIST.write_text("[\n" + ",\n".join("  " + json.dumps(w) for w in kept) + "\n]\n")  # one trip per line
    return gone


def due_watches(today=None):
    """Active watches to check today.

    A watch with "every": N is only checked every Nth day, to save searches. "offset": K shifts which days
    those are, so two every-other-day watches with offsets 0 and 1 take turns instead of landing on the same day.
    """
    today = today or date.today()
    return [w for w in active_watches(today) if _due(w, today)]


def fare_watches():
    """Watchlist entries with no dates: any destination from JFK/LGA on one airline, over a minimum price."""
    if not WATCHLIST.exists():
        return []
    return [w for w in json.loads(WATCHLIST.read_text()) if "start" not in w]


def due_fare_watches(today=None):
    today = today or date.today()
    return [w for w in fare_watches() if _due(w, today)]


def fare_watch_query(watch, today=None):
    """The airline-only explore call for this check. Each check moves on to the next trip length or region."""
    today = today or date.today()
    cycle = _wide_cycle()
    turn = (today.toordinal() + watch.get("offset", 0)) // watch.get("every", 1)
    return _query("NYC", *cycle[turn % len(cycle)])


def fit_budget(watches, queries, searches_left):
    """Split today's searches. Watches come first, then discovery, and verification gets what's left.

    Returns (watches, discovery queries, verification slots).
    """
    spendable = min(max(searches_left - RESERVE, 0), DAILY_BUDGET)
    watches = watches[:spendable]
    queries = queries[:spendable - len(watches)]
    return watches, queries, spendable - len(watches) - len(queries)
