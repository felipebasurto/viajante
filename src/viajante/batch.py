"""Bounded research grids. Only the dimensions, not their product, live in memory."""

from __future__ import annotations

import hashlib
import json
import math
import random
import sqlite3
import threading
import time
from bisect import bisect_right
from contextlib import closing
from datetime import date, datetime, timedelta
from itertools import accumulate, product
from typing import TYPE_CHECKING, Mapping

from viajante.airports import is_known_iata, metro_of
from viajante.control import (
    SearchDeadline,
    check_cancelled,
    checkpoint,
    controlled,
    current_control,
    interruptible_sleep,
)
from viajante.envelope import stamp_local, stamp_search
from viajante.hotels import _distance_km, validate_near
from viajante.mcp_handlers import (
    CACHE_SECONDS,
    _near_point,
    _with_search_lock,
    check_search_params,
    search_flights_tool,
    search_hotels_tool,
)
from viajante.mcp_handlers import execute_batch_cell as _shop
from viajante.models_common import ISO_4217_CODES, SearchError, SearchErrorCode
from viajante.orchestration import inter_query_delay_seconds
from viajante.quote import resolve_quote_currency
from viajante.ratelimit import (
    GOOGLE_RATE_LIMIT_FILE,
    SKIPLAGGED_RATE_LIMIT_FILE,
    rate_limit_advice,
    rate_limit_status,
)
from viajante.runtime import package_version
from viajante.skiplagged import MIN_CALL_INTERVAL_SECONDS
from viajante.storage import default_state_dir, exclusive_lock

if TYPE_CHECKING:
    from viajante.research import _Schedule

SCHEMA = 1
_FLIGHT = {
    "max_stops": int,
    "price_cap": int,
    "carry_on": int,
    "cabin": str,
    "airlines": str,
    "exclude_airlines": str,
    "alliance": str,
    "include_airports": str,
    "exclude_airports": str,
    "less_emissions": bool,
    "hide_separate_tickets": bool,
    "via": str,
    "exclude_via": str,
    "depart_after": str,
    "depart_before": str,
    "arrive_after": str,
    "arrive_before": str,
    "max_duration": (int, float),
    "max_layover": (int, float),
    "min_layover": (int, float),
    "no_overnight": str,
    "require_overnight": str,
}
_HOTEL = {
    "entire_home": bool,
    "free_cancellation": bool,
    "min_rating": (int, float),
    "near": (dict, str),
    "max_distance_km": (int, float),
}


def _values(spec: dict, key: str, default: list | None = None) -> list:
    items = spec.get(key, default)
    if not isinstance(items, list) or not 1 <= len(items) <= 512:
        raise ValueError(f"{key} must be a list of 1–512 entries")
    return items


def _name(value: object, *, airport: bool) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ValueError("Expected an airport code or location")
    if not airport:
        return " ".join(value.split())
    if not is_known_iata(value):
        raise ValueError("Use individual IATA airports in a batch")
    return value.strip().upper()


