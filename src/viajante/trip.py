"""Owned trip total: flight fare plus hotel stay when dates overlap.

Does not fetch by itself except `search_trip`, which runs the existing
flight then hotel loops sequentially. Never invents a fare or a stay.
"""

from __future__ import annotations

import threading
from datetime import date
from typing import Callable, Optional, Sequence, Tuple

from viajante.airports import get_airport, metro_of
from viajante.control import controlled
from viajante.flight_offers import FlightSort
from viajante.flight_routes import metro_codes_in_label, overlay_trip_fields
from viajante.flights import DEFAULT_TOP, search_flights
from viajante.hotels import HotelSourceName, search_hotels, validate_hotel_search_args
from viajante.models import (
    FETCH_LANGUAGE,
    HotelQuery,
    HotelQuerySuccess,
    HotelSearchReport,
    MultiCity,
    QuerySuccess,
    RoundTrip,
    SearchReport,
    Trip,
    TripSearchReport,
    TripTotal,
    format_money,
)
from viajante.quote import resolve_trips_currency


def trip_date_span(query: Trip) -> tuple[date, date]:
    """Dates are ordered at construction. Avoid rebuilding legs to read them."""
    if isinstance(query, MultiCity):
        return query.legs[0].departure_date, query.legs[-1].departure_date
    if isinstance(query, RoundTrip):
        return query.departure_date, query.return_date
    return query.departure_date, query.departure_date


def dates_overlap(
    flight_start: date,
    flight_end: date,
    check_in: date,
    check_out: date,
) -> bool:
    return flight_start <= check_out and check_in <= flight_end


def _itinerary_span(trips: Sequence[Trip]) -> tuple[date, date]:
    """First to last flight date over every journey of a non-empty itinerary."""
    spans = [trip_date_span(trip) for trip in trips]
    return min(span[0] for span in spans), max(span[1] for span in spans)


def _overlaps_itinerary(trips: Sequence[Trip], hotel: HotelQuery) -> bool:
    return bool(trips) and dates_overlap(*_itinerary_span(trips), hotel.check_in, hotel.check_out)


def stay_window_from_trips(trips: Sequence[Trip]) -> Optional[tuple[date, date]]:
    """Infer hotel check-in/out from owned flight dates. None if only one day."""
    if not trips:
        return None
    start, end = _itinerary_span(trips)
    return (start, end) if start < end else None


def _city_or_code(code: str) -> str:
    airport = get_airport(code)
    if airport is None or not airport.city.strip():
        return code
    return airport.city


def _fare_group_key(query: Trip) -> tuple[str, tuple[tuple[str, str, date], ...]]:
    """Only nearby or metro alternatives for the same dated journey share a minimum."""
    label = getattr(query, "nearby_label", None)
    metros = metro_codes_in_label(label)

    def airport(code: str) -> str:
        if not label:
            return code
        metro = metro_of(code)
        return metro if metro in metros else _city_or_code(code)

    kind = (
        "multi" if isinstance(query, MultiCity) else "rt" if isinstance(query, RoundTrip) else "ow"
    )
    return kind, tuple(
        (airport(leg.origin), airport(leg.destination), leg.departure_date) for leg in query.legs
    )


def _cheapest_fare(result: QuerySuccess) -> Optional[float]:
    if not result.offers:
        return None
    return min(offer.price for offer in result.offers)


def _owned_flight_fare(
    flights: SearchReport,
    hotel_queries: Sequence[HotelQuery],
) -> Optional[float]:
    """Cheapest owned fare per dated journey. Nearby and metro alternatives share it.

    Overlap is judged on the whole itinerary, so a stay that starts after an overnight
    outbound still counts that outbound.
    """
    trips = [result.query for result in flights.queries]
    if not any(_overlaps_itinerary(trips, hotel) for hotel in hotel_queries):
        return None
    groups: dict[tuple[str, tuple[tuple[str, str, date], ...]], float] = {}
    seen: set[tuple[str, tuple[tuple[str, str, date], ...]]] = set()
    for result in flights.queries:
        key = _fare_group_key(result.query)
        seen.add(key)
        if not isinstance(result, QuerySuccess):
            continue
        fare = _cheapest_fare(result)
        if fare is None:
            continue
        current = groups.get(key)
        if current is None or fare < current:
            groups[key] = fare
    if not groups or seen - groups.keys():
        return None
    return sum(groups.values())


def _owned_hotel_stay(
    hotels: HotelSearchReport,
    flight_queries: Sequence[Trip],
) -> Optional[tuple[float, int]]:
    best: Optional[tuple[float, int]] = None
    for result in hotels.queries:
        if not _overlaps_itinerary(flight_queries, result.query):
            continue
        if not isinstance(result, HotelQuerySuccess) or not result.offers:
            continue
        stay = min(offer.total_price for offer in result.offers)
        nights = result.query.nights
        if best is None or stay < best[0]:
            best = (stay, nights)
    return best


