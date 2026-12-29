"""Synchronize distinct travel parties using only the supplied flight search snapshots."""

from __future__ import annotations

import heapq
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import groupby
from sys import float_info
from typing import Optional, Sequence

from viajante.airports import is_known_iata
from viajante.combinations import MAX_OFFERS, MAX_TOP, _Ticket, _ticket
from viajante.control import check_cancelled
from viajante.envelope import stamp_local
from viajante.evidence import LEDGER_SIZE, search_snapshot
from viajante.models_common import ISO_4217_CODES, _iso_z

MAX_RESULTS = LEDGER_SIZE
MAX_ORIGINS = 6
_PASSENGERS = ("adults", "children", "infants_in_seat", "infants_on_lap")
_MINUTE = timedelta(minutes=1)


@dataclass(frozen=True)
class _Arrival:
    origin: str
    result_id: str
    query_index: int
    ticket: _Ticket

    def to_dict(self) -> dict:
        t = self.ticket
        value = {
            "origin": self.origin,
            "result_id": self.result_id,
            "query_index": self.query_index,
            "offer_index": t.index,
            "evidence_id": t.evidence_id,
            "price": float(t.price),
            "departure_utc": _iso_z(t.departure),
            "arrival_utc": _iso_z(t.arrival),
            "retrieved_at": t.retrieved_at,
            "needs_bag_verify": t.needs_bag_verify,
        }
        if t.return_departure and t.return_arrival:
            value["return_departure_utc"] = _iso_z(t.return_departure)
            value["return_arrival_utc"] = _iso_z(t.return_arrival)
        return value


def _active(ticket: _Ticket, latest: datetime, gap: int, shared_hours: float) -> bool:
    if (latest - ticket.arrival).total_seconds() > gap * 60:
        return False
    if ticket.return_departure is None:
        return True
    seconds = (ticket.return_departure - latest).total_seconds()
    return seconds > 0 and seconds / 3600 >= shared_hours


def _best(
    candidates: list[_Arrival], origins: list[str], gap: int, shared_hours: float
) -> list[_Arrival]:
    """Sweep every possible last arrival. Each quote expires only once.

    At a fixed last arrival the constraints separate by origin. Keep the cheapest
    active quote for each, preferring a later landing on ties to minimize the gap.
    A choice landing entirely earlier was also eligible at its own last arrival.
    """
    ordered = sorted(candidates, key=lambda a: a.ticket.arrival)
    pools: dict[str, list[tuple[Decimal, int]]] = {origin: [] for origin in origins}
    best: list[_Arrival] = []
    best_key = None
    for end, batch in groupby(range(len(ordered)), key=lambda i: ordered[i].ticket.arrival):
        for index in batch:
            item = ordered[index]
            heapq.heappush(pools[item.origin], (item.ticket.price, -index))
        selected = []
        for heap in pools.values():
            while heap and not _active(ordered[-heap[0][1]].ticket, end, gap, shared_hours):
                heapq.heappop(heap)
            if not heap:
                break
            selected.append(ordered[-heap[0][1]])
        else:
            times = [a.ticket.arrival for a in selected]
            key = (sum(a.ticket.price for a in selected), max(times) - min(times), max(times))
            if best_key is None or key < best_key:
                best_key, best = key, selected
    return best


def _meeting(destination: str, selected: list[_Arrival]) -> dict:
    times = [a.ticket.arrival for a in selected]
    first, last = min(times), max(times)
    meeting = {
        "destination": destination,
        "total": float(sum(a.ticket.price for a in selected)),
        "arrival_gap_minutes": (last - first) // _MINUTE,
        "first_arrival_utc": _iso_z(first),
        "last_arrival_utc": _iso_z(last),
        "parts": [a.to_dict() for a in selected],
    }
    returns = [a.ticket.return_departure for a in selected if a.ticket.return_departure]
    if returns:
        meeting["first_return_departure_utc"] = _iso_z(min(returns))
        meeting["shared_minutes"] = (min(returns) - last) // _MINUTE
    return meeting


def _party(parties: dict[str, dict[str, int]], route: dict, query: dict) -> None:
    origin, destination = route["origin"], route["destination"]
    if route.get("nearby_label") or not all(map(is_known_iata, (origin, destination))):
        raise ValueError("use named airports without nearby or metro expansion")
    _set_party(parties, origin, query)


def _set_party(parties: dict[str, dict[str, int]], origin: str, query: dict) -> None:
    occupants = {name: query.get(name, 0) for name in _PASSENGERS}
    if any(type(n) is not int or n < 0 for n in occupants.values()) or not occupants["adults"]:
        raise ValueError("each origin needs proven passenger counts")
    if parties.setdefault(origin, occupants) != occupants:
        raise ValueError("passenger counts must match across queries for each origin")