class _Grid:
    schedule: _Schedule | None = None

    def __init__(self, spec: dict, *, saved: bool = False):
        self.hotel = "locations" in spec
        axes = {"locations", "landmarks"} if self.hotel else {"origins", "destinations"}
        if set(spec) - axes - {"windows", "nights", "parties", "providers", "currency", "filters"}:
            raise ValueError("Unknown batch spec field or mixed flight and stay axes")
        origins = [] if self.hotel else _values(spec, "origins")
        targets = _values(spec, "locations" if self.hotel else "destinations")
        providers = _values(spec, "providers", ["google"])
        parties = _values(
            spec, "parties", [{"adults": 2, "rooms": 1} if self.hotel else {"adults": 1}]
        )
        nights = _values(spec, "nights")
        if any(type(n) is not int or not int(self.hotel) <= n <= 365 for n in nights):
            raise ValueError("nights must be 0–365 (positive for stays)")
        days: list[date] = []
        for pair in _values(spec, "windows"):
            if (
                not isinstance(pair, list)
                or len(pair) != 2
                or not all(isinstance(d, str) for d in pair)
            ):
                raise ValueError("windows must contain [start, end] ISO date pairs")
            start, end = map(date.fromisoformat, pair)
            if (not saved and start < date.today()) or not 0 <= (end - start).days < 366:
                raise ValueError("Use inclusive future windows of 1–366 days")
            days.extend(start + timedelta(i) for i in range((end - start).days + 1))
        if max(days) > date.max - timedelta(max(nights)):
            raise ValueError("Return date out of range")
        self.days = sorted(set(days))
        self.nights = sorted(set(nights))
        self.offsets = {n: timedelta(n) for n in self.nights}
        self.iso = {day: day.isoformat() for day in self.days}
        allowed = ("google", "booking", "skiplagged") if self.hotel else ("google",)
        if any(p not in allowed for p in providers):
            raise ValueError("Unsupported providers for this batch")
        self.providers = list(dict.fromkeys(providers))
        if "skiplagged" in providers and len(self.providers) != 1:
            raise ValueError("Search Skiplagged separately")
        fields = {"adults", "rooms"} if self.hotel else {"adults"}
        if any(
            not isinstance(p, dict)
            or set(p) != fields
            or any(type(n) is not int or n <= 0 for n in p.values())
            for p in parties
        ):
            raise ValueError(f"parties require positive integers for {sorted(fields)}")
        self.parties = [dict(p) for p in dict.fromkeys(tuple(sorted(p.items())) for p in parties)]
        self.filters = spec.get("filters", {})
        types: dict = dict(_HOTEL if self.hotel else _FLIGHT, top=int, sort=str)
        if not isinstance(self.filters, dict) or any(
            k not in types
            or not isinstance(v, types[k])
            or (type(v) is bool and types[k] is not bool)
            for k, v in self.filters.items()
        ):
            raise ValueError("Unknown or mistyped batch filters")
        if not 1 <= self.filters.get("top", 8) <= 100:
            raise ValueError("top must be 1–100")
        if self.filters.get("carry_on", 1) <= 0:
            raise ValueError("Public searches require a positive carry_on count")
        if "skiplagged" in providers and self.filters.get("free_cancellation", True):
            raise ValueError("Skiplagged requires explicit free_cancellation=false")
        self.origins = list(dict.fromkeys(_name(x, airport=True) for x in origins)) or [""]
        self.targets = list(dict.fromkeys(_name(x, airport=not self.hotel) for x in targets))
        self.landmarks = spec.get("landmarks", {})
        near = self.filters.get("near")
        if "landmarks" in spec or isinstance(near, str):
            if not isinstance(self.landmarks, dict) or set(self.landmarks) != set(self.targets):
                raise ValueError("landmarks must cover exactly the named locations")
            for points in self.landmarks.values():
                if not isinstance(points, dict) or not 1 <= len(points) <= 16:
                    raise ValueError("Name 1–16 landmarks per location")
                if isinstance(near, str) and near not in points:
                    raise ValueError("Name the near landmark for every location")
                for label, point in points.items():
                    if not isinstance(label, str) or not label.strip() or len(label) > 80:
                        raise ValueError("Invalid landmark name")
                    if validate_near(_near_point(point)) is None:
                        raise ValueError("Each landmark requires lat and lng")
        currency = spec.get("currency")
        if currency is not None and (
            not isinstance(currency, str) or currency.strip().upper() not in ISO_4217_CODES
        ):
            raise ValueError("currency must be an ISO 4217 code")
        self.currency = {o: resolve_quote_currency(currency, o or None) for o in self.origins}
        if "skiplagged" in providers and self.currency[""] != "USD":
            raise ValueError("Skiplagged quotes USD only")
        self.width = math.prod(map(len, (self.days, self.nights, self.parties, self.providers)))
        # Store only same-metro exclusions; all origins share one destination axis.
        excluded: dict[str, list[int]] = {}
        if not self.hotel:
            for i, dest in enumerate(self.targets):
                excluded.setdefault(metro_of(dest) or dest, []).append(i)
        self.skip = [excluded.get(metro_of(o) or o, []) for o in self.origins]
        self.ends = list(accumulate(len(self.targets) - len(skip) for skip in self.skip))
        self.valid = self.ends[-1] * self.width
        self.raw = math.prod(
            len(a) for a in (origins or [""], targets, days, nights, parties, providers)
        )
        self.distinct = len(self.origins) * len(self.targets) * self.width
        # Provider checks depend on party, source and trip kind, not on each date.
        if self.valid and self.days[-1] >= date.today():
            origin, target = self._route(0)
            for party, source, length in product(
                self.parties, self.providers, {min(nights), max(nights)}
            ):
                params = self._params(origin, target, self.days[-1], length, party, source)
                check_search_params(
                    search_hotels_tool if self.hotel else search_flights_tool, params
                )

    def _route(self, route: int) -> tuple[str, str]:
        i = bisect_right(self.ends, route)
        target = route - (self.ends[i - 1] if i else 0)
        for skipped in self.skip[i]:
            if skipped > target:
                break
            target += 1
        return self.origins[i], self.targets[target]

    def cell(self, index: int) -> dict:
        """Random access to product order, including after a restart."""
        route, rest = divmod(index, self.width)
        origin, target = self._route(route)
        rest, provider = divmod(rest, len(self.providers))
        rest, party = divmod(rest, len(self.parties))
        day, length = divmod(rest, len(self.nights))
        return self._params(
            origin,
            target,
            self.days[day],
            self.nights[length],
            self.parties[party],
            self.providers[provider],
        )

    def _params(
        self, origin: str, dest: str, day: date, nights: int, party: dict, source: str
    ) -> dict:
        common = self.filters | party
        common["currency"] = self.currency[origin]
        start = self.iso[day]
        end = (day + self.offsets[nights]).isoformat()
        if self.hotel:
            if isinstance(common.get("near"), str):
                common["near"] = self.landmarks[dest][common["near"]]
            return dict(common, location=dest, check_in=start, check_out=end, source=source)
        route = f"{origin}-{dest}:{start}" + (f":{end}" if nights else "")
        common.update(routes=[route], trip="rt" if nights else "one-way", fetch="sweep")
        return common

    def plan(self, spec: dict) -> dict:
        version = package_version()
        key = json.dumps([SCHEMA, version, spec, self.currency], sort_keys=True, allow_nan=False)
        # Page attempts only; browser assets, redirects and consent are not predictable.
        maximum = (
            self.valid * 6
            if self.hotel
            else (self.valid // len(self.nights) * sum(18 if n else 2 for n in self.nights))
        )
        return stamp_local(
            dict(
                batch_id=hashlib.sha256(key.encode()).hexdigest(),
                batch_schema=SCHEMA,
                viajante_version=version,
                raw=self.raw,
                duplicates=self.raw - self.distinct,
                discarded=self.distinct - self.valid,
                valid=self.valid,
                requests={"unit": "search_pages", "min": self.valid, "max": maximum},
            )
        )


def _state(result: dict) -> str:
    if result["status"] == "ok":
        return "priced"
    if result["empty_reason"] in ("provider_empty", "filtered_out"):
        return result["empty_reason"]
    return "failed"


def _page(
    db: sqlite3.Connection,
    grid: _Grid,
    plan: dict,
    cursor: int,
    limit: int,
    full: bool,
    used: int,
    stopped: str | None,
) -> dict:
    now = time.time()
    progress = dict.fromkeys(
        ("priced", "failed", "provider_empty", "filtered_out", "expired", "uncertain", "past_date"),
        0,
    )
    partial = False
    for state, incomplete, count, expired_count in db.execute(
        "SELECT state,partial,count(*),count(*) FILTER (WHERE expires <= ?) "
        "FROM cells GROUP BY state,partial",
        (now,),
    ):
        progress[state] += count - expired_count
        progress["expired"] += expired_count
        partial |= bool(incomplete)
    progress["unsearched"] = grid.valid - sum(progress.values())
    end = grid.valid - progress["unsearched"]
    if cursor > end:
        raise ValueError("cursor exceeds allocated cells")
    cells: list[dict] = []
    next_cursor = None
    condition = "AND state='priced' AND expires>:now" if plan["priced_only"] else ""
    for i, state, started, expires, data in db.execute(
        "SELECT id,state,started,expires,data FROM cells WHERE id>=:cursor "
        f"{condition} ORDER BY id LIMIT :size",
        {"cursor": cursor, "now": now, "size": limit + 1},
    ):
        if len(cells) == limit:
            next_cursor = i
            break
        expired = expires is not None and expires <= now
        cell = dict(
            index=i,
            params=grid.schedule.params[i] if grid.schedule else grid.cell(i),
            state="expired" if expired else state,
            age_seconds=max(0, int(now - started)) if started is not None else None,
        )
        if full:
            previous = db.execute("SELECT data FROM historical WHERE id=?", (i,)).fetchone()
            if previous:
                cell["historical_result"] = json.loads(previous[0])
        if not data:
            cell.update(empty_reason="not_loaded", completeness="partial")
        if data:
            result = json.loads(data)
            cell.update(
                {
                    k: result.get(k)
                    for k in (
                        "observed_at",
                        "observed_at_basis",
                        "provider",
                        "currency",
                        "price_basis",
                        "empty_reason",
                        "completeness",
                        "error_code",
                        "retry_after",
                    )
                }
            )
            if "routes" in cell["params"]:
                cell["provider"] = "google_flights"
                cell["requested_cabin"] = next(
                    (q["query"].get("cabin") for q in result["queries"] if q.get("query")), None
                )
                cell["price_scope"] = "package" if cell["params"]["trip"] == "rt" else "one_way"
                cell["timing_scope"] = "outbound"
            else:
                cell["price_scope"] = "stay"
                if grid.landmarks and (full or not expired):
                    points = grid.landmarks[cell["params"]["location"]]
                    cell["landmarks"] = points
                    cell["straight_line_km"] = [
                        {
                            name: _distance_km((p["lat"], p["lng"]), lat, lng)
                            for name, p in points.items()
                        }
                        if (lat := offer.get("latitude")) is not None
                        and (lng := offer.get("longitude")) is not None
                        else None
                        for q in result["queries"]
                        for offer in q.get("offers", [])
                    ]
            if full:
                cell["result"] = result
            elif not expired:
                cell["offers"] = [
                    {
                        k: offer[k]
                        for k in (
                            "price",
                            "total_price",
                            "title",
                            "airline",
                            "departure",
                            "arrival",
                            "duration_hours",
                            "stops_count",
                            "carry_on",
                            "checked_bags",
                            "needs_bag_verify",
                            "priced_adults",
                            "lodging_kind",
                            "beds",
                            "bedrooms",
                            "sleeps",
                            "rating_score",
                            "cancellation_evidence",
                            "card_terms",
                            "distance_km",
                            "provider_id",
                            "link_context",
                        )
                        if k in offer
                    }
                    | {
                        k: v
                        for k, v in (offer.get("evidence") or {}).items()
                        if k in ("evidence_id", "journey_id", "link_precision")
                    }
                    for q in result["queries"]
                    for offer in q.get("offers", [])
                ]
        cells.append(cell)
    plan.update(
        cells=cells,
        next_index=end if end < grid.valid else None,
        next_cursor=next_cursor,
        used=used,
        stopped=stopped,
        progress=progress,
    )
    missing = grid.valid - sum(progress[k] for k in ("priced", "provider_empty", "filtered_out"))
    answered = grid.valid - missing
    status, code, reason = "ok", None, None
    failure = db.execute(
        "SELECT data FROM cells WHERE (state='failed' OR partial=1) "
        "AND (expires IS NULL OR expires>?) "
        "ORDER BY blocked DESC,state='failed' DESC,id DESC LIMIT 1",
        (now,),
    ).fetchone()
    if failure and failure[0]:
        error = json.loads(failure[0])
        code = error["error_code"]
        if until := error["retry_after"]:
            remaining = math.ceil(
                datetime.fromisoformat(until.replace("Z", "+00:00")).timestamp() - now
            )
            if remaining > 0:
                plan.update(retry_after=until, retry_after_seconds=remaining)
        if not progress["priced"] and progress["failed"]:
            status = error["status"]
    if "cooldown" in plan:
        code = "blocked"
        if not progress["priced"]:
            status = "rate_limited"
        for key in ("retry_after", "retry_after_seconds"):
            plan[key] = plan["cooldown"].get(key)
    elif stopped == "deadline" or code == "deadline":
        code = "deadline"
        if not progress["priced"]:
            status = "timeout"
    if not progress["priced"] and grid.valid:
        if missing:
            reason = "not_loaded"
            if status == "ok":
                status = "failed" if progress["failed"] or progress["uncertain"] else "no_results"
        else:
            status = "no_results"
            reason = "filtered_out" if progress["filtered_out"] else "provider_empty"
    incomplete = partial or missing > 0 or stopped == "deadline"
    done = "partial" if incomplete else "complete"
    if not answered and (
        status in ("blocked", "rate_limited") or (status == "failed" and progress["failed"])
    ):
        done = "blocked"
    envelope = stamp_local(
        {}, status=status, completeness=done, error_code=code, empty_reason=reason
    )
    for key in ("retry_after", "retry_after_seconds"):
        envelope[key] = plan[key]
    if incomplete:
        envelope["completeness_note"] = "Check progress and cell errors before comparing prices."
    plan.update(envelope)
    return plan


def _wave(
    grid: _Grid,
    plan: dict,
    budget: int,
    cursor: int,
    limit: int,
    full: bool,
    retry_cell: int | None,
) -> dict:
    path = default_state_dir() / "batches" / (plan["batch_id"] + ".sqlite")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with exclusive_lock(path):
        new = not path.exists()
        if new:
            if grid.days[0] < date.today():
                raise ValueError("Cannot start a batch in the past")
            if not budget or cursor or retry_cell is not None:
                raise ValueError("No saved wave for batch_id or cursor")
            path.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(path)) as db:
            return _run(db, new, grid, plan, budget, cursor, limit, full, retry_cell)


