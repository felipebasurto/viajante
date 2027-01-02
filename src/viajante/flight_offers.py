"""Offer normalization, shop filtering, ranking, stop comparison, and recommendation."""

from __future__ import annotations

import math
import re
from dataclasses import replace
from decimal import Decimal
from typing import Any, Optional, Sequence, Tuple

from viajante.carriers import _normalize_airline, _passes_airline_filters
from viajante.defaults import FLIGHT_SEARCH_SORTS as FLIGHT_SEARCH_SORTS
from viajante.defaults import FLIGHT_SORTS, FlightSearchSort
from viajante.defaults import FlightSort as FlightSort
from viajante.flight_filters import (
    OfferFilters,
    _meets_requirements,
    _passes_layover_bounds,
    _passes_overnight_filters,
    _passes_via_filters,
)
from viajante.flight_packages import _passes_packaged_filters, package_shop_filters
from viajante.flight_routes import _trip_max_stops
from viajante.flight_time import matches_trip_window, meets_min_stay, stay_minutes
from viajante.google_flights_rpc import RawFlightCard
from viajante.models import (
    FlightOffer,
    RawJourneyLeg,
    RoundTrip,
    StopsCompare,
    StopsCompareSide,
    Trip,
)
from viajante.models_flights import FlightFrontier, ParetoEntry, Recommendation, Requirements
from viajante.parsers import clock_minutes as _clock_minutes
from viajante.parsers import normalize_clock, parse_duration_hours, parse_price, parse_stops_count
from viajante.recommend import hide_slow_connections, recommend_offers

UNKNOWN_DURATION_SORTS_LAST = float("inf")


LOW_COST_NAMES = [
    "AirAsia",
    "Batik Air",
    "Cebu Pacific",
    "easyJet",
    "Eurowings",
    "IndiGo",
    "Jetstar",
    "Jin Air",
    "Norwegian",
    "Peach",
    "Pegasus",
    "Ryanair",
    "Scoot",
    "Transavia",
    "T'way",
    "Vietjet",
    "Volotea",
    "Vueling",
    "Wizz Air",
    "ZIPAIR",
]


def validate_sort(sort: str) -> None:
    if sort not in FLIGHT_SORTS:
        raise ValueError(
            "sort must be 'ranked', 'fare', 'price', 'duration', 'departure', or 'arrival'"
        )


_LOW_COST_PATTERN = re.compile(
    r"\b(?:" + "|".join(re.escape(_normalize_airline(name)) for name in LOW_COST_NAMES) + r")\b"
)


def is_low_cost(airline_text: str) -> bool:
    return _LOW_COST_PATTERN.search(_normalize_airline(airline_text)) is not None


def _bag_evidence(
    raw: RawFlightCard,
    airline_text: str,
    *,
    baggage_buffer: int,
    requested: bool,
) -> tuple[int, bool]:
    knows = raw.checked_bags is not None or raw.carry_on is not None
    if knows:
        return 0, False
    needs_verify = is_low_cost(airline_text)
    if requested:
        return 0, needs_verify
    return (baggage_buffer if needs_verify else 0), needs_verify


def _package_totals(legs: Sequence[RawJourneyLeg]) -> tuple[Optional[int], Optional[float]]:
    stops = [parse_stops_count(leg.stops) for leg in legs]
    hours = [parse_duration_hours(leg.duration) for leg in legs]
    known_stops = [count for count in stops if count is not None]
    known_hours = [value for value in hours if value is not None]
    stops_count = max(known_stops) if len(known_stops) == len(stops) else None
    total = sum(known_hours) if len(known_hours) == len(hours) else None
    return stops_count, total


def _package_stops_text(count: Optional[int]) -> Optional[str]:
    if count is None:
        return None
    if count == 0:
        return "Nonstop"
    return f"{count} stop" if count == 1 else f"{count} stops"


def _package_duration_text(hours: Optional[float]) -> Optional[str]:
    if hours is None:
        return None
    minutes = round(hours * 60)
    return f"{minutes // 60} hr {minutes % 60} min"