def find_meetup(
    result_ids: Sequence[str],
    *,
    max_arrival_gap_minutes: int,
    min_shared_hours: Optional[float] = None,
    top: int = 5,
) -> dict:
    """One lowest total per common airport, among the listed offers only."""
    if (
        not isinstance(result_ids, Sequence)
        or isinstance(result_ids, str)
        or not 1 <= len(result_ids) <= MAX_RESULTS
        or not all(isinstance(token, str) and token for token in result_ids)
    ):
        raise ValueError(f"result_ids must contain 1 to {MAX_RESULTS} flight result IDs")
    if type(top) is not int or not 1 <= top <= MAX_TOP:
        raise ValueError(f"top must be an integer from 1 to {MAX_TOP}")
    if type(max_arrival_gap_minutes) is not int or max_arrival_gap_minutes < 0:
        raise ValueError("max_arrival_gap_minutes must be a non-negative integer")
    if min_shared_hours is not None and (
        isinstance(min_shared_hours, bool)
        or not isinstance(min_shared_hours, (int, float))
        or not 0 <= min_shared_hours <= float_info.max
    ):
        raise ValueError("min_shared_hours must be a finite non-negative number")

    pools: dict[str, list[_Arrival]] = defaultdict(list)
    parties: dict[str, dict[str, int]] = {}
    seen: set[str] = set()
    snapshots: set[int] = set()
    rejected: Counter[str] = Counter()
    empty, unsearched, incomplete, outside = [], [], [], []
    currency = trip = None
    query_count = offer_count = 0
    for token in result_ids:
        try:
            snapshot = search_snapshot(token, ("search_flights_tool", "_matrix_page"))
        except ValueError as exc:
            raise ValueError(
                "result_ids must reference recent search_flights or search_matrix results"
            ) from exc
        if id(snapshot) in snapshots:
            raise ValueError("result_ids must reference distinct searches")
        snapshots.add(id(snapshot))
        rows = snapshot.get("queries")
        if not isinstance(rows, list) or not rows:
            raise ValueError("result_ids must contain flight queries")
        code = snapshot.get("currency")
        if (
            not isinstance(code, str)
            or code not in ISO_4217_CODES
            or (currency and code != currency)
        ):
            raise ValueError("all searches must have the same proven currency")
        currency = code
        if snapshot.get("completeness") != "complete":
            incomplete.append(token)
        coverage = snapshot.get("coverage")
        if snapshot.get("mode") == "page":
            plan = snapshot.get("matrix")
            if not isinstance(plan, dict) or not isinstance(coverage, dict):
                raise ValueError("result_ids must reference a matrix page with coverage")
            axes = plan["axes"]
            # Even a one-cell page must retain every intended party. There may be
            # millions of cells outside it, so do not expand missing combinations.
            for code_origin in axes["origins"]:
                _set_party(parties, code_origin, axes)
            count = coverage["scope"]["outside_page_cells"]
            if count:
                outside.append({"result_id": token, "cells": count})
        elif isinstance(coverage, dict):
            for missing in coverage.get("scope", {}).get("unsearched_queries", []):
                # search_flights takes one occupancy for the whole adaptive batch,
                # including any party the budget could not reach.
                _party(parties, missing, rows[0]["query"])
                pools.setdefault(missing["destination"], [])
                unsearched.append({"result_id": token, **missing})

        for index, row in enumerate(rows):
            check_cancelled()
            query_count += 1
            query = {k: v for k, v in row["query"].items() if k != "google_flights_url"}
            kind = query.get("trip")
            if kind not in ("one-way", "rt") or (trip and kind != trip):
                raise ValueError("use only one-way flights or only round-trip packages")
            trip = kind
            if trip == "one-way" and min_shared_hours is not None:
                raise ValueError("min_shared_hours requires round-trip packages")
            origin, destination = query["origin"], query["destination"]
            _party(parties, query, query)
            pool = pools[destination]
            offers = row.get("offers", [])
            if len(offers) > MAX_OFFERS:
                raise ValueError(f"each query accepts at most {MAX_OFFERS} returned offers")
            if not offers:
                empty.append(
                    {
                        "result_id": token,
                        "query_index": index,
                        "origin": origin,
                        "destination": destination,
                        "empty_reason": row.get("empty_reason"),
                    }
                )
            offer_count += len(offers)
            for position, offer in enumerate(offers):
                ticket = _ticket(position, query, offer, currency)
                if ticket is None:
                    rejected["evidence_unproven"] += 1
                elif ticket.evidence_id in seen:
                    rejected["duplicate"] += 1
                else:
                    seen.add(ticket.evidence_id)
                    pool.append(_Arrival(origin, token, index, ticket))

    if not 2 <= len(parties) <= MAX_ORIGINS:
        raise ValueError(f"meetups require 2 to {MAX_ORIGINS} distinct origin airports")
    ordered = sorted(parties)
    meetups, unmatched = [], []
    for destination, options in sorted(pools.items()):
        check_cancelled()
        missing_origins = sorted(parties.keys() - {a.origin for a in options})
        chosen = (
            []
            if missing_origins
            else _best(options, ordered, max_arrival_gap_minutes, min_shared_hours or 0)
        )
        if chosen:
            meetups.append(_meeting(destination, chosen))
        else:
            unmatched.append({"destination": destination, "missing_origins": missing_origins})
    meetups.sort(key=lambda m: (m["total"], m["arrival_gap_minutes"], m["destination"]))
    partial = bool(incomplete or unsearched or rejected["evidence_unproven"])
    return stamp_local(
        {
            "trip": trip,
            "currency": currency,
            "origins": ordered,
            "parties": parties,
            "max_arrival_gap_minutes": max_arrival_gap_minutes,
            "min_shared_hours": min_shared_hours,
            "top": top,
            "truncated": len(meetups) > top,
            "coverage": {
                "queries": query_count,
                "offers": offer_count,
                "eligible_offers": len(seen),
                "destinations": len(pools),
                "matched_destinations": len(meetups),
                "unmatched": unmatched,
                "empty_queries": empty,
                "unsearched_queries": unsearched,
                "outside_pages": outside,
                "incomplete_results": incomplete,
            },
            "rejected_offers": dict(rejected),
            "meetups": meetups[:top],
        },
        partial=partial,
    )
