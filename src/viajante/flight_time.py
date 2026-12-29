"""Time at the destination and journey-specific bounds for packaged round trips."""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta, timezone
from sys import float_info
from typing import Optional

from viajante.models import FlightLeg, FlightOffer, RawJourneyLeg, RoundTrip
from viajante.temporal import local_instant, segment_instant


def _return_deadline(value: str) -> datetime:
    # fromisoformat also accepts a date alone and normalizes out-of-range offset minutes.
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?[0-5]\d)?",
        value,
    ):
        raise ValueError("return_by must be an ISO date and time")
    try:
        deadline = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return deadline if deadline.tzinfo is None else deadline.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError("return_by must be an ISO date and time") from exc


def validate_trip_window(
    *,
    min_stay_hours: Optional[float],
    outbound_after: Optional[int],
    return_by: Optional[str],
) -> None:
    if min_stay_hours is not None and (
        isinstance(min_stay_hours, bool)
        or not isinstance(min_stay_hours, (int, float))
        or not 0 <= min_stay_hours <= float_info.max
    ):
        raise ValueError("min_stay_hours must be a finite nonnegative number")
    if outbound_after is not None and (
        type(outbound_after) is not int or not 0 <= outbound_after < 24 * 60
    ):
        raise ValueError("outbound_after must be an integer from 0 to 1439 minutes")
    if return_by is not None:
        _return_deadline(return_by)


def _matches_journey(leg: RawJourneyLeg, query: FlightLeg) -> bool:
    return bool(
        leg.segments
        and leg.segments[0].origin == query.origin
        and leg.segments[0].departure_date == query.departure_date
        and leg.segments[-1].destination == query.destination
    )


def stay_minutes(trip: RoundTrip, offer: FlightOffer) -> Optional[int]:
    """Elapsed minutes between outbound arrival and return departure, excluding travel."""
    if len(offer.legs) != 2 or not all(
        _matches_journey(leg, query) for leg, query in zip(offer.legs, trip.legs, strict=True)
    ):
        return None
    outbound, inbound = offer.legs
    arrival_segment, departure_segment = outbound.segments[-1], inbound.segments[0]
    if arrival_segment.arrival_timezone != departure_segment.departure_timezone:
        return None
    arrival = segment_instant(arrival_segment.to_dict(), "arrival")
    departure = segment_instant(departure_segment.to_dict(), "departure")
    if arrival is None or departure is None or departure < arrival:
        return None
    # The outer clocks aren't needed to measure the stay, but cannot contradict it.
    start = segment_instant(outbound.segments[0].to_dict(), "departure")
    end = segment_instant(inbound.segments[-1].to_dict(), "arrival")
    if (start is not None and start > arrival) or (end is not None and end < departure):
        return None
    minutes, remainder = divmod(departure - arrival, timedelta(minutes=1))
    return None if remainder else minutes


def meets_min_stay(minutes: Optional[int], hours: float) -> bool:
    """Compare in hours so an exact minute boundary survives a float round trip."""
    return minutes is not None and minutes >= 0 and minutes / 60 >= hours


def matches_trip_window(
    trip: RoundTrip,
    offer: FlightOffer,
    *,
    outbound_after: Optional[int],
    return_by: Optional[str],
) -> bool:
    """Only the named journey needs evidence. Both endpoints are inclusive."""
    if outbound_after is None and return_by is None:
        return True
    if len(offer.legs) != 2:
        return False
    outbound, inbound = offer.legs
    if outbound_after is not None:
        if not _matches_journey(outbound, trip.legs[0]):
            return False
        first = outbound.segments[0]
        hour, minute = divmod(outbound_after, 60)
        earliest = local_instant(
            datetime.combine(trip.departure_date, time(hour, minute)), first.departure_timezone
        )
        departure = segment_instant(first.to_dict(), "departure")
        if earliest is None or departure is None or departure < earliest:
            return False
    if return_by is not None:
        if not _matches_journey(inbound, trip.legs[1]):
            return False
        final = inbound.segments[-1]
        deadline = _return_deadline(return_by)
        try:
            bound = deadline if deadline.tzinfo else local_instant(deadline, final.arrival_timezone)
        except OverflowError:  # UTC conversion crossed the representable date range.
            return False
        arrival = segment_instant(final.to_dict(), "arrival")
        if bound is None or arrival is None or arrival > bound:
            return False
        start = segment_instant(inbound.segments[0].to_dict(), "departure")
        if start is not None and arrival < start:
            return False
    return True