def _normalize_offer(
    raw: RawFlightCard,
    max_stops: int,
    *,
    baggage_buffer: int = 0,
    max_layover_hours: Optional[float] = None,
    airlines: Optional[Sequence[str]] = None,
    exclude_airlines: Optional[Sequence[str]] = None,
    depart_window: Optional[Tuple[int, int]] = None,
    arrive_before: Optional[int] = None,
    depart_after: Optional[int] = None,
    depart_before: Optional[int] = None,
    arrive_after: Optional[int] = None,
    round_trip: Optional[RoundTrip] = None,
    outbound_after: Optional[int] = None,
    return_by: Optional[str] = None,
    min_stay_hours: Optional[float] = None,
    max_duration_hours: Optional[float] = None,
    min_layover_hours: Optional[float] = None,
    via: Optional[Sequence[str]] = None,
    exclude_via: Optional[Sequence[str]] = None,
    no_overnight: Optional[Sequence[str]] = None,
    require_overnight: Optional[Sequence[str]] = None,
    bags: Optional[int] = None,
    carry_on: Optional[int] = None,
    price_cap: Optional[int] = None,
    enforce_requirements: bool = True,
) -> Optional[FlightOffer]:
    """Parse one card. ``enforce_requirements=False`` keeps offers that miss the stop cap,
    clock bounds, duration cap, or bag ask so the recommendation can report a relaxation."""
    if round_trip is None and any(
        bound is not None for bound in (outbound_after, return_by, min_stay_hours)
    ):
        raise ValueError("round-trip time filters require a round trip")
    price_text = raw.price or ""
    price = parse_price(price_text)
    if price is None or price <= 0:
        return None
    if not _passes_airline_filters(raw, airlines=airlines, exclude_airlines=exclude_airlines):
        return None
    if price_cap is not None and price > price_cap:
        return None
    if not _passes_via_filters(raw, via=via, exclude_via=exclude_via):
        return None
    if not _passes_overnight_filters(
        raw, no_overnight=no_overnight, require_overnight=require_overnight
    ):
        return None
    stops_count = parse_stops_count(raw.stops)
    layover_hours = raw.layover_hours
    duration_hours = parse_duration_hours(raw.duration)
    if not _passes_layover_bounds(
        stops_count,
        layover_hours,
        [layover for leg in raw.legs for layover in leg.layovers],
        minimum=min_layover_hours,
        maximum=max_layover_hours,
    ):
        return None
    packaged = len(raw.legs) > 1
    if packaged:
        stops_count, duration_hours = _package_totals(raw.legs)
    airline = raw.airline or ""
    requested = bags is not None or carry_on is not None
    buffer, needs_verify = _bag_evidence(
        raw, airline, baggage_buffer=baggage_buffer, requested=requested
    )
    legs = tuple(
        RawJourneyLeg(
            departure=normalize_clock(leg.departure) or leg.departure,
            arrival=normalize_clock(leg.arrival) or leg.arrival,
            duration=leg.duration,
            stops=leg.stops,
            segments=leg.segments,
            layovers=leg.layovers,
        )
        for leg in raw.legs
    )
    offer = FlightOffer(
        airline=raw.airline,
        departure=normalize_clock(raw.departure) or raw.departure,
        arrival=normalize_clock(raw.arrival) or raw.arrival,
        price_text=price_text,
        price=price,
        duration=_package_duration_text(duration_hours) if packaged else raw.duration,
        duration_hours=duration_hours,
        stops=_package_stops_text(stops_count) if packaged else raw.stops,
        stops_count=stops_count,
        layover_city=None if packaged else raw.layover_city,
        layover_hours=None if packaged else layover_hours,
        flight_numbers=raw.flight_numbers,
        booking_token=raw.booking_token,
        baggage_buffer=buffer,
        needs_bag_verify=needs_verify,
        legs=legs,
        checked_bags=raw.checked_bags,
        carry_on=raw.carry_on,
    )
    if round_trip is not None:
        if not matches_trip_window(
            round_trip, offer, outbound_after=outbound_after, return_by=return_by
        ):
            return None
        minutes = stay_minutes(round_trip, offer)
        if min_stay_hours is not None and not meets_min_stay(minutes, min_stay_hours):
            return None
        if minutes is not None:
            offer = replace(offer, stay_minutes=minutes)
    if enforce_requirements and not _meets_requirements(
        raw,
        offer,
        max_stops,
        filters=OfferFilters(
            depart_window=depart_window,
            arrive_before=arrive_before,
            depart_after=depart_after,
            depart_before=depart_before,
            arrive_after=arrive_after,
            max_duration_hours=max_duration_hours,
        ),
        bags=bags,
        carry_on=carry_on,
    ):
        return None
    return offer


