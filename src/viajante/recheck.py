"""Re-check an earlier flight offer against a fresh Google Flights search.

The outcome is one of ``same_price``, ``price_changed``, ``substituted``,
``not_found`` or ``check_failed``. A positive outcome always rests on an offer from a
search that ran now; nothing is replayed from the MCP cache and no amount is inferred.
``not_found`` means a completed check found nothing. ``check_failed`` means the check
did not run to an answer (blocked, rate-limited, incomplete offers, any provider
error): ``check_completed`` is false and that says nothing about whether the offer
exists. A re-check is still not a booking guarantee; the price is confirmed on the
provider's own page.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from viajante.airports import airport_geo
from viajante.carriers import (
    _airline_filter_hit,
    _passes_airline_filters,
    local_airlines,
    parse_airline_codes,
    parse_alliances,
)
from viajante.envelope import _FAILURE_PRIORITY, _failure_status
from viajante.flights import every_package, search_flights
from viajante.google_flights_rpc import RawFlightCard
from viajante.models import (
    FlightLeg,
    FlightQuery,
    MultiCity,
    ProviderShop,
    QueryFailure,
    RoundTrip,
    SearchError,
    SearchErrorCode,
    SearchReport,
    Trip,
    normalize_currency,
)
from viajante.models_common import format_amount
from viajante.models_common import require_mapping as _mapping
from viajante.parsers import clock_minutes as _clock_minutes
from viajante.parsers import normalize_clock, parse_stops_count
from viajante.ratelimit import NOT_SENT
from viajante.storage import write_json_atomic
from viajante.temporal import zone_instants

SCHEMA_VERSION = 1
# ponytail: a one-way shop returns every card in one request; the result says how many offers
# were compared when more than this came back.
ONE_WAY_TOP = 100
# Only the price-history key of a packaged recheck. Both transports fetch every package
# before `top` applies, and a capped package pool hides its own truncation, so all are compared.
PACKAGED_TOP = 20
# ponytail: heuristic ceiling for "close alternative" when no flight number is shared.
CLOSE_DEPARTURE_MINUTES = 90
CAVEAT = (
    "A re-check is not a booking guarantee. Confirm the price and terms on the "
    "provider's own page before relying on them."
)
_FLIGHT_NUMBER = re.compile(r"^([A-Z0-9]{2})0*(\d+[A-Z]?)$")
_SHOP_KEYS = ("adults", "cabin")
# Page options with no local check. The other google_filters only pre-trim the page.
_ECHO_ONLY = ("less_emissions", "hide_separate_tickets")


@dataclass(frozen=True)
class _Segment:
    flight_number: Optional[str]
    carrier: Optional[str]
    airline: Optional[str]
    clock: Optional[str]
    day: Optional[str]
    origin: Optional[str]
    destination: Optional[str]


def _text(value: object) -> Optional[str]:
    return value.strip() or None if isinstance(value, str) else None


def _flight_number(value: object) -> Optional[str]:
    text = _text(value)
    if text is None:
        return None
    compact = re.sub(r"\s+", "", text).upper()
    match = _FLIGHT_NUMBER.match(compact)
    return f"{match.group(1)}{match.group(2)}" if match else compact


def _journeys(offer: Mapping[str, Any]) -> tuple[tuple[_Segment, ...], ...]:
    legs = offer.get("legs")
    if not isinstance(legs, Sequence) or isinstance(legs, str) or not legs:
        raise ValueError("offer.legs is required to establish the itinerary identity")
    journeys = []
    for leg in legs:
        leg = _mapping(leg, role="offer.legs[]")
        rows = leg.get("segments")
        if rows is not None and (not isinstance(rows, Sequence) or isinstance(rows, str)):
            raise ValueError("offer.legs[].segments must be a list")
        if rows:
            journeys.append(
                tuple(
                    _Segment(
                        flight_number=_flight_number(row.get("flight_number")),
                        carrier=(_text(row.get("carrier")) or "").upper() or None,
                        airline=_text(row.get("airline")),
                        clock=normalize_clock(_text(row.get("departure"))),
                        day=_text(row.get("departure_date")),
                        origin=(_text(row.get("origin")) or "").upper() or None,
                        destination=(_text(row.get("destination")) or "").upper() or None,
                    )
                    for row in (_mapping(r, role="offer.legs[].segments[]") for r in rows)
                )
            )
        else:
            journeys.append(
                (
                    _Segment(
                        None,
                        None,
                        _text(offer.get("airline")),
                        normalize_clock(_text(leg.get("departure"))),
                        None,
                        None,
                        None,
                    ),
                )
            )
    return tuple(journeys)


def _same_carrier(old: _Segment, new: _Segment) -> bool:
    if old.carrier and new.carrier:
        return old.carrier == new.carrier
    if old.airline and new.airline:
        return old.airline.casefold() == new.airline.casefold()
    return False


def _segment_match(old: _Segment, new: _Segment, basis: str) -> bool:
    if old.clock is None or old.clock != new.clock:
        return False
    if old.day and new.day and old.day != new.day:
        return False
    if old.origin and old.origin != new.origin:
        return False
    if old.destination and old.destination != new.destination:
        return False
    if old.flight_number is not None:
        return old.flight_number == new.flight_number
    return basis == "carrier_times" and _same_carrier(old, new)


def _identical(old: tuple, new: tuple, basis: str) -> bool:
    return len(old) == len(new) and all(
        len(a) == len(b) and all(_segment_match(x, y, basis) for x, y in zip(a, b, strict=True))
        for a, b in zip(old, new, strict=True)
    )


def _gap(a: Optional[str], b: Optional[str]) -> Optional[int]:
    left, right = _clock_minutes(a), _clock_minutes(b)
    if left is None or right is None:
        return None
    diff = abs(left - right)
    return min(diff, 1440 - diff)


def _shared_numbers(a: tuple[_Segment, ...], b: tuple[_Segment, ...]) -> int:
    old = {s.flight_number for s in a if s.flight_number}
    return len(old & {s.flight_number for s in b if s.flight_number})


def _same_route(a: tuple[_Segment, ...], b: tuple[_Segment, ...]) -> bool:
    """Same end airports unless either is unknown (a query already fixes the route)."""
    return not (
        (a[0].origin and b[0].origin and a[0].origin != b[0].origin)
        or (a[-1].destination and b[-1].destination and a[-1].destination != b[-1].destination)
    )


def _closeness(old: tuple, new: tuple) -> Optional[tuple[int, int]]:
    """(shared flight numbers, total departure gap) when every journey is close, else None.

    Close means a shared flight number, or a first departure within the window on the same
    marketing carrier. A different carrier at a similar time is another product.
    """
    if len(old) != len(new):
        return None
    shared, gap_total = 0, 0
    for a, b in zip(old, new, strict=True):
        shares = _shared_numbers(a, b)
        gap = _gap(a[0].clock, b[0].clock)
        if not _same_route(a, b):
            return None
        near = gap is not None and gap <= CLOSE_DEPARTURE_MINUTES and _same_carrier(a[0], b[0])
        if not shares and not near:
            return None
        shared += shares
        gap_total += gap or 0
    return shared, gap_total


def _path(segments: tuple[_Segment, ...]) -> Optional[list[str]]:
    places = [segments[0].origin, *(s.destination for s in segments)]
    owned = [place for place in places if place]
    if not all(s.origin and s.destination for s in segments) or len(owned) != len(places):
        return None
    return owned


def _numbers(segments: tuple[_Segment, ...]) -> Optional[list[str]]:
    numbers = [s.flight_number for s in segments if s.flight_number]
    return numbers if len(numbers) == len(segments) else None


def _differences(
    old: tuple, new: tuple, old_legs: Sequence[Mapping], new_legs: Sequence[Mapping]
) -> list[dict[str, object]]:
    """Provable differences per journey. A None side is unknown, never a guess."""
    rows: list[dict[str, object]] = []
    for index, (a, b) in enumerate(zip(old, new, strict=True)):
        pairs = {
            "flight_numbers": (_numbers(a), _numbers(b)),
            "route": (_path(a), _path(b)),
            "stops": (len(a) - 1, len(b) - 1),
            "departure": (a[0].clock, b[0].clock),
            "departure_date": (a[0].day, b[0].day),
            "connection_departures": (
                [x.clock for x in a[1:]] if len(a) > 1 else None,
                [x.clock for x in b[1:]],
            ),
            "arrival": (
                normalize_clock(_text(old_legs[index].get("arrival"))),
                normalize_clock(_text(new_legs[index].get("arrival"))),
            ),
        }
        for field, (before, after) in pairs.items():
            if before is not None and before != after:
                rows.append(
                    {"journey": index, "field": field, "previous": before, "current": after}
                )
    return rows


def _place(row: Mapping[str, Any], key: str, role: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{role} is missing {key} (an IATA code)")
    return value


def _whole(query: Mapping[str, Any], key: str) -> int:
    value = query[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"query.{key} must be a whole number")
    return value


def _list_field(query: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = query[key]
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Sequence) and all(isinstance(item, str) for item in value):
        return tuple(value)
    kind = "alliance names" if "alliance" in key else "IATA codes"
    raise ValueError(f"query.{key} must be a list of {kind} or a string")


def _trip_from_query(query: Mapping[str, Any]) -> Trip:
    kind = query.get("trip", "one-way")
    for key in (*_SHOP_KEYS, "max_stops"):
        if query.get(key) is None:
            raise ValueError(f"query.{key} is required; it is never guessed")
    if not isinstance(query["cabin"], str):
        raise ValueError("query.cabin must be a string")
    shop: dict[str, Any] = {"adults": _whole(query, "adults"), "cabin": query["cabin"]}
    for key in ("children", "infants_in_seat", "infants_on_lap", "bags", "carry_on"):
        if query.get(key) is not None:
            shop[key] = _whole(query, key)
    for key, parse in (
        ("airlines", parse_airline_codes),
        ("exclude_airlines", parse_airline_codes),
        ("alliances", parse_alliances),
        ("exclude_alliances", parse_alliances),
    ):
        if query.get(key):
            names = _list_field(query, key)
            shop[key] = parse(",".join(names)) if isinstance(query[key], str) else names
    stops = query["max_stops"]

    def day(value: object, role: str) -> date:
        try:
            return date.fromisoformat(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raise ValueError(f"{role} must be an ISO date") from None

    if kind == "multi":
        rows = query.get("legs")
        if not isinstance(rows, Sequence) or isinstance(rows, str):
            raise ValueError("query.legs is required for a multi-city offer")
        built: list[FlightLeg] = []
        for index, raw in enumerate(rows):
            role = f"query.legs[{index}]"
            row = _mapping(raw, role=role)
            built.append(
                FlightLeg(
                    _place(row, "origin", role),
                    _place(row, "destination", role),
                    day(row.get("departure_date"), f"{role}.departure_date"),
                    row.get("max_stops", stops),
                )
            )
        return MultiCity(legs=tuple(built), **shop)
    head = {
        "origin": _place(query, "origin", "query"),
        "destination": _place(query, "destination", "query"),
        "departure_date": day(query.get("departure_date"), "query.departure_date"),
        "max_stops": stops,
    }
    if kind == "rt":
        return RoundTrip(
            **head, return_date=day(query.get("return_date"), "query.return_date"), **shop
        )
    if kind == "one-way":
        sent = _mapping(query.get("google_filters") or {}, role="query.google_filters")
        echo = {key: True for key in _ECHO_ONLY if sent.get(key) is True}
        if any(not isinstance(sent.get(key, False), bool) for key in _ECHO_ONLY):
            raise ValueError("query.google_filters options must be true or false")
        return FlightQuery(**head, **shop, provider=ProviderShop(**echo) if echo else None)
    raise ValueError(f"query.trip must be one-way, rt, or multi, not {kind!r}")


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _unwrap(offer: Mapping[str, Any]) -> Mapping[str, Any]:
    if "offer" not in offer:
        return offer
    return _mapping(offer["offer"], role="offer.offer")


def _departed(day: date, clock: Optional[str], origin: str, now: datetime) -> bool:
    """True when the journey has left. Uses the origin's owned timezone when it has one.

    An ambiguous civil time has left only when every fold has. One fold still
    ahead, or a wall time that does not exist, is not proof that it has left.
    With no clock, the day has left only once it is over at the origin.
    """
    minutes = _clock_minutes(clock)
    geo = airport_geo(origin)
    if geo is None:
        return day < now.astimezone().date()
    if minutes is not None:
        civil = datetime.combine(day, time(minutes // 60, minutes % 60))
        instants = zone_instants(civil, geo[0])
        if instants:
            return all(instant <= now for instant in instants)
    return day < now.astimezone(ZoneInfo(geo[0])).date()


def _same_query_identity(left: Trip, right: Trip) -> bool:
    """Compare only the route and departure dates that define itinerary identity."""
    return len(left.legs) == len(right.legs) and all(
        (a.origin, a.destination, a.departure_date) == (b.origin, b.destination, b.departure_date)
        for a, b in zip(left.legs, right.legs, strict=True)
    )


def _bind_query_to_offer(trip: Trip, journeys: tuple[tuple[_Segment, ...], ...]) -> None:
    """A supplied query must describe this offer's route and every known departure date."""
    if len(journeys) != len(trip.legs):
        raise ValueError("query trip and offer journey counts differ")
    for index, (leg, journey) in enumerate(zip(trip.legs, journeys, strict=True)):
        if not journey:
            raise ValueError(f"query leg {index} cannot be bound to an empty offer journey")
        first, last = journey[0], journey[-1]
        if first.origin and first.origin.upper() != leg.origin:
            raise ValueError(f"query leg {index} origin does not match the offer itinerary")
        if last.destination and last.destination.upper() != leg.destination:
            raise ValueError(f"query leg {index} destination does not match the offer itinerary")
        if first.day and first.day != leg.departure_date.isoformat():
            raise ValueError(f"query leg {index} departure_date does not match the offer itinerary")


