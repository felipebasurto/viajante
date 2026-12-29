"""Cheapest and Pareto-optimal paths over ordered pools of observed one-way tickets."""

from __future__ import annotations

import heapq
import math
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import groupby, islice
from typing import Iterable, Mapping, Optional, Sequence

from viajante.evidence import search_snapshot
from viajante.models_common import _iso_z
from viajante.temporal import segment_instant, zoned_segment

MAX_LEGS = 6
MAX_OFFERS = 100
MAX_TOP = 50


@dataclass(frozen=True)
class _Ticket:
    index: int
    evidence_id: str
    price: Decimal
    departure: datetime
    arrival: datetime
    retrieved_at: str
    needs_bag_verify: bool
    return_departure: Optional[datetime] = None
    return_arrival: Optional[datetime] = None


def _journey_times(
    leg: dict, origin: str, destination: str, departure_date: str
) -> Optional[tuple[datetime, datetime]]:
    segments = leg.get("segments")
    if not segments or segments[0].get("departure_date") != departure_date:
        return None
    airport = origin
    first = previous = None
    for segment in segments:
        end = segment.get("destination")
        if not end or segment.get("origin") != airport:
            return None
        timed = zoned_segment(segment)
        dep = segment_instant(timed, "departure")
        arr = segment_instant(timed, "arrival")
        if dep is None or arr is None or dep >= arr or (previous and dep < previous):
            return None
        first = first or dep
        airport, previous = end, arr
    if not first or not previous or airport != destination:
        return None
    return first, previous


def _ticket(index: int, query: dict, offer: dict, currency: str) -> Optional[_Ticket]:
    price = offer.get("price")
    if isinstance(price, bool) or not isinstance(price, (int, float)):
        return None
    if not math.isfinite(price) or price <= 0:
        return None
    proof = offer.get("evidence")
    if not isinstance(proof, dict) or proof.get("source") != "google_flights":
        return None
    if proof.get("currency") != currency or proof.get("query") != query:
        return None
    if not proof.get("evidence_id") or not proof.get("retrieved_at"):
        return None
    legs = offer.get("legs")
    round_trip = query.get("trip") == "rt"
    if not isinstance(legs, list) or len(legs) != (2 if round_trip else 1):
        return None
    origin, destination = query["origin"], query["destination"]
    outbound = _journey_times(legs[0], origin, destination, query["departure_date"])
    if outbound is None:
        return None
    inbound = None
    if round_trip:
        inbound = _journey_times(legs[1], destination, origin, query["return_date"])
        if inbound is None or inbound[0] < outbound[1]:
            return None
    return _Ticket(
        index,
        proof["evidence_id"],
        Decimal(str(price)),
        outbound[0],
        outbound[1],
        proof["retrieved_at"],
        offer["needs_bag_verify"],
        inbound[0] if inbound else None,
        inbound[1] if inbound else None,
    )


def _pool(ref: Mapping[str, object]) -> tuple[dict, str, dict, list, bool]:
    if not isinstance(ref, Mapping) or set(ref) - {"result_id", "query_index"}:
        raise ValueError("each leg accepts only result_id and query_index")
    token = ref.get("result_id")
    if not isinstance(token, str) or not token:
        raise ValueError("each leg requires a search_flights result_id")
    result = search_snapshot(token, "search_flights_tool")
    rows = result.get("queries")
    if not isinstance(rows, list) or not rows:
        raise ValueError("result_id has no flight queries")
    index = ref.get("query_index", 0 if len(rows) == 1 else None)
    if type(index) is not int or not 0 <= index < len(rows):
        raise ValueError("query_index must select one zero-based query in result_id")
    row = rows[index]
    query = {key: value for key, value in row["query"].items() if key != "google_flights_url"}
    if query.get("trip") != "one-way" or row.get("status") != "ok" or not row.get("offers"):
        raise ValueError("each leg must select a priced one-way search_flights query")
    if len(row["offers"]) > MAX_OFFERS:
        raise ValueError(f"each leg accepts at most {MAX_OFFERS} returned offers")
    currency = result.get("currency")
    if not isinstance(currency, str) or not currency:
        raise ValueError("each leg requires a proven currency")
    reference = {"result_id": token, "query_index": index}
    return reference, currency, query, row["offers"], result.get("completeness") != "complete"