def _shop_offers(
    cards: Sequence[RawFlightCard],
    trip: Trip,
    filters: OfferFilters,
    *,
    baggage_buffer: int = 0,
) -> tuple[list[FlightOffer], list[FlightOffer]]:
    """One parse per card: (pool, eligible). Eligible also meets the requirements;
    the pool keeps the rest so a recommendation can report a relaxation.

    A round trip or multi-city package is judged on every journey. Flights, dates,
    flex and nearby days all filter here.
    """
    max_stops = _trip_max_stops(trip)
    packaged = len(trip.legs) > 1
    shop_filters = package_shop_filters(filters, packaged)
    # With alliances on the request the provider applied a unioned include;
    # a card may qualify through an alliance member we cannot verify locally.
    airlines = trip.airlines if not trip.alliances else None
    shared: dict[str, Any] = {
        **vars(shop_filters),
        "round_trip": trip if isinstance(trip, RoundTrip) else None,
        "baggage_buffer": baggage_buffer,
        "airlines": airlines,
        "exclude_airlines": trip.exclude_airlines,
        "bags": trip.bags,
        "carry_on": trip.carry_on,
        "price_cap": trip.price_cap,
    }
    pool: list[FlightOffer] = []
    eligible: list[FlightOffer] = []
    for raw in cards:
        offer = _normalize_offer(raw, max_stops, enforce_requirements=False, **shared)
        if offer is None:
            continue
        pool.append(offer)
        if _meets_requirements(
            raw,
            offer,
            max_stops,
            filters=shop_filters,
            bags=trip.bags,
            carry_on=trip.carry_on,
        ) and (not packaged or _passes_packaged_filters(offer, trip, filters)):
            eligible.append(offer)
    return pool, eligible


def offers_from_cards(
    cards: Sequence[RawFlightCard],
    trip: Trip,
    filters: OfferFilters,
    *,
    baggage_buffer: int = 0,
) -> list[FlightOffer]:
    """Owned offers that pass the trip's shop fields and the named post-filters."""
    return _shop_offers(cards, trip, filters, baggage_buffer=baggage_buffer)[1]


def _effective_cost(offer: FlightOffer) -> float:
    return offer.price + offer.baggage_buffer


def _duration_key(offer: FlightOffer) -> float:
    return offer.duration_hours if offer.duration_hours is not None else UNKNOWN_DURATION_SORTS_LAST


def _cheapest_by_fare(offers: Sequence[FlightOffer]) -> Optional[FlightOffer]:
    return min(offers, key=lambda offer: (offer.price, _duration_key(offer)), default=None)


def _cheapest_by_ranked(offers: Sequence[FlightOffer]) -> Optional[FlightOffer]:
    """Cheapest by owned fare+buffer. Missing buffer stamp is fare alone; never invent."""
    return min(
        offers, key=lambda offer: (_effective_cost(offer), _duration_key(offer)), default=None
    )


def compare_nonstop_vs_one_stop(offers: Sequence[FlightOffer]) -> Optional[StopsCompare]:
    """Cheapest cabin fare per stop bucket from one parsed set. No extra fetch."""
    nonstop = _cheapest_by_fare([offer for offer in offers if offer.stops_count == 0])
    one_stop = _cheapest_by_fare([offer for offer in offers if offer.stops_count == 1])
    if nonstop is None and one_stop is None:
        return None
    return StopsCompare(
        nonstop=StopsCompareSide.from_offer(nonstop) if nonstop is not None else None,
        one_stop=StopsCompareSide.from_offer(one_stop) if one_stop is not None else None,
    )


def flight_frontier(
    offers: Sequence[FlightOffer], *, currency: str, journeys: int, top: int, by_stay: bool = False
) -> FlightFrontier:
    """Compare fare and stops with either shorter travel or longer stays."""
    points: dict[tuple[float, int, int], tuple[FlightOffer, int]] = {}
    excluded = 0
    for offer in offers:
        hours, stops = offer.duration_hours, offer.stops_count
        if (
            not currency
            or (offer.evidence is not None and offer.evidence.currency != currency)
            or len(offer.legs) != journeys
            or hours is None
            or not math.isfinite(hours)
            or hours <= 0
            or stops is None
            or stops < 0
        ):
            excluded += 1
            continue
        travel = round(hours * 60)
        objective = travel
        if by_stay:
            if offer.stay_minutes is None:
                excluded += 1
                continue
            objective = -offer.stay_minutes
        points.setdefault((offer.price, objective, stops), (offer, travel))

    # In ascending (fare, time, stops) order a dominating point must already
    # have been seen. Negating stays lets the same minimum scan maximize time there.
    minimum: dict[int, int] = {}
    frontier = []
    for point in sorted(points):
        _, minutes, stops = point
        if any(s <= stops and t <= minutes for s, t in minimum.items()):
            continue
        minimum[stops] = minutes
        frontier.append(point)

    size = len(frontier)
    if size > top:
        # Reserve the extremes in order, then fill any remaining slots by fare.
        anchors = (
            frontier[0],
            min(frontier, key=lambda p: p[1]),
            min(frontier, key=lambda p: p[2]),
        )
        frontier = sorted(list(dict.fromkeys((*anchors, *frontier)))[:top])
    entries = []
    if frontier:
        base_price, base_objective, base_stops = frontier[0]
        base_travel = points[frontier[0]][1]
        for price, objective, stops in frontier:
            example, travel = points[price, objective, stops]
            entries.append(
                ParetoEntry(
                    offer=example,
                    duration_minutes=travel,
                    stops_count=stops,
                    price_delta=float(Decimal(str(price)) - Decimal(str(base_price))),
                    minutes_saved=base_travel - travel,
                    stay_minutes_delta=base_objective - objective if by_stay else None,
                    stops_delta=stops - base_stops,
                )
            )
    return FlightFrontier(len(offers) - excluded, excluded, size, tuple(entries), by_stay=by_stay)