@dataclass(frozen=True)
class _Prepared:
    offer: Mapping[str, Any]
    evidence: Mapping[str, Any]
    trip: Trip
    price: float
    currency: str
    old: tuple
    basis: str
    missing: list[str]
    source: str
    reference: Mapping[str, Any]
    price_cap: Optional[int]
    query: Mapping[str, Any]


def _missing_identity(
    old: tuple, loose: bool, legs: Sequence[Mapping[str, Any]], stops_count: object = None
) -> tuple[str, list[str]]:
    """(basis, missing) where missing is empty when the identity is complete for that basis."""
    strict = [
        f"journey {j} segment {k}: {label}"
        for j, journey in enumerate(old)
        for k, seg in enumerate(journey)
        for field, label in (
            ("flight_number", "flight number"),
            ("clock", "departure clock"),
            ("origin", "origin"),
            ("destination", "destination"),
        )
        if getattr(seg, field) is None
    ]
    if not strict:
        return "flight_numbers", []
    if not loose:
        return "flight_numbers", strict
    weak = [
        f"journey {j} segment {k}: {label}"
        for j, journey in enumerate(old)
        for k, seg in enumerate(journey)
        for label, absent in (
            ("departure clock", seg.clock is None),
            ("carrier or airline", not (seg.carrier or seg.airline)),
        )
        if absent
    ]
    for j, leg in enumerate(legs):
        # A leg without segments collapses to one pseudo-segment; only a leg known to be
        # nonstop may be compared that way, a connecting one needs its segments.
        stops = parse_stops_count(_text(leg.get("stops")))
        if stops is None and len(legs) == 1 and not isinstance(stops_count, bool):
            # Real output leaves leg-level stops unset; the offer's own count is the same fact.
            stops = stops_count if isinstance(stops_count, int) else None
        if not leg.get("segments") and stops != 0:
            weak.append(f"journey {j}: segments (stop count unknown or connecting)")
    return "carrier_times", weak


