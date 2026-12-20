"""Budgeted research over the same durable, paced cells as search_batch."""

from __future__ import annotations

import json
import sqlite3
import time
from bisect import insort
from collections import deque
from datetime import date
from decimal import Decimal
from operator import itemgetter
from typing import Mapping

from viajante.airports import Airport, _by_code, _lookup_rank
from viajante.batch import _Grid, _wave
from viajante.control import controlled
from viajante.mcp_handlers import _with_search_lock


def research_optimizer_tool(
    research: Mapping[str, object],
    *,
    batch_id: str | None = None,
    budget: int = 0,
    cursor: int = 0,
    limit: int = 5,
    full: bool = False,
    recheck: int | None = None,
    deadline_seconds: float | None = None,
) -> Mapping[str, object]:
    return research_optimizer(
        research,
        batch_id=batch_id,
        budget=budget,
        cursor=cursor,
        limit=limit,
        full=full,
        recheck=recheck,
        deadline_seconds=deadline_seconds,
    )


def search_anywhere_tool(
    anywhere: Mapping[str, object],
    *,
    batch_id: str | None = None,
    budget: int = 0,
    cursor: int = 0,
    limit: int = 5,
    full: bool = False,
    deadline_seconds: float | None = None,
) -> Mapping[str, object]:
    return search_anywhere(
        anywhere,
        batch_id=batch_id,
        budget=budget,
        cursor=cursor,
        limit=limit,
        full=full,
        deadline_seconds=deadline_seconds,
    )


class _Schedule:
    def __init__(self, grid: _Grid, cap: int):
        self.grid = grid
        self.flights = grid.valid
        self.remaining = cap
        self.params: list[dict] = []
        self.indices: list[int] = []
        self.prices: dict[int, list[dict]] = {}
        self.revalidation: dict | None = None

    def restore(self, db: sqlite3.Connection, start: int) -> None:
        db.execute(
            "CREATE TABLE IF NOT EXISTS agenda(id INTEGER PRIMARY KEY, "
            "idx INTEGER UNIQUE, attempts INTEGER, stay TEXT)"
        )
        for i, idx, attempts, stay, expires, data in db.execute(
            "SELECT id,idx,attempts,stay,expires,data FROM agenda JOIN cells USING(id) ORDER BY id"
        ):
            if i != len(self.params) or not (-i - 1 == idx if stay else 0 <= idx < self.flights):
                raise RuntimeError("Invalid research checkpoint")
            self.remaining -= attempts
            self.indices.append(idx)
            self.params.append(json.loads(stay) if stay else self.grid.cell(idx))
            if expires and data:
                self.observe(i, json.loads(data), expires)
        if start != len(self.params) or self.remaining < 0:
            raise RuntimeError("Incomplete research checkpoint")
        self.grid.valid = self.flights + sum(idx < 0 for idx in self.indices)

    def fresh(self) -> list[dict]:
        now = time.time()
        return sorted(
            (p for offers in self.prices.values() for p in offers if p["expires"] > now),
            key=lambda p: p["price"],
        )

    def pending(self) -> dict:
        return {}

    def pick(self, i: int) -> dict:
        if i < len(self.params):
            return self.params[i]
        width = self.grid.width
        routes = self.grid.ends[-1]
        seen = set(self.indices)
        # Seed every route, then interleave breadth with price-led adjacent dates.
        n_flights = sum(idx >= 0 for idx in seen)
        if n_flights >= routes and (n_flights - routes) % 3 != 2:
            ranked = dict.fromkeys(self.indices[p["cell"]] for p in self.fresh())
            for idx in ranked:
                for neighbor in (idx + 1, idx - 1):
                    if neighbor // width == idx // width and neighbor not in seen:
                        self.next_index = neighbor
                        return self.grid.cell(neighbor)
        for n in range(self.flights):
            idx = (n % routes) * width + n // routes
            if idx not in seen:
                self.next_index = idx
                return self.grid.cell(idx)
        raise RuntimeError("Research grid exhausted")

    def reserve(self, db: sqlite3.Connection, i: int, params: dict, *, sent: bool) -> None:
        if i == len(self.params):
            stay = json.dumps(params) if self.next_index < 0 else None
            db.execute("INSERT INTO agenda VALUES(?,?,?,?)", (i, self.next_index, int(sent), stay))
            if stay:
                self.grid.valid += 1
            self.indices.append(self.next_index)
            self.params.append(params)
        else:
            db.execute("UPDATE agenda SET attempts=attempts+1 WHERE id=?", (i,))
            self.revalidation = dict(cell=i, matched=[])
        self.remaining -= int(sent)

    def observe(self, i: int, result: dict, expires: float | None) -> None:
        previous = self.prices.pop(i, [])
        currency = self.params[i]["currency"]
        if not expires or result.get("currency") != currency or result["status"] != "ok":
            return
        query = result["queries"][0]
        # A return is always scope-bound. Keep its owned package, not failed pages.
        if result["completeness"] != "complete" and not (
            self.params[i]["trip"] == "rt"
            and query.get("scope_bound")
            and not query.get("page_errors")
            and not result.get("error_code")
        ):
            return
        current = []
        for j, offer in enumerate(query["offers"]):
            price = offer.get("price")
            if type(price) not in (int, float) or not 0 < price < float("inf"):
                continue
            identity = (offer.get("evidence") or {}).get("journey_id")
            current.append(
                dict(
                    cell=i,
                    offer=j,
                    price=price,
                    currency=currency,
                    journey_id=identity,
                    expires=expires,
                    route=self.params[i]["routes"][0],
                )
            )
            if identity and self.revalidation is not None:
                for p in previous:
                    if p["journey_id"] == identity:
                        self.revalidation["matched"].append(
                            dict(
                                journey_id=identity,
                                previous=p["price"],
                                price=price,
                                currency=currency,
                                delta=float(Decimal(str(price)) - Decimal(str(p["price"]))),
                            )
                        )
        self.prices[i] = current

    def finish(self, page: dict, limit: int) -> None:
        page.update(
            remaining_budget=self.remaining,
            finalists=self.fresh()[:limit],
            revalidation=self.revalidation,
        )
        for cell in page["cells"]:
            cell["grid_index"] = self.indices[cell["index"]]


