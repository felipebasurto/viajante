"""A reproducible flight matrix. Materialize the axes and just one requested page."""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_right
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, Optional, Sequence, TypedDict

from viajante.airports import metro_members, metro_of
from viajante.control import check_cancelled, validate_deadline_seconds
from viajante.defaults import MAX_NIGHTS, MAX_OFFERS, MAX_PAGE, MAX_STAYS
from viajante.envelope import stamp_local, stamp_search
from viajante.models_common import (
    FlightCabin,
    _normalize_iata,
    _require_cabin,
    normalize_country,
    validate_date_window,
)
from viajante.quote import resolve_quote_currency

MAX_AIRPORTS = 256
_VERSION = 1


class _TripFilters(TypedDict):
    adults: int
    cabin: FlightCabin
    max_stops: int
    price_cap: Optional[int]


def _codes(values: Sequence[str], field: str) -> tuple[str, ...]:
    if (
        not isinstance(values, Sequence)
        or isinstance(values, str)
        or not 1 <= len(values) <= MAX_AIRPORTS
    ):
        raise ValueError(f"{field} needs 1 to {MAX_AIRPORTS} airport codes")
    codes = []
    for value in values:
        if not isinstance(value, str) or metro_members(value.strip().upper()):
            raise ValueError(f"{field} requires individual IATA airports")
        codes.append(_normalize_iata(value, role=field))
    return tuple(dict.fromkeys(codes))


def _numbers(values: Sequence[int], field: str, high: int, count: int) -> tuple[int, ...]:
    if (
        not isinstance(values, Sequence)
        or isinstance(values, str)
        or not 1 <= len(values) <= count
        or any(type(v) is not int or not 1 <= v <= high for v in values)
    ):
        raise ValueError(f"{field} needs 1 to {count} integers between 1 and {high}")
    return tuple(dict.fromkeys(values))


def _day(value: str | date, field: str) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    try:
        if not isinstance(value, str) or len(value) != 10:
            raise ValueError
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError
        return parsed
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an ISO date") from exc


def _fingerprint(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:20]


def _cursor(plan: str, offset: int, pending: Sequence[int]) -> str:
    position = ".".join(str(i) for i in (offset, *pending))
    return position + "-" + _fingerprint((plan, position))


def _position(cursor: Optional[str], plan: str, size: int) -> tuple[int, list[int]]:
    if cursor is None:
        return 0, []
    if isinstance(cursor, str) and len(cursor) <= 512:
        parts = cursor.partition("-")[0].split(".")
        if all(v.isascii() and v.isdigit() for v in parts) and len(parts) <= MAX_PAGE + 1:
            offset, *pending = map(int, parts)
            if (
                cursor == _cursor(plan, offset, pending)
                and offset <= size
                and (pending or offset < size)
                and all(i < offset for i in pending)
                and pending == sorted(set(pending))
            ):
                return offset, pending
    raise ValueError("cursor must come from the same matrix, filters and offer limit")


def _price_cells(cells: list[dict[str, Any]], rows: list[dict], currency: str) -> list[int]:
    """The page reference can only be an actual offer. Failed slots retain their index."""
    pending = []
    priced = []
    if len(cells) != len(rows):
        raise RuntimeError("matrix response does not cover the submitted cells")
    for cell, row in zip(cells, rows, strict=True):
        query = row["query"]
        if any(
            query.get(key) != cell[key]
            for key in ("origin", "destination", "departure_date", "return_date")
        ):
            raise RuntimeError("matrix response does not match the submitted cell")
        error = row.get("error")
        offer = row["offers"][0] if row.get("offers") else None
        cell.update(price=None, evidence_id=None, empty_reason=row.get("empty_reason"))
        if error:
            cell["error_code"] = error["code"]
            if error["code"] in ("blocked", "deadline"):
                pending.append(cell["index"])
        if offer is not None:
            evidence = offer["evidence"]
            if evidence["currency"] != currency:
                raise RuntimeError("matrix offer does not match the requested currency")
            cell.update(price=offer["price"], evidence_id=evidence["evidence_id"])
            priced.append(cell)
    if priced:
        ref = min(priced, key=lambda cell: cell["price"])
        base = Decimal(str(ref["price"]))
        for cell in priced:
            delta = Decimal(str(cell["price"])) - base
            cell.update(
                reference_index=ref["index"],
                price_delta=float(delta),
                price_delta_pct=round(float(100 * delta / base), 2),
            )
    return pending