def _prepare(
    offer: Mapping[str, Any],
    query: Optional[Mapping[str, Any]],
    currency: Optional[str],
    now: datetime,
    ledger_offer: Optional[Callable[[str, float, str], Optional[Mapping[str, Any]]]],
    loose: bool,
) -> _Prepared:
    row = _mapping(offer, role="offer")
    if query is None and isinstance(row.get("query"), Mapping):
        query = row["query"]
    offer = _unwrap(row)
    evidence = _mapping(offer.get("evidence") or {}, role="offer.evidence")
    if evidence.get("source", "google_flights") != "google_flights":
        raise ValueError("recheck_offer only re-checks Google Flights offers")
    query = _mapping(query if query is not None else evidence.get("query"), role="query")
    price = offer.get("price")
    if isinstance(price, bool) or not isinstance(price, (int, float)) or price <= 0:
        raise ValueError("offer.price must be a positive number")
    carried = offer.get("currency") or evidence.get("currency")
    for named in (carried, currency):
        if named is not None and not isinstance(named, str):
            raise ValueError("currency must be an ISO 4217 code such as USD")
    if carried is None and currency is None:
        raise ValueError("currency is required: the offer carries none and none is guessed")
    own = normalize_currency(carried or currency)  # type: ignore[arg-type]
    if currency is not None and normalize_currency(currency) != own:
        raise ValueError(
            f"currency {normalize_currency(currency)} differs from the offer's own {own}; "
            "viajante does not convert, so re-check in the offer's currency"
        )

    trip = _trip_from_query(query)
    old = _journeys(offer)
    if len(old) != len(trip.legs):
        raise ValueError(
            f"offer carries {len(old)} journey(s) but its query needs {len(trip.legs)}; "
            "an incomplete itinerary cannot be re-checked"
        )

    evidence_query = evidence.get("query")
    if isinstance(evidence_query, Mapping):
        owned_trip = _trip_from_query(evidence_query)
        if not _same_query_identity(trip, owned_trip):
            raise ValueError("query route and departure dates differ from the offer's owned query")
    _bind_query_to_offer(trip, old)

    cap = _whole(query, "price_cap") if query.get("price_cap") is not None else None
    if cap is not None and cap <= 0:
        raise ValueError("query.price_cap must be positive")
    for leg, journey in zip(trip.legs, old, strict=True):
        if _departed(leg.departure_date, journey[0].clock, leg.origin, now):
            raise ValueError(
                f"departure is in the past: {leg.departure_date.isoformat()} {journey[0].clock}"
            )
    basis, missing = _missing_identity(old, loose, offer["legs"], offer.get("stops_count"))
    evidence_id = evidence.get("evidence_id")
    recorded = (
        ledger_offer(evidence_id, float(price), own)
        if isinstance(evidence_id, str) and ledger_offer is not None
        else None
    )
    owned = recorded is not None and _journeys(recorded) == old
    return _Prepared(
        offer=offer,
        evidence=evidence,
        trip=trip,
        price=float(price),
        currency=own,
        old=old,
        basis=basis,
        missing=missing,
        source="search_evidence" if owned else "caller_supplied",
        reference=recorded if owned else offer,  # type: ignore[arg-type]
        price_cap=cap,
        query=query,
    )


