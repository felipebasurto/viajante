"""Reopen one ledger flight and project its dated segment clocks onto UTC."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from viajante.envelope import stamp_local
from viajante.evidence import referenced_flight
from viajante.models_common import _iso_z
from viajante.parsers import parse_stops_count
from viajante.temporal import segment_instant, zoned_segment
from viajante.validate import _query_legs


def _instant(segment: dict, endpoint: str) -> Optional[datetime]:
    if not segment.get("origin" if endpoint == "departure" else "destination"):
        return None
    try:
        return segment_instant(segment, endpoint)
    except OverflowError:  # UTC fell outside the representable date range.
        return None


def _elapsed(start: Optional[datetime], end: Optional[datetime]) -> Optional[int]:
    if start is None or end is None or end < start:
        return None
    minutes, remainder = divmod(end - start, timedelta(minutes=1))
    return None if remainder else minutes


def _connection(before: dict, after: dict) -> dict:
    inbound, outbound = before.get("destination"), after.get("origin")
    arrival = _instant(before, "arrival")
    departure = _instant(after, "departure")
    same_zone = before.get("arrival_timezone") == after.get("departure_timezone")
    change = inbound != outbound if inbound and outbound else None
    minutes = _elapsed(arrival, departure)
    if change is False and not same_zone:
        minutes = None  # Contradictory time zones at the same airport.
    overnight = None
    if minutes is not None and same_zone:
        overnight = after["departure_date"] > before["arrival_date"]
    return {
        "arrival_airport": inbound,
        "departure_airport": outbound,
        "airport_change": change,
        "arrival_utc": _iso_z(arrival) if arrival else None,
        "departure_utc": _iso_z(departure) if departure else None,
        "minutes": minutes,
        "overnight": overnight,
    }


def _shift(instant: Optional[datetime], minutes: Optional[int], *, field: str) -> Optional[str]:
    if instant is None or minutes is None:
        return None
    try:
        return _iso_z(instant + timedelta(minutes=minutes))
    except OverflowError as exc:
        raise ValueError(f"{field} puts the time outside the supported date range") from exc


def _journey(
    index: int, leg: dict, stops: Optional[int], access: Optional[int], egress: Optional[int]
) -> dict:
    segments = leg.get("segments") or []
    # Never join across a missing segment or present an incomplete list as a nonstop.
    connected = bool(segments) and all(isinstance(s, dict) and s for s in segments)
    if stops is not None and len(segments) != stops + 1:
        connected = False
    if connected:
        segments = [zoned_segment(segment) for segment in segments]
    first, last = (segments[0], segments[-1]) if connected else ({}, {})
    departure = _instant(first, "departure")
    arrival = _instant(last, "arrival")
    connections = None
    if connected:
        connections = [_connection(a, b) for a, b in zip(segments, segments[1:], strict=False)]
    elapsed = _elapsed(departure, arrival)
    row: dict = {
        "journey_index": index,
        "origin": first.get("origin"),
        "destination": last.get("destination"),
        "departure_utc": _iso_z(departure) if departure else None,
        "arrival_utc": _iso_z(arrival) if arrival else None,
        "elapsed_minutes": elapsed,
        "connections": connections,
    }
    if access is not None or egress is not None:
        row["scenario"] = {
            "access_minutes": access,
            "egress_minutes": egress,
            "leave_utc": _shift(
                departure, -access if access is not None else None, field="access_minutes"
            ),
            "arrive_utc": _shift(arrival, egress, field="egress_minutes"),
            "elapsed_minutes": elapsed + access + egress
            if elapsed is not None and access is not None and egress is not None
            else None,
        }
    return row


def get_flight_details(
    evidence_id: str,
    *,
    access_minutes: Optional[int] = None,
    egress_minutes: Optional[int] = None,
) -> dict:
    """Return original search evidence and per-journey times, without refreshing the quote."""
    for field, value in (("access_minutes", access_minutes), ("egress_minutes", egress_minutes)):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"{field} must be a non-negative integer")
    offer = referenced_flight({"evidence_id": evidence_id}, field="evidence_id")
    legs = offer["legs"] or []
    expected = _query_legs(offer["evidence"]["query"])
    partial = not expected or len(legs) != len(expected)
    timeline = []
    for index, item in enumerate(legs):
        leg = item if isinstance(item, dict) else {}
        stops = parse_stops_count(leg.get("stops"))
        if stops is None and len(legs) == 1:
            stops = offer.get("stops_count")
        row = _journey(index, leg, stops, access_minutes, egress_minutes)
        timeline.append(row)
        if row["elapsed_minutes"] is None or any(
            connection["overnight"] is None for connection in row["connections"] or []
        ):
            partial = True
    return stamp_local({"offer": offer, "timeline": timeline}, partial=partial)