def owned_trip_total(
    flights: SearchReport,
    hotels: HotelSearchReport,
) -> Optional[TripTotal]:
    """Sum owned fare + owned stay. None if either side missed or dates miss."""
    if flights.currency.casefold() != hotels.currency.casefold():
        return None
    hotel_queries = tuple(result.query for result in hotels.queries)
    flight_queries = tuple(result.query for result in flights.queries)
    fare = _owned_flight_fare(flights, hotel_queries)
    stay = _owned_hotel_stay(hotels, flight_queries)
    if fare is None or stay is None:
        return None
    stay_amount, nights = stay
    return TripTotal(
        flight_fare=fare,
        hotel_stay=stay_amount,
        total=fare + stay_amount,
        nights=nights,
    )


@controlled
def search_trip(
    trips: Sequence[Trip],
    hotel_query: HotelQuery,
    *,
    top: int = DEFAULT_TOP,
    baggage_buffer: Optional[int] = None,
    progress: Optional[Callable[[str], None]] = None,
    sort: FlightSort = "ranked",
    fetch: str = "auto",
    max_layover_hours: Optional[float] = None,
    min_layover_hours: Optional[float] = None,
    max_duration_hours: Optional[float] = None,
    airlines: Optional[Sequence[str]] = None,
    exclude_airlines: Optional[Sequence[str]] = None,
    alliances: Optional[Sequence[str]] = None,
    exclude_alliances: Optional[Sequence[str]] = None,
    depart_window: Optional[Tuple[int, int]] = None,
    arrive_before: Optional[int] = None,
    depart_after: Optional[int] = None,
    via: Optional[Sequence[str]] = None,
    exclude_via: Optional[Sequence[str]] = None,
    no_overnight: Optional[Sequence[str]] = None,
    require_overnight: Optional[Sequence[str]] = None,
    exclude_airports: Optional[Sequence[str]] = None,
    include_airports: Optional[Sequence[str]] = None,
    bags: Optional[int] = None,
    carry_on: Optional[int] = None,
    price_cap: Optional[int] = None,
    currency: Optional[str] = None,
    country: Optional[str] = None,
    hotel_source: HotelSourceName = "google",
    cancel: Optional[threading.Event] = None,
    deadline_seconds: Optional[float] = None,
) -> TripSearchReport:
    """Run flights then hotels sequentially. Omit trip_total when either misses."""
    if not trips:
        raise ValueError("at least one query is required")
    if any(item.children or item.infants_in_seat or item.infants_on_lap for item in trips):
        raise ValueError(
            "search_trip cannot combine child or infant occupancy with hotels; "
            "hotel occupancy is adults-only. Use search_flights, then search_hotels."
        )
    currency = resolve_trips_currency(currency, trips)
    validate_hotel_search_args((hotel_query,), top=top, source=hotel_source)
    flights = search_flights(
        overlay_trip_fields(
            trips,
            bags=bags,
            carry_on=carry_on,
            price_cap=price_cap,
        ),
        top=top,
        baggage_buffer=baggage_buffer,
        progress=progress,
        sort=sort,
        fetch=fetch,
        max_layover_hours=max_layover_hours,
        min_layover_hours=min_layover_hours,
        max_duration_hours=max_duration_hours,
        airlines=airlines,
        exclude_airlines=exclude_airlines,
        alliances=alliances,
        exclude_alliances=exclude_alliances,
        depart_window=depart_window,
        arrive_before=arrive_before,
        depart_after=depart_after,
        via=via,
        exclude_via=exclude_via,
        no_overnight=no_overnight,
        require_overnight=require_overnight,
        exclude_airports=exclude_airports,
        include_airports=include_airports,
        currency=currency,
        country=country,
    )
    hotels = search_hotels(
        (hotel_query,),
        top=top,
        progress=progress,
        source=hotel_source,
        currency=currency,
    )
    fetch_ms: Optional[int] = None
    if flights.fetch_ms is not None or hotels.fetch_ms is not None:
        fetch_ms = (flights.fetch_ms or 0) + (hotels.fetch_ms or 0)
    searched_at = max(flights.searched_at, hotels.searched_at)
    return TripSearchReport(
        searched_at=searched_at,
        flights=flights,
        hotels=hotels,
        trip_total=owned_trip_total(flights, hotels),
        locale=FETCH_LANGUAGE,
        currency=flights.currency,
        fetch_ms=fetch_ms,
    )


def format_trip_total(total: TripTotal, currency: str) -> str:
    nights_label = "night" if total.nights == 1 else "nights"
    return (
        f"Trip total: {format_money(total.flight_fare, currency)} fare + "
        f"{format_money(total.hotel_stay, currency)} stay "
        f"(total stay, {total.nights} {nights_label}) = "
        f"{format_money(total.total, currency)}"
    )