def _violations(
    fresh: Mapping[str, Any],
    journeys: tuple,
    trip: Trip,
    price_cap: Optional[int],
    codes: Optional[tuple[str, ...]],
) -> list[str]:
    """Replayed filters the fresh offer provably no longer satisfies. Unknown is not a breach."""
    found: list[str] = []
    if price_cap is not None and fresh["price"] > price_cap:
        found.append("price_cap")
    for leg, journey, row in zip(trip.legs, journeys, fresh["legs"], strict=True):
        if row.get("segments") and len(journey) - 1 > leg.max_stops:
            found.append("max_stops")
            break
    # The search's own rule: any carrier on the card, codeshares included, may satisfy
    # an allow list.
    card = RawFlightCard(
        airline=fresh.get("airline"),
        departure=None,
        arrival=None,
        duration=None,
        stops=None,
        price=None,
        airline_codes=codes
        or tuple(s.carrier for journey in journeys for s in journey if s.carrier),
    )
    allowed = local_airlines(trip)
    barred = trip.exclude_airlines
    # Without codes a name miss proves nothing: the alias table is partial.
    if (
        allowed
        and card.airline_codes
        and not _passes_airline_filters(card, airlines=allowed, exclude_airlines=None)
    ):
        found.append("airlines")
    if barred and any(_airline_filter_hit(card, token) for token in barred):
        found.append("exclude_airlines")
    return found