class _Anywhere(_Schedule):
    def __init__(self, grid: _Grid, cap: int, total: float, hotels: dict):
        super().__init__(grid, cap)
        self.total = Decimal(str(total))
        self.hotels = hotels
        self.stays: dict[tuple, tuple[int, float, list]] = {}
        self.missing_dates = 0

    def observe(self, i: int, result: dict, expires: float | None) -> None:
        params = self.params[i]
        if "location" in params:
            if (
                expires
                and result["status"] == "ok"
                and result.get("price_basis") == "total_stay"
                and result.get("currency") == params["currency"]
            ):
                key = params["location"], params["check_in"], params["check_out"]
                self.stays[key] = (i, expires, result["queries"][0]["offers"])
            return
        super().observe(i, result, expires)
        for p in self.prices.get(i, []):
            if Decimal(str(p["price"])) >= self.total:
                continue
            route, departure, back = p["route"].split(":")
            origin, target = route.split("-")
            legs = result["queries"][0]["offers"][p["offer"]].get("legs", [])
            if len(legs) == 2 and all(leg.get("segments") for leg in legs):
                out, ret = (leg["segments"] for leg in legs)
                arrival = out[-1].get("arrival_date")
                if (
                    out[0].get("origin") == origin
                    and out[-1].get("destination") == target
                    and ret[0].get("origin") == target
                    and ret[-1].get("destination") == origin
                    and out[0].get("departure_date") == departure
                    and ret[0].get("departure_date") == back
                    and arrival
                    and date.today().isoformat() <= arrival < back
                ):
                    a = _by_code()[target]
                    p["stay"] = (f"{a.city}, {a.country}", arrival, back)
                    continue
            self.missing_dates += 1

    def pending(self) -> dict:
        attempted = {
            (p["location"], p["check_in"], p["check_out"]) for p in self.params if "location" in p
        }
        return dict.fromkeys(
            p["stay"] for p in self.fresh() if "stay" in p and p["stay"] not in attempted
        )

    def pick(self, i: int) -> dict:
        if pending := self.pending():
            location, start, end = next(iter(pending))
            self.next_index = -i - 1
            return dict(self.hotels, location=location, check_in=start, check_out=end)
        return super().pick(i)

    def finish(self, page: dict, limit: int) -> None:
        super().finish(page, limit)
        trips: list[dict] = []
        count = 0
        now = time.time()
        for flight in self.fresh():
            stay = self.stays.get(flight.get("stay", ()))
            if not stay or stay[1] <= now:
                continue
            for j, hotel in enumerate(stay[2]):
                adults = hotel.get("priced_adults")
                if adults not in (None, self.hotels["adults"]):
                    continue
                subtotal = Decimal(str(flight["price"])) + Decimal(str(hotel["total_price"]))
                if subtotal <= self.total:
                    count += 1
                    insort(
                        trips,
                        dict(
                            flight=flight,
                            stay_cell=stay[0],
                            stay_offer=j,
                            title=hotel["title"],
                            stay_price=hotel["total_price"],
                            quoted_total=float(subtotal),
                            currency=flight["currency"],
                            final_total=None,
                            priced_adults=adults,
                            priced_rooms=None,
                            taxes_included=None,
                            evidence="derived",
                            expires=min(stay[1], flight["expires"]),
                        ),
                        key=itemgetter("quoted_total"),
                    )
                    if len(trips) > limit:
                        trips.pop()
        page.update(
            trips=trips,
            trip_count=count,
            pending_stays=len(self.pending()),
            missing_stay_dates=self.missing_dates,
            stay_queries=self.grid.valid - self.flights,
        )
        if (self.missing_dates or page["pending_stays"]) and page["completeness"] == "complete":
            page.update(
                completeness="partial", completeness_note="Some stay dates or quotes are unknown."
            )
        for cell in page["cells"]:
            if cell["grid_index"] < 0:
                cell["grid_index"] = None


