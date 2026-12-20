"""Local joins of explicitly supplied, independently priced travel components."""

from __future__ import annotations

import math
from datetime import date, datetime, timezone
from itertools import product
from typing import Literal, Mapping, get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from viajante.airports import airport_geo
from viajante.comparison import _cost
from viajante.envelope import stamp_local
from viajante.models_common import ISO_4217_CODES
from viajante.stays import _shares_in_cents

Objective = Literal["total", "max_per_person", "common_hours"]


def _instant(value: object) -> datetime:
    if isinstance(value, str) and "T" in value:
        instant = datetime.fromisoformat(
            value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else "")
        )
        if instant.tzinfo and 1 < instant.year < 9999:
            return instant.astimezone(timezone.utc)
    raise ValueError("Use an ISO timestamp with explicit UTC offset")


def _name(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or value.strip() != value:
        raise ValueError("Expected a non-empty name or ID")
    return value


def _rows(items: object) -> list[dict]:
    if (
        not isinstance(items, list)
        or not 1 <= len(items) <= 256
        or not all(isinstance(q, dict) for q in items)
    ):
        raise ValueError("Pass 1–256 quote objects per list")
    return items


def _check(spec: Mapping[str, object], fields: set[str], limit: int) -> None:
    if (
        not isinstance(spec, dict)
        or set(spec) != fields
        or type(limit) is not int
        or not 1 <= limit <= 100
    ):
        raise ValueError(f"Use limit 1–100 and exactly {sorted(fields)}")
    if _name(spec["currency"]) not in ISO_4217_CODES - {"XTS", "XXX"}:
        raise ValueError("Name an ISO currency")


def meet_in_the_middle_tool(
    meeting: Mapping[str, object],
    *,
    objective: Objective = "total",
    min_common_hours: float = 0,
    limit: int = 10,
) -> Mapping[str, object]:
    return meet_in_the_middle(
        meeting, objective=objective, min_common_hours=min_common_hours, limit=limit
    )


def meet_in_the_middle(
    meeting: Mapping[str, object],
    *,
    objective: Objective = "total",
    min_common_hours: float = 0,
    limit: int = 10,
) -> dict:
    """Compare shared stays where every group arrives and leaves on the stay's local dates."""
    _check(meeting, {"groups", "packages", "stays", "currency", "minor_digits"}, limit)
    groups, digits = meeting["groups"], meeting["minor_digits"]
    if (
        not isinstance(groups, dict)
        or not 2 <= len(groups) <= 12
        or type(digits) is not int
        or not 0 <= digits <= 4
        or objective not in get_args(Objective)
        or type(min_common_hours) not in (int, float)
        or not 0 <= min_common_hours <= 8760
    ):
        raise ValueError("Use 2–12 groups, minor_digits 0–4, an objective and nonnegative hours")
    people: dict[str, int] = {}
    flights: dict[str, list] = {}
    for group, names in groups.items():
        flights[_name(group)] = []
        if not isinstance(names, list) or not 1 <= len(names) <= 32:
            raise ValueError("Each group needs 1–32 people")
        for name in names:
            if _name(name) in people:
                raise ValueError("Person IDs must be unique")
            people[name] = 1
    scale = 10**digits
    excluded: dict[str, list] = {}
    units: dict[str, int] = {}
    stays = []
    for field in ("stays", "packages"):
        for q in _rows(meeting[field]):
            package = field == "packages"
            extra = ("group", "arrive_at", "leave_at") if package else ()
            cost, reasons = _cost({k: v for k, v in q.items() if k not in extra})
            key = q["id"]
            if key in units or key in excluded or q["kind"] != ("package" if package else "stay"):
                raise ValueError("Use unique package and stay IDs")
            count = len(people)
            if package:
                group = _name(q.get("group"))
                if group not in groups:
                    raise ValueError("Unknown group")
                count = len(groups[group])
            if (
                q["basis"] != "group"
                or q["adults"] != count
                or q["currency"] != meeting["currency"]
            ):
                reasons.append("scope")
            if cost is None or reasons:
                excluded[key] = reasons
                continue
            if cost * scale != int(cost * scale):
                raise ValueError("Quote exceeds named currency precision")
            units[key] = int(cost * scale)
            if not package:
                stays.append(q)
                continue
            arrival, leave = _instant(q.get("arrive_at")), _instant(q.get("leave_at"))
            geo = airport_geo(q["destination"])
            if not geo or leave <= arrival:
                excluded[key] = ["time"]
                continue
            try:
                zone = ZoneInfo(geo[0])
            except ZoneInfoNotFoundError:
                excluded[key] = ["timezone"]
                continue
            start = arrival.astimezone(zone).date()
            end = leave.astimezone(zone).date()
            if (
                date.fromisoformat(q["date"]).toordinal() + q["nights"] != end.toordinal()
                or start >= end
            ):
                excluded[key] = ["dates"]
                continue
            flights[group].append((q, arrival, leave, start, (end - start).days))
    if len(stays) * math.prod(map(len, flights.values())) > 50000:
        raise ValueError("Narrow to 50,000 combinations per call")
    options = []
    for stay in stays:
        check_in = date.fromisoformat(stay["date"])
        lodging = _shares_in_cents(units[stay["id"]], people)
        pools = [
            [
                f
                for f in pool
                if f[0]["destination"] == stay["destination"]
                and f[3] == check_in
                and f[4] == stay["nights"]
            ]
            for pool in flights.values()
        ]
        for combo in product(*pools):
            start_utc, end_utc = max(f[1] for f in combo), min(f[2] for f in combo)
            hours = (end_utc - start_utc).total_seconds() / 3600
            if hours <= 0 or hours < min_common_hours:
                continue
            shares = lodging.copy()
            for f in combo:
                q = f[0]
                for person, amount in _shares_in_cents(
                    units[q["id"]], dict.fromkeys(groups[q["group"]], 1)
                ).items():
                    shares[person] += amount
            options.append(
                dict(
                    destination=stay["destination"],
                    stay=stay["id"],
                    packages=[f[0]["id"] for f in combo],
                    common_hours=hours,
                    from_utc=start_utc.isoformat(),
                    until_utc=end_utc.isoformat(),
                    total=sum(shares.values()) / scale,
                    max_per_person=max(shares.values()) / scale,
                    per_person={p: v / scale for p, v in shares.items()},
                    stay_shares={p: v / scale for p, v in lodging.items()},
                )
            )
    options.sort(
        key=lambda o: (
            -o["common_hours"] if objective == "common_hours" else o[objective],
            o["total"],
        )
    )
    return stamp_local(
        dict(
            evidence="caller_supplied",
            currency=meeting["currency"],
            objective=objective,
            options=options[:limit],
            matched=len(options),
            excluded=excluded,
        ),
        partial=len(options) > limit,
        status="ok" if options else "no_results",
        empty_reason=None if options else "filtered_out",
    )