def _named(query: Mapping[str, Any], names: tuple[str, ...]) -> list[str]:
    return [key for key in names if query.get(key) not in (None, [], ())]


def _candidate(fresh: Mapping[str, Any], currency: str, journeys: tuple, **extra: object) -> dict:
    return {
        "price": fresh["price"],
        "currency": currency,
        "journeys": [
            {
                "departure": row.get("departure"),
                "arrival": row.get("arrival"),
                "flight_numbers": _numbers(journey),
            }
            for row, journey in zip(fresh["legs"], journeys, strict=True)
        ],
        **extra,
    }


def recheck_offer(
    offer: Mapping[str, Any],
    *,
    query: Optional[Mapping[str, Any]] = None,
    currency: Optional[str] = None,
    country: Optional[str] = None,
    fetch: Optional[str] = None,
    proxy: Optional[str] = None,
    allow_loose_match: bool = False,
    allow_substitute: bool = False,
    search: Optional[Callable[..., SearchReport]] = None,
    now: Optional[datetime] = None,
    ledger_offer: Optional[Callable[[str, float, str], Optional[Mapping[str, Any]]]] = None,
) -> dict[str, object]:
    """Run one fresh Google Flights search and match ``offer`` by itinerary identity.

    ``offer`` is an offer from an earlier result (or a ``{query, offer}`` row), or enough
    of one: ``price`` and ``legs[].segments[]`` with flight numbers, airports and departure
    clocks. Anything less is ``incomplete_identity`` and no search is sent, unless
    ``allow_loose_match`` accepts the weaker carrier plus departure-time identity (labelled
    ``loose_match``). More than one identical fresh offer is ``multiple_matches``. A close
    alternative is only ``substituted`` when ``allow_substitute`` is set; otherwise it is
    listed as ``closest_candidate`` on a ``not_found``. ``query`` defaults to the offer's own
    evidence query and is replayed (cabin, stops, bags, airline and alliance filters); a
    ``price_cap`` in it is not sent but reported as ``filter_violations`` when the fresh
    offer breaks it. ``currency`` is the offer's own: an offer that carries none needs it
    named, and a different one is refused (viajante does not convert).
    ``ledger_offer(evidence_id, price, currency)`` returns the offer a search in this process
    returned under that id; only when its itinerary also matches the caller's is ``previous``
    ``search_evidence``, otherwise ``caller_supplied``.
    """
    try:
        prep = _prepare(
            offer,
            query,
            currency,
            now or datetime.now(timezone.utc),
            ledger_offer,
            allow_loose_match,
        )
    except (KeyError, TypeError, AttributeError):
        raise ValueError("offer or query has a malformed field; check its types") from None
    trip, old, price, own, basis = prep.trip, prep.old, prep.price, prep.currency, prep.basis
    segments = [s for journey in old for s in journey]
    loose = basis == "carrier_times"
    notes: list[str] = []
    provider = getattr(trip, "provider", None)
    echo_only = dict(provider.to_dict()) if provider else {}
    out: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "checked_at": None,
        "check_completed": True,
        "match_basis": basis,
        "loose_match": loose,
        "previous": {
            "price": price,
            "currency": own,
            "source": prep.source,
            "itinerary": [[_segment_json(s) for s in journey] for journey in old],
        },
        "query": dict(trip.to_dict()),
        "filters_replayed": _named(
            prep.query,
            (
                "cabin",
                "max_stops",
                "bags",
                "carry_on",
                "airlines",
                "exclude_airlines",
                "alliances",
                "exclude_alliances",
            ),
        )
        + list(echo_only),
        "filters_checked": _named(
            prep.query, ("price_cap", "max_stops", "airlines", "exclude_airlines")
        ),
        "fetch_backend": None,
        "caveat": CAVEAT,
        "notes": notes,
    }
    if prep.missing:
        out.update(
            outcome="incomplete_identity",
            check_completed=False,
            current=None,
            reason="incomplete_identity",
            missing=prep.missing,
            match_basis=None,
            loose_match=False,
        )
        notes.append(
            "The offer does not carry a complete segment identity, so no search was sent and "
            "nothing was compared."
            + (
                ""
                if allow_loose_match
                else " Set allow_loose_match to match by carrier and departure times, "
                "which is a weaker identity."
            )
        )
        return out
    if loose:
        notes.append(
            "Loose match: flight numbers or airports are absent from the offer, so it was "
            "matched by carrier and scheduled departure times, which is a weaker identity."
        )
    if country is None:
        notes.append(
            "No Google country (gl) was applied: offer evidence does not record the original "
            "search's country. Name country if the original search used one."
        )
    if len(trip.legs) > 1:
        notes.append(
            "Each fresh outbound carries the one return that is unique at its cheapest "
            "package price. An original return that is still buyable but not that one can "
            "read as a different itinerary; confirm multi-journey trips on the provider's page."
        )

    packaged = len(trip.legs) > 1
    fetch_mode = fetch
    if fetch_mode is None:
        backend = prep.evidence.get("fetch_backend")
        fetch_mode = (
            backend if backend == "sweep" or (backend == "detail" and not packaged) else "auto"
        )
    with every_package():
        report = (search or search_flights)(
            [trip],
            top=PACKAGED_TOP if packaged else ONE_WAY_TOP,
            fetch=fetch_mode,
            sort="fare",
            currency=own,
            country=country,
            proxy=proxy,
            **echo_only,
        )
    out["checked_at"] = _stamp(report.searched_at)
    out["fetch_backend"] = report.fetch_backend
    result = report.queries[0]

    if isinstance(result, QueryFailure):
        error = result.error
        if error.message.startswith(NOT_SENT):
            out["checked_at"] = None
        if error.code == SearchErrorCode.NO_RESULTS:
            return _not_found(out, "provider_empty")
        return _search_failed(out, error)

    fresh: list[Mapping[str, Any]] = [item.to_dict(report.currency) for item in result.offers]
    codes = {
        id(item): offer.airline_codes for item, offer in zip(fresh, result.offers, strict=True)
    }

    def broken(item: Mapping[str, Any], journeys: tuple) -> list[str]:
        return _violations(item, journeys, trip, prep.price_cap, codes[id(item)])

    complete = []
    for item in fresh:
        if len(item["legs"]) != len(old):
            continue
        journeys = _journeys(item)
        _, missing = _missing_identity(
            journeys, basis == "carrier_times", item["legs"], item.get("stops_count")
        )
        # Loose matching may use a known nonstop's carrier and clock, but must
        # not erase airport evidence that the original segments carried.
        airports_missing = any(s.origin or s.destination for leg in old for s in leg) and any(
            not s.origin or not s.destination for leg in journeys for s in leg
        )
        numbers_missing = any(
            a.flight_number and not b.flight_number
            for previous, current in zip(old, journeys, strict=True)
            if len(previous) == len(current)
            for a, b in zip(previous, current, strict=True)
        )
        if not missing and not airports_missing and not numbers_missing:
            complete.append((item, journeys))
    # An uncapped package list is shorter than its count only where duplicates were dropped.
    if not packaged and result.eligible_count > len(result.offers):
        out["offers_truncated"] = True
        notes.append(
            f"Only the {len(result.offers)} cheapest of {result.eligible_count} eligible "
            "offers were compared."
        )
    out["offers_compared"] = len(complete)

    identical = [(d, j) for d, j in complete if _identical(old, j, basis)]
    if len(identical) > 1:
        identical.sort(key=lambda pair: pair[0]["price"])
        out.update(
            outcome="multiple_matches",
            current=None,
            reason="ambiguous_identity",
            candidates=[
                _candidate(d, report.currency, j, filter_violations=broken(d, j))
                for d, j in identical
            ],
        )
        notes.append(
            f"{len(identical)} fresh offers matched the itinerary. No offer was picked, so "
            "no price verdict is given; compare the candidates on the provider's page."
        )
        return out
    if identical:
        if any(s.day is None for s in segments):
            notes.append(
                "Segment departure dates were unavailable; the query date and departure "
                "clocks were compared."
            )
        found, journeys = identical[0]
        out["filter_violations"] = broken(found, journeys)
        return _found(out, found, report.currency, price, "identical")

    # A page that failed may have held the original, so its absence proves nothing.
    failures = [e for e in result.page_errors if e.code != SearchErrorCode.NO_RESULTS]
    if failures:
        worst = min(failures, key=lambda e: _FAILURE_PRIORITY.index(_failure_status(e.to_dict())))
        return _search_failed(out, worst)

    incomplete = len(fresh) - len(complete)
    if incomplete:
        return _check_failed(
            out,
            "incomplete_offers",
            {
                "code": "incomplete_offers",
                "message": (
                    f"{incomplete} fresh offer(s) came back without complete journey or segment "
                    "identity, so the original itinerary cannot be ruled out."
                ),
            },
        )

    scored = [(score, d, j) for d, j in complete if (score := _closeness(old, j)) is not None]
    close = [
        (score, d, j, differences)
        for score, d, j in scored
        if (differences := _differences(old, j, prep.reference["legs"], d["legs"]))
    ]
    if close:
        close.sort(key=lambda row: (-row[0][0], row[0][1], row[1]["price"]))
        _, found, journeys, differences = close[0]
        violations = broken(found, journeys)
        if allow_substitute:
            out["differences"] = differences
            out["filter_violations"] = violations
            return _found(out, found, report.currency, price, "substituted")
        out["closest_candidate"] = _candidate(
            found,
            report.currency,
            journeys,
            differences=differences,
            filter_violations=violations,
        )
        notes.append(
            "The closest candidate is listed for information only; it is a different "
            "itinerary. Set allow_substitute to have it reported as a substitution."
        )

    if result.raw_count > 0 and result.eligible_count == 0:
        notes.append("Google returned offers, but none passed the query's own constraints.")
        return _not_found(out, "filtered")
    return _not_found(out, "provider_empty" if result.raw_count == 0 else "not_among_offers")