@controlled
def search_anywhere(
    anywhere: Mapping[str, object],
    *,
    batch_id: str | None = None,
    budget: int = 0,
    cursor: int = 0,
    limit: int = 5,
    full: bool = False,
    deadline_seconds: float | None = None,
) -> dict:
    """Research round trips and matching local nights under one quoted group cap."""
    if not isinstance(anywhere, dict):
        raise ValueError("anywhere must be an object")
    spec = dict(anywhere)
    total = spec.pop("total_cap", None)
    rooms = spec.pop("rooms", 1)
    filters = spec.pop("hotel_filters", {})
    if type(total) not in (float, int) or not 0 < total <= 10**12 or not spec.get("currency"):
        raise ValueError("Name total_cap and currency")
    catalog: dict = {}
    if "countries" in spec:
        countries = spec.pop("countries")
        offset = spec.pop("airport_cursor", 0)
        groups: dict[str, list[Airport]] = {}
        for airport in _by_code().values():
            if airport.city and airport.country:
                groups.setdefault(airport.country, []).append(airport)
        worldwide = countries == ["*"]
        if (
            "destinations" in spec
            or not isinstance(countries, list)
            or not 1 <= len(countries) <= 32
            or (not worldwide and any(not isinstance(c, str) or c not in groups for c in countries))
        ):
            raise ValueError("Use destinations, 1–32 country codes or countries=['*']")
        keys = sorted(groups) if worldwide else list(dict.fromkeys(countries))
        size = sum(len(groups[c]) for c in keys)
        if type(offset) is not int or not 0 <= offset < size:
            raise ValueError("airport_cursor outside catalogue")
        # One airport per country per pass, without padding smaller countries.
        pools = deque(sorted(groups[c], key=_lookup_rank, reverse=True) for c in keys)
        targets = []
        for n in range(min(offset + 512, size)):
            pool = pools.popleft()
            airport = pool.pop()
            if n >= offset:
                targets.append(airport.iata)
            if pool:
                pools.append(pool)
        spec["destinations"] = targets
        catalog = dict(
            catalog_size=size,
            airport_cursor=offset,
            next_airport_cursor=offset + 512 if offset + 512 < size else None,
        )
    cap = spec.pop("max_queries", 100)
    grid = _Grid(spec, saved=batch_id is not None)
    if grid.hotel or not min(grid.nights) or any(not _by_code()[d].city for d in grid.targets):
        raise ValueError("Use return flights to airports with known cities")
    party = dict(grid.parties[0], rooms=rooms)
    hotel_grid = _Grid(
        dict(
            locations=[_by_code()[d].city for d in grid.targets],
            parties=[party],
            currency=spec["currency"],
            windows=spec["windows"],
            nights=spec["nights"],
            filters=filters,
        ),
        saved=batch_id is not None,
    )
    hotels = dict(hotel_grid.filters, **party, currency=hotel_grid.currency[""], source="google")
    result = _run(
        grid,
        {"anywhere_v1": anywhere, "targets": grid.targets},
        cap,
        batch_id,
        budget,
        cursor,
        limit,
        full,
        None,
        total,
        hotels,
    )
    return result | catalog


