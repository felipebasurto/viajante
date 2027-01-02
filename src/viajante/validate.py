"""Deterministic validation of selected, owned flight offers."""

from __future__ import annotations

import math
from datetime import date, datetime, timezone
from typing import Mapping, Optional, Sequence

from viajante.flight_filters import _overnight_from_owned_clocks, parse_named_clock
from viajante.models import ConstraintCheck, ItineraryValidationReport, normalize_currency
from viajante.models_common import format_amount
from viajante.models_common import require_mapping as _mapping
from viajante.parsers import clock_minutes as _clock_minutes
from viajante.parsers import parse_stops_count
from viajante.temporal import local_instant, segment_instant

_SUPPORTED_CONSTRAINTS = {
    "arrival_deadline",
    "chronological",
    "arrive_before",
    "bags",
    "carry_on",
    "claimed_fare_total",
    "depart_after",
    "max_layover",
    "max_segments",
    "max_stay_days",
    "max_stops",
    "min_layover",
    "min_stay_days",
    "min_stay_hours",
    "minimum_savings",
    "no_airport_changes",
    "no_consecutive_same_operator",
    "no_overnight",
    "relaxations",
    "require_reproducible",
    "required_leg_count",
    "travel_end",
    "travel_start",
}


def _items(value: object, *, role: str) -> tuple[object, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ValueError(f"{role} must be an array")
    return tuple(value)


def _number(value: object, *, role: str, minimum: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{role} must be a number, got {value!r}")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{role} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{role} must be a finite number")
    if number < minimum:
        raise ValueError(f"{role} must be at least {minimum:g}, got {number:g}")
    return number


def _integer(value: object, *, role: str, minimum: int = 0) -> int:
    number = _number(value, role=role, minimum=float(minimum))
    if not number.is_integer():
        raise ValueError(f"{role} must be an integer, got {number:g}")
    return int(number)


def _boolean(value: object, *, role: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{role} must be true or false")
    return value


def _iso_date(value: object, *, role: str) -> date:
    if not isinstance(value, str):
        raise ValueError(f"{role} must be an ISO date")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{role} must be an ISO date") from exc


def _clock(value: object, *, role: str) -> int:
    # The grammar the search accepts for --depart-after / --arrive-before: 3pm, 3:30 pm, 15:30.
    if not isinstance(value, str):
        raise ValueError(f"{role} must look like HH:MM")
    minutes = parse_named_clock(value, role=role)
    if minutes is None:
        raise ValueError(f"{role} must look like HH:MM")
    return minutes


def _status(
    constraint: str,
    status: str,
    detail: str,
) -> ConstraintCheck:
    return ConstraintCheck(constraint=constraint, status=status, detail=detail)  # type: ignore[arg-type]


def _settled(constraint: str, unproven: Optional[str], passed: str) -> ConstraintCheck:
    """Every check scans on past a gap: a proven failure outranks unknown evidence."""
    if unproven:
        return _status(constraint, "unknown", unproven)
    return _status(constraint, "pass", passed)


def _query_without_url(query: Mapping[str, object]) -> dict[str, object]:
    return {key: value for key, value in query.items() if key != "google_flights_url"}


def _selected_rows(
    legs: Sequence[Mapping[str, object]],
) -> tuple[tuple[Mapping[str, object], Mapping[str, object]], ...]:
    selected: list[tuple[Mapping[str, object], Mapping[str, object]]] = []
    for index, raw in enumerate(legs):
        row = _mapping(raw, role=f"legs[{index}]")
        if row.get("status") != "ok":
            continue
        query = _mapping(row.get("query"), role=f"legs[{index}].query")
        offer = _mapping(row.get("offer"), role=f"legs[{index}].offer")
        selected.append((query, offer))
    return tuple(selected)


def _journey_legs(offer: Mapping[str, object]) -> Optional[tuple[Mapping[str, object], ...]]:
    value = offer.get("legs")
    if value is None:
        return None
    return tuple(_mapping(item, role="offer.legs[]") for item in _items(value, role="offer.legs"))


def _segments(offer: Mapping[str, object]) -> Optional[tuple[Mapping[str, object], ...]]:
    journey_legs = _journey_legs(offer)
    if not journey_legs:
        return None
    segments: list[Mapping[str, object]] = []
    for journey in journey_legs:
        value = journey.get("segments")
        if value is None:
            return None
        rows = tuple(
            _mapping(item, role="offer.legs[].segments[]")
            for item in _items(value, role="offer.legs[].segments")
        )
        if not rows:
            return None
        segments.extend(rows)
    return tuple(segments)


def _query_legs(query: Mapping[str, object]) -> Optional[tuple[Mapping[str, object], ...]]:
    kind = query.get("trip", "one-way")
    if kind == "multi":
        value = query.get("legs")
        if value is None:
            return None
        return tuple(
            _mapping(item, role="query.legs[]") for item in _items(value, role="query.legs")
        )
    if kind == "rt":
        return query, {
            "origin": query.get("destination"),
            "destination": query.get("origin"),
            "departure_date": query.get("return_date"),
        }
    return (query,) if kind == "one-way" else None


def _complete_journeys(query: Mapping[str, object], offer: Mapping[str, object]) -> bool:
    expected = _query_legs(query)
    observed = _journey_legs(offer)
    return bool(expected and observed and len(expected) == len(observed))


def _query_dates(
    selected: Sequence[tuple[Mapping[str, object], Mapping[str, object]]],
) -> Optional[tuple[date, ...]]:
    dates: list[date] = []
    for query, _offer in selected:
        journeys = _query_legs(query)
        if not journeys:
            return None
        for journey in journeys:
            value = journey.get("departure_date")
            if not isinstance(value, str):
                return None
            try:
                dates.append(date.fromisoformat(value))
            except ValueError:
                return None
    return tuple(dates)


def _nothing_selected(constraint: str) -> ConstraintCheck:
    return _status(constraint, "unknown", "no owned offers selected")


def _evidence_check(legs: Sequence[Mapping[str, object]]) -> ConstraintCheck:
    if not legs:
        return _nothing_selected("evidence")
    if any(row.get("status") != "ok" for row in legs):
        bad = ", ".join(
            f"legs[{index}] status {row.get('status')!r}"
            for index, row in enumerate(legs)
            if row.get("status") != "ok"
        )
        return _status(
            "evidence",
            "fail",
            f"an error or missing result was selected ({bad}); "
            "select offers from results with status 'ok'",
        )
    evidence = []
    for index, row in enumerate(legs):
        offer = _mapping(row.get("offer"), role=f"legs[{index}].offer")
        value = offer.get("evidence")
        if value is None:
            return _status("evidence", "unknown", "one or more offers lack provenance")
        evidence.append(_mapping(value, role=f"legs[{index}].offer.evidence"))
    ids: list[str] = []
    missing = False
    for item in evidence:
        evidence_id = item.get("evidence_id")
        if not isinstance(evidence_id, str) or not evidence_id.strip():
            missing = True
            continue
        ids.append(evidence_id)
    if len(set(ids)) != len(ids):
        return _status("evidence", "fail", "the same owned offer was selected more than once")
    if missing:
        return _status("evidence", "unknown", "one or more offers lack provenance")
    return _status("evidence", "pass", "every selected offer has distinct owned provenance")


def _query_binding_check(
    selected: Sequence[tuple[Mapping[str, object], Mapping[str, object]]],
) -> ConstraintCheck:
    if not selected:
        return _nothing_selected("query_binding")
    for query, offer in selected:
        evidence_value = offer.get("evidence")
        if evidence_value is None:
            return _status("query_binding", "unknown", "offer provenance is missing")
        evidence = _mapping(evidence_value, role="offer.evidence")
        evidence_query = evidence.get("query")
        if evidence_query is None:
            return _status("query_binding", "unknown", "evidence query is missing")
        if _query_without_url(query) != _query_without_url(
            _mapping(evidence_query, role="offer.evidence.query")
        ):
            return _status("query_binding", "fail", "an offer was moved to a different query")
    return _status("query_binding", "pass", "every offer matches its evidence query")


def _endpoint(query: Mapping[str, object], *, end: bool) -> object:
    """Airport where this query starts, or where the traveller is when it ends.

    A round trip ends at its origin: the return leg lands there. One-way and
    multi-city end at the last leg's destination.
    """
    legs = _query_legs(query)
    if not legs:
        return None
    leg = legs[-1] if end else legs[0]
    return leg.get("destination" if end else "origin")


def _route_check(
    selected: Sequence[tuple[Mapping[str, object], Mapping[str, object]]],
) -> ConstraintCheck:
    if not selected:
        return _nothing_selected("route_continuity")
    for (left, _), (right, _) in zip(selected, selected[1:], strict=False):
        destination = _endpoint(left, end=True)
        origin = _endpoint(right, end=False)
        if not isinstance(destination, str) or not isinstance(origin, str):
            return _status("route_continuity", "unknown", "query endpoints are missing")
        if destination != origin:
            return _status(
                "route_continuity",
                "fail",
                f"{destination} does not connect to {origin}",
            )
    return _status("route_continuity", "pass", "selected query endpoints connect")


def _currency_and_totals(
    selected: Sequence[tuple[Mapping[str, object], Mapping[str, object]]],
    currency: Optional[str],
) -> tuple[Optional[str], Optional[float], Optional[float], ConstraintCheck]:
    named = normalize_currency(currency) if currency else None
    currencies: list[str] = []
    prices: list[float] = []
    ranked: list[float] = []
    unproven: Optional[str] = None
    for _query, offer in selected:
        evidence_value = offer.get("evidence")
        evidence_currency = None
        if evidence_value is not None:
            evidence = _mapping(evidence_value, role="offer.evidence")
            source_currency = evidence.get("currency")
            if source_currency is not None:
                if not isinstance(source_currency, str):
                    raise ValueError("offer.evidence.currency must be a currency code")
                evidence_currency = normalize_currency(source_currency)
        explicit_currency = offer.get("currency")
        if explicit_currency is not None and not isinstance(explicit_currency, str):
            raise ValueError("offer currency must be a currency code")
        if (
            explicit_currency is not None
            and evidence_currency is not None
            and normalize_currency(explicit_currency) != evidence_currency
        ):
            return (
                None,
                None,
                None,
                _status("currency", "fail", "offer currency differs from its evidence"),
            )
        value = explicit_currency or evidence_currency or named
        if not isinstance(value, str):
            unproven = unproven or "an offer currency is missing"
            continue
        currencies.append(normalize_currency(value))
        price = offer.get("price")
        if (
            isinstance(price, bool)
            or not isinstance(price, (int, float))
            or not math.isfinite(price)
            or price <= 0
        ):
            unproven = unproven or "an owned positive fare is missing"
            continue
        prices.append(float(price))
        buffer = offer.get("baggage_buffer", 0)
        if (
            isinstance(buffer, bool)
            or not isinstance(buffer, (int, float))
            or not math.isfinite(buffer)
            or buffer < 0
        ):
            raise ValueError("offer baggage_buffer must be a non-negative number")
        ranked.append(float(price) + float(buffer))
    unique = set(currencies)
    if len(unique) > 1 or (named and unique and unique != {named}):
        return (
            None,
            None,
            None,
            _status("currency", "fail", "selected offers use different currencies"),
        )
    if unproven:
        return None, None, None, _status("currency", "unknown", unproven)
    if not selected:
        return named, None, None, _status("currency", "unknown", "no owned offers selected")
    owned = next(iter(unique))
    return (
        owned,
        sum(prices),
        sum(ranked),
        _status("currency", "pass", f"all fares are in {owned}"),
    )


def _segment_metrics(
    selected: Sequence[tuple[Mapping[str, object], Mapping[str, object]]],
) -> tuple[int, Optional[int], Optional[tuple[Mapping[str, object], ...]]]:
    journey_count = 0
    all_segments: list[Mapping[str, object]] = []
    complete = True
    for query, offer in selected:
        journeys = _journey_legs(offer)
        journey_count += len(journeys or ())
        segments = _segments(offer)
        if segments is None or not _complete_journeys(query, offer):
            complete = False
        else:
            all_segments.extend(segments)
    if not complete:
        return journey_count, None, None
    return journey_count, len(all_segments), tuple(all_segments)


def _journey_clock_check(
    constraint: str,
    selected: Sequence[tuple[Mapping[str, object], Mapping[str, object]]],
    *,
    bound: int,
    field: str,
    before: bool,
) -> ConstraintCheck:
    # Same clocks the search keeps: each journey's first departure and last arrival.
    if not selected:
        return _nothing_selected(constraint)
    unproven: Optional[str] = None
    for query, offer in selected:
        if not _complete_journeys(query, offer):
            unproven = unproven or "individual segment clocks are missing"
        for journey in _journey_legs(offer) or ():
            raw = journey.get("segments")
            rows = tuple(
                _mapping(item, role="offer.legs[].segments[]")
                for item in _items(raw if raw is not None else (), role="offer.legs[].segments")
            )
            if not rows:
                unproven = unproven or "individual segment clocks are missing"
                continue
            target = rows[0] if field == "departure" else rows[-1]
            value = target.get(field)
            minutes = _clock_minutes(value if isinstance(value, str) else None)
            if minutes is None:
                unproven = unproven or f"a segment {field} clock is missing"
            elif (before and minutes > bound) or (not before and minutes < bound):
                return _status(constraint, "fail", f"segment {field} {value} violates the bound")
    return _settled(constraint, unproven, "all owned segment clocks satisfy the bound")


def _segment_airport_check(
    segments: Optional[Sequence[Mapping[str, object]]],
) -> ConstraintCheck:
    if not segments:
        return _status("no_airport_changes", "unknown", "segment airports are missing")
    unproven: Optional[str] = None
    for left, right in zip(segments, segments[1:], strict=False):
        destination = left.get("destination")
        origin = right.get("origin")
        if not isinstance(destination, str) or not isinstance(origin, str):
            unproven = "a segment airport is missing"
        elif destination != origin:
            return _status(
                "no_airport_changes",
                "fail",
                f"connection changes airport from {destination} to {origin}",
            )
    return _settled("no_airport_changes", unproven, "owned segment airports connect")


def _operator_check(
    segments: Optional[Sequence[Mapping[str, object]]],
) -> ConstraintCheck:
    if segments is None:
        return _status(
            "no_consecutive_same_operator",
            "unknown",
            "individual segment operators are missing",
        )
    operators: list[Optional[str]] = []
    for segment in segments:
        airline = segment.get("airline")
        known = airline.strip().casefold() if isinstance(airline, str) else ""
        operators.append(known or None)
    for left, right in zip(operators, operators[1:], strict=False):
        if left and left == right:
            return _status(
                "no_consecutive_same_operator",
                "fail",
                "adjacent segments use the same operator",
            )
    return _settled(
        "no_consecutive_same_operator",
        "a segment operator is missing" if None in operators else None,
        "adjacent owned segment operators differ",
    )


def _connection_overnight(
    inbound: Mapping[str, object], outbound: Mapping[str, object], hours: object
) -> Optional[bool]:
    """Whether one connection crosses local midnight: by its dates, else by its layover hours."""
    arrival, departure = inbound.get("arrival"), outbound.get("departure")
    arrival = arrival if isinstance(arrival, str) else None
    departure = departure if isinstance(departure, str) else None
    airport = inbound.get("destination")
    if not isinstance(airport, str) or not airport or airport != outbound.get("origin"):
        return _overnight_from_owned_clocks(arrival, departure, None)
    arr, dep = _clock_minutes(arrival), _clock_minutes(departure)
    arrived, left = inbound.get("arrival_date"), outbound.get("departure_date")
    if arrived is not None and left is not None:
        try:
            days = (_iso_date(left, role="") - _iso_date(arrived, role="")).days
        except ValueError:
            return None
        if days < 0 or (days == 0 and arr is not None and dep is not None and dep < arr):
            return None  # Contradictory evidence proves neither answer.
        return days > 0
    if (
        isinstance(hours, bool)
        or not isinstance(hours, (int, float))
        or not 0 <= hours < math.inf
        or (arr is not None and dep is not None and hours < (dep - arr) / 60 - 1)
    ):
        return _overnight_from_owned_clocks(arrival, departure, None)
    return _overnight_from_owned_clocks(arrival, departure, float(hours))


def _journey_stops(offer: Mapping[str, object], journey: Mapping[str, object], count: int):
    text = journey.get("stops")
    stops = parse_stops_count(text) if isinstance(text, str) else None
    if stops is None and count == 1:
        known = offer.get("stops_count")
        if isinstance(known, int) and not isinstance(known, bool):
            stops = known
    return stops


def _overnight_check(
    selected: Sequence[tuple[Mapping[str, object], Mapping[str, object]]],
) -> ConstraintCheck:
    if not selected:
        return _nothing_selected("no_overnight")
    unproven: Optional[str] = None
    for query, offer in selected:
        journeys = _journey_legs(offer)
        if not journeys:
            unproven = unproven or "individual segment clocks are missing"
            continue
        if not _complete_journeys(query, offer):
            unproven = unproven or "journey evidence is incomplete"
        for journey in journeys:
            raw = journey.get("segments")
            segments = tuple(
                _mapping(item, role="offer.legs[].segments[]")
                for item in _items(raw if raw is not None else (), role="offer.legs[].segments")
            )
            if not segments:
                unproven = unproven or "individual segment clocks are missing"
                continue
            layovers = journey.get("layovers")
            rows = _items(layovers, role="offer.legs[].layovers") if layovers is not None else ()
            gaps = len(segments) - 1
            if (_journey_stops(offer, journey, len(journeys)) or 0) > gaps or len(rows) > gaps:
                unproven = unproven or "a connection's segments are missing"
            for index, (inbound, outbound) in enumerate(zip(segments, segments[1:], strict=False)):
                hours = (
                    _mapping(rows[index], role="offer.legs[].layovers[]").get("hours")
                    if len(rows) == gaps
                    else None
                )
                overnight = _connection_overnight(inbound, outbound, hours)
                if overnight is None:
                    unproven = unproven or "a connection night is not provable"
                if overnight:
                    return _status("no_overnight", "fail", "an owned connection crosses a night")
    return _settled("no_overnight", unproven, "owned connections do not cross a night")


def _layover_check(
    constraint: str,
    selected: Sequence[tuple[Mapping[str, object], Mapping[str, object]]],
    *,
    bound: float,
    maximum: bool,
) -> ConstraintCheck:
    if not selected:
        return _nothing_selected(constraint)
    unproven: Optional[str] = None
    for query, offer in selected:
        if not _complete_journeys(query, offer):
            unproven = unproven or "journey evidence is incomplete"
        journeys = _journey_legs(offer) or ()
        for journey in journeys:
            stops = _journey_stops(offer, journey, len(journeys))
            layovers = journey.get("layovers")
            rows = _items(layovers, role="offer.legs[].layovers") if layovers is not None else ()
            if stops is None:
                unproven = unproven or "a journey stop count is missing"
            elif layovers is None and stops > 0:
                unproven = unproven or "layover evidence is missing"
            elif len(rows) < stops:
                unproven = unproven or "layover evidence is incomplete"
            for raw in rows:
                row = _mapping(raw, role="offer.legs[].layovers[]")
                hours = row.get("hours")
                if (
                    isinstance(hours, bool)
                    or not isinstance(hours, (int, float))
                    or not math.isfinite(hours)
                ):
                    unproven = unproven or "layover hours are missing"
                elif (maximum and hours > bound) or (not maximum and hours < bound):
                    return _status(
                        constraint, "fail", f"layover {float(hours):g}h violates the bound"
                    )
    return _settled(constraint, unproven, "owned layovers satisfy the bound")


def _baggage_check(
    constraint: str,
    selected: Sequence[tuple[Mapping[str, object], Mapping[str, object]]],
    *,
    requested: int,
    field: str,
) -> ConstraintCheck:
    if not selected:
        return _nothing_selected(constraint)
    unproven: Optional[str] = None
    for _query, offer in selected:
        value = offer.get(field)
        if value is None:
            unproven = f"{field} is missing; needs_bag_verify does not prove inclusion"
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"offer {field} must be an integer")
        if value < requested:
            return _status(constraint, "fail", f"owned {field} is below the request")
    return _settled(constraint, unproven, f"owned {field} satisfies the request")


def _temporal_complete(selected, complete):
    if not complete:
        return False
    for query, offer in selected:
        expected = len(query.get("legs", ())) or (2 if query.get("trip") == "rt" else 1)
        if len(_journey_legs(offer) or ()) != expected:
            return False
    return True


def _chronological_check(segments, complete):
    if not complete or not segments:
        return _status("chronological", "unknown", "complete segment times are missing")
    previous = None
    unknown = False
    for segment in segments:
        departure = segment_instant(segment, "departure")
        arrival = segment_instant(segment, "arrival")
        if departure is None or arrival is None:
            unknown = True
        if departure is not None and arrival is not None and arrival < departure:
            return _status("chronological", "fail", "a segment arrives before it departs in UTC")
        if previous is not None and departure is not None and departure < previous:
            return _status("chronological", "fail", "selected segments overlap in UTC")
        if arrival is not None:
            previous = arrival
    return _status(
        "chronological",
        "unknown" if unknown else "pass",
        "missing or ambiguous civil times"
        if unknown
        else "owned instants are in sequence; connection protection and margins are unverified",
    )


def _arrival_deadline_check(segments, complete, value):
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("arrival_deadline must be an ISO date and time")
    try:
        deadline = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("arrival_deadline must be an ISO date and time") from exc
    if not complete or not segments:
        return _status("arrival_deadline", "unknown", "final segment is missing")
    final = segments[-1]
    # An explicit offset is already an instant. Compare it in UTC even when the
    # arrival airport's zone is a different offset. A naive deadline is local
    # civil time at that airport; ambiguous or missing zones stay unknown.
    if deadline.tzinfo is not None:
        bound = deadline.astimezone(timezone.utc)
    else:
        bound = local_instant(deadline, final.get("arrival_timezone"))
    arrival = segment_instant(final, "arrival")
    if bound is None or arrival is None:
        return _status(
            "arrival_deadline", "unknown", "final arrival or local deadline is missing or ambiguous"
        )
    return _status(
        "arrival_deadline",
        "pass" if arrival <= bound else "fail",
        "final arrival meets the deadline"
        if arrival <= bound
        else "final arrival exceeds the deadline",
    )


def _stay_check(constraint, selected, complete, bound):
    journeys = [journey for _, offer in selected for journey in (_journey_legs(offer) or ())]
    if len(journeys) < 2:
        return _status(constraint, "unknown", "no intervening stay between selected journeys")
    if not complete:
        return _status(constraint, "unknown", "complete journeys are missing")
    unknown = False
    for left, right in zip(journeys, journeys[1:], strict=False):
        inbound, outbound = left.get("segments"), right.get("segments")
        if not inbound or not outbound:
            unknown = True
            continue
        arrival, departure = inbound[-1], outbound[0]
        if not arrival.get("destination") or arrival.get("destination") != departure.get("origin"):
            unknown = True
            continue
        a, d = segment_instant(arrival, "arrival"), segment_instant(departure, "departure")
        if a is None or d is None:
            unknown = True
            continue
        if constraint == "min_stay_hours":
            if arrival.get("arrival_timezone") != departure.get("departure_timezone"):
                unknown = True
                continue
            hours = (d - a).total_seconds() / 3600
            if hours < bound:
                return _status(constraint, "fail", f"owned stay of {hours:g}h violates the bound")
            continue
        days = (
            _iso_date(departure.get("departure_date"), role="departure_date")
            - _iso_date(arrival.get("arrival_date"), role="arrival_date")
        ).days
        if (
            d < a
            or (constraint == "min_stay_days" and days < bound)
            or (constraint == "max_stay_days" and days > bound)
        ):
            return _status(
                constraint, "fail", f"owned stay of {days} local days violates the bound"
            )
    return _status(
        constraint,
        "unknown" if unknown else "pass",
        "a stay interval is unproven"
        if unknown
        else "owned intervening stays satisfy the bound; no stay inferred after the final flight",
    )


def validate_itinerary(
    legs: Sequence[Mapping[str, object]],
    constraints: Mapping[str, object],
    *,
    currency: Optional[str] = None,
    now: Optional[datetime] = None,
) -> ItineraryValidationReport:
    """Validate selected v2 offer rows without fetching or filling evidence gaps."""

    rows = tuple(_mapping(row, role=f"legs[{index}]") for index, row in enumerate(legs))
    scenario = dict(_mapping(constraints, role="constraints"))
    unknown_keys = set(scenario) - _SUPPORTED_CONSTRAINTS
    if unknown_keys:
        names = ", ".join(sorted(unknown_keys))
        raise ValueError(f"unsupported itinerary constraints: {names}")
    raw_relaxations = scenario.pop("relaxations", ())
    relaxations = tuple(
        _mapping(item, role="constraints.relaxations[]")
        for item in _items(raw_relaxations, role="constraints.relaxations")
    )
    selected = _selected_rows(rows)
    checks = [
        _evidence_check(rows),
        _query_binding_check(selected),
        _route_check(selected),
    ]
    owned_currency, fare_total, ranked_total, currency_check = _currency_and_totals(
        selected, currency
    )
    checks.append(currency_check)
    if not selected:
        journeys_complete = False
        checks.append(_nothing_selected("journey_completeness"))
    else:
        journeys_complete = all(_complete_journeys(query, offer) for query, offer in selected)
        checks.append(
            _status(
                "journey_completeness",
                "pass" if journeys_complete else "unknown",
                "all queried journeys are present"
                if journeys_complete
                else "queried journeys are missing",
            )
        )
    journey_count, segment_count, segments = _segment_metrics(selected)
    dates = _query_dates(selected)
    required_count = None
    if "required_leg_count" in scenario:
        required_count = _integer(
            scenario["required_leg_count"], role="required_leg_count", minimum=1
        )
        status = "pass" if len(rows) == required_count else "fail"
        checks.append(
            _status(
                "required_leg_count",
                status,
                f"selected {len(rows)} of {required_count} required rows",
            )
        )
    complete = journeys_complete and (required_count is None or len(rows) == required_count)

    if "travel_start" in scenario or "travel_end" in scenario:
        if "travel_start" not in scenario or "travel_end" not in scenario:
            raise ValueError("travel_start and travel_end must be named together")
        start = _iso_date(scenario["travel_start"], role="travel_start")
        end = _iso_date(scenario["travel_end"], role="travel_end")
        if end < start:
            raise ValueError("travel_end must not be before travel_start")
        if not dates:
            checks.append(_status("travel_window", "unknown", "query dates are missing"))
        elif any(day < start or day > end for day in dates):
            checks.append(
                _status("travel_window", "fail", "a selected query is outside the window")
            )
        else:
            checks.append(_status("travel_window", "pass", "all query dates are in the window"))

    if "claimed_fare_total" in scenario:
        claimed = _number(scenario["claimed_fare_total"], role="claimed_fare_total")
        if fare_total is None:
            checks.append(_status("fare_total", "unknown", "same-currency fares are incomplete"))
        elif abs(claimed - fare_total) > 0.005:
            checks.append(
                _status(
                    "fare_total",
                    "fail",
                    f"claimed {format_amount(claimed)}; "
                    f"owned fares total {format_amount(fare_total)}",
                )
            )
        else:
            checks.append(_status("fare_total", "pass", "claimed and owned totals match"))

    if "max_segments" in scenario:
        maximum = _integer(scenario["max_segments"], role="max_segments", minimum=1)
        if not complete or segment_count is None:
            checks.append(
                _status("max_segments", "unknown", "complete individual segments are missing")
            )
        elif segment_count > maximum:
            checks.append(
                _status("max_segments", "fail", f"{segment_count} segments exceed {maximum}")
            )
        else:
            checks.append(
                _status("max_segments", "pass", f"{segment_count} segments are within {maximum}")
            )

    if "no_consecutive_same_operator" in scenario and _boolean(
        scenario["no_consecutive_same_operator"], role="no_consecutive_same_operator"
    ):
        checks.append(
            _operator_check(segments)
            if complete
            else _status(
                "no_consecutive_same_operator",
                "unknown",
                "the itinerary is incomplete",
            )
        )

    if "depart_after" in scenario:
        checks.append(
            _journey_clock_check(
                "depart_after",
                selected,
                bound=_clock(scenario["depart_after"], role="depart_after"),
                field="departure",
                before=False,
            )
        )
    if "arrive_before" in scenario:
        checks.append(
            _journey_clock_check(
                "arrive_before",
                selected,
                bound=_clock(scenario["arrive_before"], role="arrive_before"),
                field="arrival",
                before=True,
            )
        )
    if "no_airport_changes" in scenario and _boolean(
        scenario["no_airport_changes"], role="no_airport_changes"
    ):
        checks.append(_segment_airport_check(segments))
    if "no_overnight" in scenario and _boolean(scenario["no_overnight"], role="no_overnight"):
        checks.append(_overnight_check(selected))

    if "max_stops" in scenario:
        maximum = _integer(scenario["max_stops"], role="max_stops")
        unproven = None if selected else "no owned offers selected"
        for _query, offer in selected:
            stops = offer.get("stops_count")
            if not isinstance(stops, int):
                unproven = "an offer stop count is missing"
            elif stops > maximum:
                checks.append(_status("max_stops", "fail", f"{stops} stops exceed {maximum}"))
                break
        else:
            checks.append(_settled("max_stops", unproven, "owned stop counts satisfy the bound"))
    if "min_layover" in scenario:
        checks.append(
            _layover_check(
                "min_layover",
                selected,
                bound=_number(scenario["min_layover"], role="min_layover"),
                maximum=False,
            )
        )
    if "max_layover" in scenario:
        checks.append(
            _layover_check(
                "max_layover",
                selected,
                bound=_number(scenario["max_layover"], role="max_layover"),
                maximum=True,
            )
        )
    if "bags" in scenario:
        checks.append(
            _baggage_check(
                "bags",
                selected,
                requested=_integer(scenario["bags"], role="bags"),
                field="checked_bags",
            )
        )
    if "carry_on" in scenario:
        checks.append(
            _baggage_check(
                "carry_on",
                selected,
                requested=_integer(scenario["carry_on"], role="carry_on"),
                field="carry_on",
            )
        )
    if "require_reproducible" in scenario and _boolean(
        scenario["require_reproducible"], role="require_reproducible"
    ):
        unproven = None if selected else "no owned offers selected"
        for _query, offer in selected:
            evidence_value = offer.get("evidence")
            if evidence_value is None:
                unproven = unproven or "offer provenance is missing"
                continue
            evidence = _mapping(evidence_value, role="offer.evidence")
            kind = evidence.get("url_kind")
            url_key = "offer_url" if kind == "booking" else "query_url"
            url = evidence.get(url_key)
            owned = isinstance(url, str) and bool(url.strip())
            if kind in ("query", "booking") and owned:
                continue
            if kind in ("query", "booking", "none"):
                checks.append(
                    _status(
                        "require_reproducible",
                        "fail",
                        "an offer has no owned query or booking URL",
                    )
                )
                break
            unproven = unproven or "URL evidence is missing"
        else:
            checks.append(
                _settled("require_reproducible", unproven, "every offer carries owned URL evidence")
            )

    if "chronological" in scenario and _boolean(scenario["chronological"], role="chronological"):
        checks.append(_chronological_check(segments, _temporal_complete(selected, complete)))
    if "arrival_deadline" in scenario:
        checks.append(
            _arrival_deadline_check(
                segments, _temporal_complete(selected, complete), scenario["arrival_deadline"]
            )
        )

    for constraint in ("min_stay_days", "max_stay_days", "min_stay_hours"):
        if constraint in scenario:
            parse = _number if constraint == "min_stay_hours" else _integer
            bound = parse(scenario[constraint], role=constraint)
            checks.append(
                _stay_check(constraint, selected, _temporal_complete(selected, complete), bound)
            )
    if "minimum_savings" in scenario:
        _number(scenario["minimum_savings"], role="minimum_savings")
        checks.append(
            _status(
                "minimum_savings",
                "unknown",
                "no owned comparison candidate was supplied",
            )
        )

    violations = tuple(check.constraint for check in checks if check.status == "fail")
    unknown = tuple(check.constraint for check in checks if check.status == "unknown")
    feasible = False if violations else None if unknown else True
    span = (max(dates) - min(dates)).days if dates else None
    validated_at = now or datetime.now(timezone.utc)
    return ItineraryValidationReport(
        validated_at=validated_at,
        scenario=scenario,
        relaxations=relaxations,
        checks=tuple(checks),
        legs=rows,
        feasible=feasible,
        currency=owned_currency,
        fare_total=fare_total,
        ranked_total=ranked_total,
        offer_row_count=len(rows),
        journey_leg_count=journey_count,
        segment_count=segment_count,
        trip_span_days=span,
        violations=violations,
        unknown=unknown,
    )