def _segment_json(segment: _Segment) -> dict[str, object]:
    return {
        "flight_number": segment.flight_number,
        "carrier": segment.carrier,
        "airline": segment.airline,
        "origin": segment.origin,
        "destination": segment.destination,
        "departure": segment.clock,
        "departure_date": segment.day,
    }


def _found(
    out: dict[str, object],
    offer: Mapping[str, Any],
    currency: str,
    previous_price: float,
    kind: str,
) -> dict[str, object]:
    out["current"] = {"price": offer["price"], "currency": currency, "offer": dict(offer)}
    if kind == "substituted":
        out["outcome"] = "substituted"
    elif offer["price"] == previous_price:
        out["outcome"] = "same_price"
    else:
        out["outcome"] = "price_changed"
    return out


def _not_found(out: dict[str, object], reason: str) -> dict[str, object]:
    out.update(outcome="not_found", current=None, reason=reason)
    return out


def _search_failed(out: dict[str, object], error: SearchError) -> dict[str, object]:
    reason = "rate_limited" if error.rate_limited else error.code.value
    return _check_failed(out, reason, dict(error.to_dict()))


def _check_failed(
    out: dict[str, object], reason: str, error: Mapping[str, object]
) -> dict[str, object]:
    out.update(
        outcome="check_failed",
        check_completed=False,
        current=None,
        reason=reason,
        error=dict(error),
    )
    out["notes"].append(  # type: ignore[attr-defined]
        "The check could not be completed. This says nothing about whether the offer still exists."
    )
    return out