@controlled
def research_optimizer(
    research: Mapping[str, object],
    *,
    batch_id: str | None = None,
    budget: int = 0,
    cursor: int = 0,
    limit: int = 5,
    full: bool = False,
    recheck: int | None = None,
    deadline_seconds: float | None = None,
) -> dict:
    """Plan, read or advance a flight grid. Rechecking a cell also spends one query."""
    if not isinstance(research, dict):
        raise ValueError("research must be an object")
    spec = dict(research)
    cap = spec.pop("max_queries", 100)
    grid = _Grid(spec, saved=batch_id is not None)
    return _run(
        grid, {"optimizer_v2": research}, cap, batch_id, budget, cursor, limit, full, recheck
    )


def _run(
    grid: _Grid,
    identity: dict,
    cap: int,
    batch_id: str | None,
    budget: int,
    cursor: int,
    limit: int,
    full: bool,
    recheck: int | None,
    total: float = 0,
    hotels: dict | None = None,
) -> dict:
    if (
        type(cap) is not int
        or not 1 <= cap <= 100
        or type(budget) is not int
        or not 0 <= budget <= 100
    ):
        raise ValueError("Use max_queries 1–100 and budget 0–100")
    if (
        type(cursor) is not int
        or cursor < 0
        or type(limit) is not int
        or not 1 <= limit <= 31
        or type(full) is not bool
    ):
        raise ValueError("Use a nonnegative cursor, limit 1–31 and boolean full")
    if recheck is not None and (type(recheck) is not int or recheck < 0 or budget != 1):
        raise ValueError("Recheck a single cell with budget=1")
    if grid.hotel or len(grid.origins) != 1 or len(grid.parties) != 1 or len(grid.nights) != 1:
        raise ValueError("Use one flight origin, party and trip length")
    grid.schedule = _Anywhere(grid, cap, total, hotels) if hotels else _Schedule(grid, cap)
    plan = grid.plan(identity)
    if hotels:
        plan.update(destinations=grid.targets, total_cap=total, currency=hotels["currency"])
    plan.update(max_queries=cap, remaining_budget=cap, priced_only=False)
    plan["requests"] = dict(unit="search_pages", min=0, max=cap * (18 if grid.nights[0] else 2))
    if batch_id is None and not (budget or cursor or full):
        return plan
    if batch_id != plan["batch_id"]:
        raise ValueError("Pass the batch_id for this exact plan")
    return _with_search_lock(lambda: _wave(grid, plan, budget, cursor, limit, full, recheck))