def search_matrix(
    origins: Sequence[str],
    destinations: Sequence[str],
    start: str | date,
    end: str | date,
    *,
    nights: Optional[Sequence[int]] = None,
    depart_weekdays: Optional[Sequence[int]] = None,
    return_weekdays: Optional[Sequence[int]] = None,
    currency: Optional[str] = None,
    country: Optional[str] = None,
    max_stops: int = 1,
    adults: int = 1,
    cabin: FlightCabin = "economy",
    price_cap: Optional[int] = None,
    top: int = 1,
    query_budget: int = 0,
    cursor: Optional[str] = None,
    deadline_seconds: Optional[float] = None,
    proxy: Optional[str] = None,
    progress: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Plan locally by default. A positive budget shops at most one page of logical trips."""
    check_cancelled()
    validate_deadline_seconds(deadline_seconds)
    first, last = _day(start, "start"), _day(end, "end")
    validate_date_window(first, last)
    _require_cabin(cabin)
    starts = _codes(origins, "origins")
    ends = _codes(destinations, "destinations")
    if type(query_budget) is not int or not 0 <= query_budget <= MAX_PAGE:
        raise ValueError(f"query_budget must be an integer from 0 to {MAX_PAGE}")
    if type(top) is not int or not 1 <= top <= MAX_OFFERS:
        raise ValueError(f"top must be an integer from 1 to {MAX_OFFERS}")
    if type(max_stops) is not int or max_stops not in (0, 1, 2):
        raise ValueError("max_stops must be 0, 1, or 2")
    if type(adults) is not int or adults < 1:
        raise ValueError("adults must be a positive integer")
    if price_cap is not None and (type(price_cap) is not int or price_cap <= 0):
        raise ValueError("price_cap must be a positive integer")
    if nights is None and return_weekdays is not None:
        raise ValueError("return_weekdays requires nights")
    stays = (0,) if nights is None else _numbers(nights, "nights", MAX_NIGHTS, MAX_STAYS)
    departures = (
        None if depart_weekdays is None else _numbers(depart_weekdays, "depart_weekdays", 7, 7)
    )
    returns = (
        None if return_weekdays is None else _numbers(return_weekdays, "return_weekdays", 7, 7)
    )
    currencies = {resolve_quote_currency(currency, origin) for origin in starts}
    if len(currencies) != 1:
        raise ValueError("origins have different currencies, name one currency for the matrix")
    quote = currencies.pop()
    country = normalize_country(country)
    # Destination-major order. Index only the origins excluded at each destination
    # so a cursor can seek directly without building every origin/destination pair.
    excluded: dict[str, list[int]] = {}
    for index, code in enumerate(starts):
        excluded.setdefault(metro_of(code) or code, []).append(index)
    offsets = [0]
    for code in ends:
        count = len(starts) - len(excluded.get(metro_of(code) or code, ()))
        offsets.append(offsets[-1] + count)
    route_count = offsets[-1]
    day_count = (last - first).days + 1
    dates: list[tuple[date, Optional[date]]] = []
    for n in range(day_count):
        day = first + timedelta(days=n)
        if departures is not None and day.isoweekday() not in departures:
            continue
        for stay in stays:
            try:
                back = day + timedelta(days=stay) if stay else None
            except OverflowError as exc:
                raise ValueError(
                    "nights would put return dates outside the supported range"
                ) from exc
            if returns is None or (back is not None and back.isoweekday() in returns):
                dates.append((day, back))
    requested = len(origins) * len(destinations) * day_count * (len(nights) if nights else 1)
    distinct = len(starts) * len(ends) * day_count * len(stays)
    size = route_count * len(dates)
    filters = _TripFilters(adults=adults, cabin=cabin, max_stops=max_stops, price_cap=price_cap)
    axes = dict(
        origins=starts,
        destinations=ends,
        start=first.isoformat(),
        end=last.isoformat(),
        nights=stays if nights is not None else None,
        depart_weekdays=departures,
        return_weekdays=returns,
        currency=quote,
        country=country,
        **filters,
        top=top,
    )
    plan_id = _fingerprint((_VERSION, axes))
    offset, pending = _position(cursor, plan_id, size)

    width = query_budget or 5
    new_count = min(size - offset, max(0, width - len(pending)))
    indices = pending[:width] + list(range(offset, offset + new_count))
    cells: list[dict[str, Any]] = []
    page = []
    for i in indices:
        calendar, pair = divmod(i, route_count)
        column = bisect_right(offsets, pair) - 1
        dest = ends[column]
        row = pair - offsets[column]
        for skip in excluded.get(metro_of(dest) or dest, ()):
            if skip > row:
                break
            row += 1
        origin = starts[row]
        day, back = dates[calendar]
        cells.append(
            dict(
                index=i,
                origin=origin,
                destination=dest,
                departure_date=day.isoformat(),
                return_date=back.isoformat() if back else None,
                nights=(back - day).days if back else None,
            )
        )
        if query_budget:
            page.append((origin, dest, day, back))
    plan = dict(
        plan_id=plan_id,
        version=_VERSION,
        axes=axes,
        requested=requested,
        duplicates=requested - distinct,
        excluded_routes=(len(starts) * len(ends) - route_count) * day_count * len(stays),
        excluded_weekdays=route_count * (day_count * len(stays) - len(dates)),
        valid=size,
        query_budget=query_budget,
        allocated=len(indices) if query_budget else 0,
    )
    check_cancelled()
    if not page:
        return stamp_local(
            dict(
                mode="plan",
                matrix=plan,
                preview=cells,
                remaining=size - offset + len(pending),
                next_cursor=_cursor(plan_id, offset, pending) if size else None,
            )
        )

    from viajante.flights import search_flights
    from viajante.models_flights import FlightQuery, RoundTrip

    trips = [
        FlightQuery(origin, dest, day, **filters)
        if back is None
        else RoundTrip(origin, dest, day, back, **filters)
        for origin, dest, day, back in page
    ]
    report = search_flights(
        trips,
        currency=quote,
        country=country,
        top=top,
        sort="fare",
        fetch="sweep",
        proxy=proxy,
        deadline_seconds=deadline_seconds,
        progress=progress,
    )
    check_cancelled()
    if report.currency != quote:
        raise RuntimeError("matrix response does not match the requested currency")
    body = dict(report.to_dict())
    coverage = dict(report.coverage.to_dict()) if report.coverage else {}
    outside = size - len(indices)
    if outside:
        coverage.update(complete=False, unsearched=f"{outside} matrix cells outside this page")
        if coverage.get("stopping_reason") == "completed_scope":
            coverage["stopping_reason"] = "query_budget"
    coverage["scope"] = {
        **dict(coverage["scope"]),
        "kind": "flight_matrix",
        "size": size,
        "outside_page_cells": outside,
        "page_indices": indices,
    }
    body["coverage"] = coverage
    result = stamp_search(body)
    retry = _price_cells(cells, result["queries"], report.currency)
    next_offset = offset + new_count
    left = retry + pending[width:]
    remaining = size - next_offset + len(left)
    result.update(
        mode="page",
        matrix=plan,
        cells=cells,
        remaining=remaining,
        retry_indices=left,
        next_cursor=_cursor(plan_id, next_offset, left) if remaining else None,
    )
    return result