def format_recheck(result: Mapping[str, Any]) -> str:
    """Human summary for the CLI. Amounts are only printed beside their own currency."""
    previous = result["previous"]
    basis = "loose carrier_times" if result.get("loose_match") else result["match_basis"]
    when = f"checked {result['checked_at']}, {basis}" if result["checked_at"] else "no search sent"
    lines = [f"{result['outcome']}  ({when})"]
    lines.append(f"  previous {format_amount(previous['price'])} {previous['currency']}")
    current = result.get("current")
    if current:
        lines.append(f"  current  {format_amount(current['price'])} {current['currency']}")
    if result.get("reason"):
        lines.append(f"  reason   {result['reason']}")
    if result.get("error"):
        lines.append(f"  error    {result['error']['message']}")
    for text in result.get("missing", ()):
        lines.append(f"  missing  {text}")
    for row in result.get("differences", ()):
        lines.append(
            f"  differs  journey {row['journey']} {row['field']}: "
            f"{row['previous']} -> {row['current']}"
        )
    if result.get("filter_violations"):
        lines.append(f"  breaks   {', '.join(result['filter_violations'])}")
    shown = [("match", row) for row in result.get("candidates", ())]
    if result.get("closest_candidate"):
        shown.append(("closest", result["closest_candidate"]))
    for label, row in shown:
        times = "; ".join(
            f"{'+'.join(j['flight_numbers'] or ['?'])} {j['departure']}->{j['arrival']}"
            for j in row["journeys"]
        )
        lines.append(f"  {label:<8} {format_amount(row['price'])} {row['currency']}  {times}")
    lines.extend(f"  note     {note}" for note in result["notes"])
    lines.append(f"  {result['caveat']}")
    return "\n".join(lines)


def _load(path: str, role: str) -> Any:
    try:
        text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ValueError(f"{role} not found: {path}") from None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"{role} is not valid JSON (line {exc.lineno}, column {exc.colno})"
        ) from None


def run_recheck_cli(args: argparse.Namespace) -> int:
    """0: check completed (any outcome). 1: bad input. 2: check could not be completed."""
    try:
        offer = _mapping(_load(args.offer, "offer file"), role="offer file")
        query = _mapping(_load(args.query, "query file"), role="query file") if args.query else None
        result = recheck_offer(
            offer,
            query=query,
            currency=args.currency,
            country=args.country,
            fetch=args.fetch,
            proxy=args.proxy,
            allow_loose_match=args.allow_loose_match,
            allow_substitute=args.allow_substitute,
        )
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(format_recheck(result))
    if args.save:
        write_json_atomic(result, Path(args.save))
        print(f"\nSaved {args.save}")
    return 0 if result["check_completed"] else 2
