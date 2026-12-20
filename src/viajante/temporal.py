"""Local civil times become instants only when the timezone resolves uniquely."""

from datetime import date, datetime, timezone
from typing import Mapping, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def zone_instants(value: datetime, zone: object) -> Optional[frozenset[datetime]]:
    """UTC instants for a civil time. None when ``zone`` is not a usable IANA name.

    Empty when the wall time does not exist. Two when both DST folds do.
    """
    if not isinstance(zone, str):
        return None
    try:
        tz = ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError):
        return None
    civil = value.replace(tzinfo=None)
    instants = set()
    for fold in (0, 1):
        aware = civil.replace(tzinfo=tz, fold=fold)
        utc = aware.astimezone(timezone.utc)
        if utc.astimezone(tz).replace(tzinfo=None) == civil:
            instants.add(utc)
    return frozenset(instants)


def local_instant(value: datetime, zone: object) -> Optional[datetime]:
    instants = zone_instants(value, zone)
    if not instants or len(instants) != 1:
        return None
    instant = next(iter(instants))
    if value.tzinfo is not None and value.astimezone(timezone.utc) != instant:
        return None
    return instant


def segment_instant(segment: Mapping[str, object], endpoint: str) -> Optional[datetime]:
    day, clock = segment.get(f"{endpoint}_date"), segment.get(endpoint)
    if not isinstance(day, str) or not isinstance(clock, str):
        return None
    try:
        civil = datetime.fromisoformat(f"{day}T{clock}")
    except ValueError:
        return None
    return local_instant(civil, segment.get(f"{endpoint}_timezone"))


def connection_times(
    inbound: Mapping[str, object], outbound: Mapping[str, object]
) -> tuple[Optional[float], Optional[bool]]:
    """Elapsed UTC minutes and calendar crossing in one local zone."""
    arrival = segment_instant(inbound, "arrival")
    departure = segment_instant(outbound, "departure")
    minutes = None
    if arrival and departure and departure >= arrival:
        minutes = (departure - arrival).total_seconds() / 60
    elif inbound.get("arrival") and outbound.get("departure"):
        return None, None
    zone = inbound.get("arrival_timezone")
    if not zone or zone != outbound.get("departure_timezone"):
        return minutes, None
    start, end = inbound.get("arrival_date"), outbound.get("departure_date")
    if not isinstance(start, str) or not isinstance(end, str):
        return minutes, None
    try:
        days = (date.fromisoformat(end) - date.fromisoformat(start)).days
    except ValueError:
        return minutes, None
    return minutes, days > 0 if days >= 0 else None