def _run(
    db: sqlite3.Connection,
    new: bool,
    grid: _Grid,
    plan: dict,
    budget: int,
    cursor: int,
    limit: int,
    full: bool,
    retry_cell: int | None,
) -> dict:
    if new:
        with db:
            db.execute("BEGIN")
            db.execute("CREATE TABLE identity(batch_id TEXT)")
            db.execute("INSERT INTO identity VALUES (?)", (plan["batch_id"],))
            db.execute(
                "CREATE TABLE cells(id INTEGER PRIMARY KEY, state TEXT, started REAL, "
                "expires REAL, partial INTEGER, blocked INTEGER, data TEXT)"
            )
            db.execute(f"PRAGMA user_version={SCHEMA}")
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA:
        raise RuntimeError("Incompatible batch schema")
    if db.execute("SELECT batch_id FROM identity").fetchone() != (plan["batch_id"],):
        raise RuntimeError("Incompatible batch identity")
    db.execute("CREATE TABLE IF NOT EXISTS pace(source TEXT PRIMARY KEY, resume REAL)")
    db.execute("CREATE TABLE IF NOT EXISTS historical(id INTEGER PRIMARY KEY, data TEXT)")
    # Count and locate failures without scanning every saved report on each page.
    db.execute("CREATE INDEX IF NOT EXISTS progress ON cells(state,partial,expires)")
    db.execute("CREATE INDEX IF NOT EXISTS priced ON cells(id,expires) WHERE state='priced'")
    db.execute(
        "CREATE INDEX IF NOT EXISTS failures ON cells(blocked DESC,state='failed' DESC,id DESC) "
        "WHERE state='failed' OR partial=1"
    )
    start = db.execute("SELECT coalesce(max(id)+1,0) FROM cells").fetchone()[0]
    schedule = grid.schedule
    if schedule:
        schedule.restore(db, start)
        budget = min(budget, schedule.remaining)
    if (
        start > grid.valid
        or db.execute("SELECT count(*) FROM cells").fetchone()[0] != start
        or db.execute("SELECT 1 FROM cells WHERE id<0 LIMIT 1").fetchone()
    ):
        raise RuntimeError("Invalid batch checkpoint sequence")
    if cursor > start:
        raise ValueError("cursor exceeds allocated cells")
    if retry_cell is not None:
        row = db.execute("SELECT state,expires FROM cells WHERE id=?", (retry_cell,)).fetchone()
        if schedule:
            if not row or row[0] != "priced" or not budget:
                raise ValueError("Recheck needs a priced cell and remaining budget")
        elif not row or (
            row[0] not in ("uncertain", "failed") and (row[1] is None or row[1] > time.time())
        ):
            raise ValueError("retry_cell must be uncertain, failed or expired")
        start = retry_cell
    used = 0
    stopped = None
    for i in range(start, start + budget + 31):
        if used == budget or (i >= grid.valid and not (schedule and schedule.pending())):
            break
        params = schedule.pick(i) if schedule else grid.cell(i)
        day = params["check_in"] if "location" in params else params["routes"][0].split(":")[1]
        source = params.get("source", "google")
        try:
            checkpoint()
            if day < date.today().isoformat():
                if retry_cell is not None:
                    raise ValueError("Cannot shop a past date; read with budget=0")
                # Bound local work even when a large window elapsed between waves.
                if i - start - used >= 31:
                    stopped = "past_date"
                    break
                with db:
                    if schedule:
                        schedule.reserve(db, i, params, sent=False)
                    db.execute("INSERT INTO cells(id,state) VALUES(?, 'past_date')", (i,))
                continue
            if source != "google":
                prior = db.execute("SELECT resume FROM pace WHERE source=?", (source,)).fetchone()
                if prior and (wait := prior[0] - time.time()) > 0:
                    interruptible_sleep(wait)
                    checkpoint()
        except SearchDeadline:
            stopped = "deadline"
            break
        if source != "booking":
            file = GOOGLE_RATE_LIMIT_FILE if source == "google" else SKIPLAGGED_RATE_LIMIT_FILE
            if pause := rate_limit_status(file=file):
                stopped = "blocked"
                plan["cooldown"] = SearchError(
                    SearchErrorCode.BLOCKED,
                    rate_limit_advice(pause, sent=False, provider=source.capitalize()),
                    rate_limited=True,
                    retry_until=pause["until"],
                    diagnostics={"request_sent": False, "attempts": 0},
                ).to_dict()
                break
        started = time.time()
        # Commit before crossing the network boundary. No automatic replay on lost ACK.
        with db:
            if schedule:
                schedule.reserve(db, i, params, sent=True)
            if retry_cell is not None:
                # Preserve the last priced report even across several failed refreshes.
                db.execute(
                    "INSERT OR REPLACE INTO historical SELECT id,data FROM cells "
                    "WHERE id=? AND state='priced'",
                    (i,),
                )
            if source != "google":
                delay = (
                    inter_query_delay_seconds(random)
                    if source == "booking"
                    else MIN_CALL_INTERVAL_SECONDS
                )
                db.execute("INSERT OR REPLACE INTO pace VALUES(?,?)", (source, started + delay))
            db.execute(
                "INSERT OR REPLACE INTO cells(id,state,started) VALUES(?, 'uncertain',?)",
                (i, started),
            )
        used += 1
        try:
            result = _shop(params)
            check_cancelled()
        except SearchDeadline:
            result = stamp_search(
                {
                    "queries": [
                        {
                            "status": "error",
                            "query": params,
                            "error": {"code": "deadline", "message": "Search deadline elapsed"},
                        }
                    ]
                }
            )
        state = _state(result)
        expires = None if state == "failed" else started + CACHE_SECONDS
        blocked = result["status"] in ("blocked", "rate_limited") or (
            result["error_code"] == "blocked" or result["retry_after"] is not None
        )
        with db:
            if source != "google":
                db.execute("UPDATE pace SET resume=? WHERE source=?", (time.time() + delay, source))
            db.execute(
                "UPDATE cells SET state=?,expires=?,partial=?,blocked=?,data=? WHERE id=?",
                (
                    state,
                    expires,
                    result["completeness"] != "complete",
                    blocked,
                    json.dumps(result, allow_nan=False),
                    i,
                ),
            )
        if schedule:
            schedule.observe(i, result, expires)
        control = current_control()
        if control and control.progress:
            control.progress(f"[{used}/{budget}] batch")
        if blocked or result["error_code"] == "deadline" or (control and control.cut):
            stopped = "blocked" if blocked else "deadline"
            break
    page = _page(db, grid, plan, cursor, limit, full, used, stopped)
    if schedule:
        schedule.finish(page, limit)
    return page