# A suffix can only see the last ticket's arrival. Keeping the cheapest k
# prefixes per last ticket is exact, even when the full product is enormous.
_Path = tuple[Decimal, tuple[int, ...]]


def _elapsed(
    pools: list[list[_Ticket]], path: tuple[int, ...], end: Optional[datetime] = None
) -> timedelta:
    arrival = end if end is not None else pools[-1][path[-1]].arrival
    return arrival - pools[0][path[0]].departure


def _frontier(
    paths: Iterable[_Path], pools: list[list[_Ticket]], end: Optional[datetime] = None
) -> list[_Path]:
    """Scan in price order. For each fare keep the fastest path, breaking ties by index."""
    frontier = []
    shortest = None
    for cost, group in groupby(paths, key=lambda row: row[0]):
        duration, path = min((_elapsed(pools, indices, end), indices) for _, indices in group)
        if shortest is None or duration < shortest:
            frontier.append((cost, path))
            shortest = duration
    return frontier


def _paths(
    pools: list[list[_Ticket]],
    minimum: int,
    maximum: Optional[int],
    top: int,
    *,
    pareto: bool = False,
) -> tuple[int, list[_Path]]:
    """Count all feasible paths and return either the cheapest k or the entire frontier."""
    if not all(pools):
        return 0, []
    counts = [1] * len(pools[0])
    best: list[list[_Path]] = [[(ticket.price, (i,))] for i, ticket in enumerate(pools[0])]
    unit = timedelta(microseconds=1)
    for early, late in zip(pools, pools[1:], strict=False):
        # A connection window is a contiguous slice of sorted arrivals. Equal
        # slices have identical counts and cheapest prefixes for every departure.
        origin = early[0].arrival
        order = sorted(range(len(early)), key=lambda i: early[i].arrival)
        arrivals = [(early[i].arrival - origin) // unit for i in order]
        windows: dict[tuple[int, int], tuple[int, list[_Path]]] = {}
        next_counts = []
        next_best = []
        for j, ticket in enumerate(late):
            departure = (ticket.departure - origin) // unit
            left = 0 if maximum is None else bisect_left(arrivals, departure - maximum * 60_000_000)
            right = bisect_right(arrivals, departure - minimum * 60_000_000)
            if (left, right) not in windows:
                valid = order[left:right]
                merged = heapq.merge(*(best[i] for i in valid if counts[i]))
                if pareto:
                    # Every prefix here takes the same next ticket. A later first
                    # departure saves time for every suffix, independent of the
                    # arrival used for this window. At most one path per start survives.
                    keep = _frontier(merged, pools, end=ticket.arrival)
                else:
                    keep = list(islice(merged, top))
                windows[left, right] = sum(counts[i] for i in valid), keep
            count, prefixes = windows[left, right]
            next_counts.append(count)
            next_best.append([(cost + ticket.price, path + (j,)) for cost, path in prefixes])
        counts, best = next_counts, next_best
    merged = heapq.merge(*best)
    if pareto:
        return sum(counts), _frontier(merged, pools)
    return sum(counts), list(islice(merged, top))


def combine(
    legs: Sequence[Mapping[str, object]],
    minimum: int,
    maximum: Optional[int],
    top: int,
    *,
    pareto: bool = False,
) -> tuple[dict, bool]:
    if not 2 <= len(legs) <= MAX_LEGS:
        raise ValueError(f"legs must contain 2 to {MAX_LEGS} ordered references")
    if type(minimum) is not int or minimum < 0:
        raise ValueError("min_connection_minutes must be a non-negative integer")
    if maximum is not None and (type(maximum) is not int or maximum < minimum):
        raise ValueError(
            "max_connection_minutes must be an integer at least min_connection_minutes"
        )
    if type(top) is not int or not 1 <= top <= MAX_TOP:
        raise ValueError(f"top must be an integer from 1 to {MAX_TOP}")
    if not isinstance(pareto, bool):
        raise ValueError("pareto must be a boolean")
    pools = []
    inputs = []
    rejected: Counter[str] = Counter()
    party = currency = previous = None
    partial = False
    for leg in legs:
        reference, code, query, offers, incomplete = _pool(leg)
        occupancy = tuple(
            query.get(k, 0) for k in ("adults", "children", "infants_in_seat", "infants_on_lap")
        )
        if currency is not None and code != currency:
            raise ValueError("all legs must have the same currency")
        if party is not None and party != occupancy:
            raise ValueError("all legs must have the same passenger counts")
        if previous is not None and previous != query["origin"]:
            raise ValueError("successive legs must meet at the same airport")
        party, currency, previous = occupancy, code, query["destination"]
        partial |= incomplete
        pool = []
        seen = set()
        for index, offer in enumerate(offers):
            ticket = _ticket(index, query, offer, code)
            if ticket is None:
                rejected["evidence_unproven"] += 1
                partial = True
            elif ticket.evidence_id in seen:
                rejected["duplicate"] += 1
            else:
                seen.add(ticket.evidence_id)
                pool.append(ticket)
        inputs.append(
            {
                **reference,
                "origin": query["origin"],
                "destination": query["destination"],
                "departure_date": query["departure_date"],
                "offers": len(offers),
                "eligible": len(pool),
            }
        )
        pools.append(pool)
    count, paths = _paths(pools, minimum, maximum, top, pareto=pareto)
    frontier_size = len(paths)
    if pareto and frontier_size > top:
        paths = paths[:1] if top == 1 else [*paths[: top - 1], paths[-1]]
    itineraries = []
    for total, path in paths:
        tickets = [pool[i] for pool, i in zip(pools, path, strict=True)]
        comparison: dict[str, object] = {}
        if pareto:
            base_total, base_path = paths[0]
            elapsed = _elapsed(pools, path)
            comparison = {
                "departure_utc": _iso_z(tickets[0].departure),
                "arrival_utc": _iso_z(tickets[-1].arrival),
                "elapsed_minutes": elapsed // timedelta(minutes=1),
                "price_delta": float(total - base_total),
                "minutes_saved": (_elapsed(pools, base_path) - elapsed) // timedelta(minutes=1),
            }
        itineraries.append(
            {
                "split_ticket": True,
                "connection_protected": False,
                "currency": currency,
                "total": float(total),
                **comparison,
                "connection_minutes": [
                    int((b.departure - a.arrival).total_seconds() // 60)
                    for a, b in zip(tickets, tickets[1:], strict=False)
                ],
                "parts": [
                    {
                        "offer_index": t.index,
                        "evidence_id": t.evidence_id,
                        "price": float(t.price),
                        "retrieved_at": t.retrieved_at,
                        "needs_bag_verify": t.needs_bag_verify,
                    }
                    for t in tickets
                ],
            }
        )
    result: dict[str, object] = {
        "legs": inputs,
        "currency": currency,
        "min_connection_minutes": minimum,
        "max_connection_minutes": maximum,
        "rejected_offers": dict(rejected),
        "eligible_combinations": math.prod(map(len, pools)),
        "feasible_combinations": count,
        "itineraries": itineraries,
    }
    if pareto:
        result["pareto"] = {
            "criteria": ["total", "elapsed_minutes"],
            "frontier_size": frontier_size,
            "truncated": frontier_size > top,
        }
    return result, partial