def _offer_sort_key(offer: FlightOffer, sort: FlightSearchSort) -> tuple[float, float]:
    if sort == "stay":
        minutes = offer.stay_minutes
        return (-minutes if minutes is not None else float("inf"), offer.price)
    if sort == "duration":
        return (_duration_key(offer), offer.price)
    if sort in ("departure", "arrival"):
        minutes = _clock_minutes(getattr(offer, sort))
        primary = float(minutes) if minutes is not None else UNKNOWN_DURATION_SORTS_LAST
        return (primary, offer.price)
    primary = offer.price if sort in ("fare", "price") else _effective_cost(offer)
    return (primary, _duration_key(offer))


def _rank_offers(
    offers: Sequence[FlightOffer],
    *,
    top: int,
    sort: FlightSearchSort = "ranked",
) -> Tuple[FlightOffer, ...]:
    rows = offers if sort != "ranked" else hide_slow_connections(offers)
    rows = sorted(rows, key=lambda offer: _offer_sort_key(offer, sort))
    seen: set[tuple] = set()
    deduped: list[FlightOffer] = []
    for offer in rows:
        key = (
            offer.airline,
            offer.departure,
            offer.arrival,
            offer.price,
            offer.stops_count,
            offer.duration_hours,
            offer.layover_city,
            offer.flight_numbers,
            offer.stay_minutes,
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(offer)
        if len(deduped) >= top:
            break
    return tuple(deduped)


def _package_pools(
    offers: Sequence[FlightOffer],
    *,
    top: int,
    sort: FlightSearchSort,
    pareto: bool,
) -> tuple[list[FlightOffer], list[FlightOffer]]:
    """Keep the original ranking prefix. Only Pareto needs the remaining passing rows.

    Take chunks of ``top`` passing offers until there are enough distinct ranked offers.
    Later rows must not change the ordinary ranking, recommendation or stops comparison.
    """
    candidates = sorted(offers, key=lambda offer: _offer_sort_key(offer, sort))
    eligible: list[FlightOffer] = []
    for start in range(0, len(candidates), top):
        eligible.extend(candidates[start : start + top])
        if len(_rank_offers(eligible, top=top, sort=sort)) >= top:
            if pareto:
                return eligible, candidates
            break
    return eligible, eligible


def _recommend(
    trip: Trip,
    pool: Sequence[FlightOffer],
    filters: OfferFilters,
    *,
    currency: str,
    packaged: bool,
) -> Optional[Recommendation]:
    """Recommendation over the pool before the requirement filters, so a relaxation can show.

    Round-trip and multi-city offers only exist after the filters ran on every journey
    (the next journey is shopped lazily), so a package cannot be relaxed.
    """
    requirements = Requirements(
        max_stops=_trip_max_stops(trip),
        depart_window=filters.depart_window,
        depart_after=filters.depart_after,
        arrive_before=filters.arrive_before,
        depart_before=filters.depart_before,
        arrive_after=filters.arrive_after,
        max_duration=filters.max_duration_hours,
        carry_on=trip.carry_on,
        bags=trip.bags,
    )
    recommendation = recommend_offers(pool, requirements, currency=currency, relax=not packaged)
    if recommendation is None or not packaged:
        return recommendation
    note = (
        "Round-trip and multi-city: requirements were applied to every journey before ranking "
        "and cannot be relaxed."
    )
    return replace(recommendation, notes=(*recommendation.notes, note))