@controlled
def search_batch(
    spec: Mapping[str, object],
    *,
    batch_id: str | None = None,
    budget: int = 0,
    cursor: int = 0,
    limit: int = 5,
    full: bool = False,
    priced_only: bool = False,
    retry_cell: int | None = None,
    cancel: threading.Event | None = None,
    deadline_seconds: float | None = None,
) -> dict:
    """Plan locally. With the plan ID, read a page or shop one explicit budget."""
    if not isinstance(spec, dict):
        raise ValueError("spec must be an object")
    if type(budget) is not int or not 0 <= budget <= 31:
        raise ValueError("budget must be 0–31")
    if type(cursor) is not int or cursor < 0 or type(limit) is not int or not 1 <= limit <= 31:
        raise ValueError("cursor must be nonnegative and limit must be 1–31")
    if type(full) is not bool or type(priced_only) is not bool:
        raise ValueError("full and priced_only must be booleans")
    if retry_cell is not None and (type(retry_cell) is not int or retry_cell < 0 or budget != 1):
        raise ValueError("retry_cell requires a nonnegative index and budget=1")
    grid = _Grid(spec, saved=batch_id is not None)
    plan = grid.plan(spec)
    if batch_id is None and not (budget or cursor or full or priced_only):
        return plan
    if batch_id != plan["batch_id"]:
        raise ValueError("Pass the batch_id for this exact spec and version")
    plan["priced_only"] = priced_only
    return _with_search_lock(lambda: _wave(grid, plan, budget, cursor, limit, full, retry_cell))


def search_batch_tool(
    spec: Mapping[str, object],
    *,
    batch_id: str | None = None,
    budget: int = 0,
    cursor: int = 0,
    limit: int = 5,
    full: bool = False,
    priced_only: bool = False,
    retry_cell: int | None = None,
    deadline_seconds: float | None = None,
) -> Mapping[str, object]:
    return search_batch(
        spec,
        batch_id=batch_id,
        budget=budget,
        cursor=cursor,
        limit=limit,
        full=full,
        priced_only=priced_only,
        retry_cell=retry_cell,
        deadline_seconds=deadline_seconds,
    )
