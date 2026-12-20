"""Bounded research grids. Only the dimensions, not their product, live in memory."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import date, timedelta
from itertools import product
from typing import Mapping

from viajante.airports import is_known_iata, metro_of
from viajante.envelope import stamp_local
from viajante.mcp_handlers import check_search_params, search_flights_tool, search_hotels_tool
from viajante.models_common import ISO_4217_CODES
from viajante.quote import resolve_quote_currency
from viajante.runtime import package_version

SCHEMA = 1
_FLIGHT = {
    "max_stops": int,
    "price_cap": int,
    "carry_on": int,
    "cabin": str,
    "airlines": str,
    "exclude_airlines": str,
    "alliance": str,
    "via": str,
    "exclude_via": str,
    "depart_after": str,
    "depart_before": str,
    "arrive_after": str,
    "arrive_before": str,
    "max_duration": (int, float),
    "max_layover": (int, float),
    "min_layover": (int, float),
    "no_overnight": str,
    "require_overnight": str,
}
_HOTEL = {
    "entire_home": bool,
    "free_cancellation": bool,
    "min_rating": (int, float),
    "near": dict,
    "max_distance_km": (int, float),
}


def _values(spec: dict, key: str, default: list | None = None) -> list:
    items = spec.get(key, default)
    if not isinstance(items, list) or not 1 <= len(items) <= 512:
        raise ValueError(f"{key} must be a list of 1–512 entries")
    return items


def _name(value: object, *, airport: bool) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ValueError("Expected an airport code or location")
    if not airport:
        return " ".join(value.split())
    if not is_known_iata(value):
        raise ValueError("Use individual IATA airports in a batch")
    return value.strip().upper()


class _Grid:
    def __init__(self, spec: dict):
        self.hotel = "locations" in spec
        axes = {"locations"} if self.hotel else {"origins", "destinations"}
        if set(spec) - axes - {"windows", "nights", "parties", "providers", "currency", "filters"}:
            raise ValueError("Unknown batch spec field or mixed flight and stay axes")
        origins = [] if self.hotel else _values(spec, "origins")
        targets = _values(spec, "locations" if self.hotel else "destinations")
        providers = _values(spec, "providers", ["google"])
        parties = _values(
            spec, "parties", [{"adults": 2, "rooms": 1} if self.hotel else {"adults": 1}]
        )
        nights = _values(spec, "nights")
        if any(type(n) is not int or not int(self.hotel) <= n <= 365 for n in nights):
            raise ValueError("nights must be 0–365 (positive for stays)")
        days: list[date] = []
        for pair in _values(spec, "windows"):
            if (
                not isinstance(pair, list)
                or len(pair) != 2
                or not all(isinstance(d, str) for d in pair)
            ):
                raise ValueError("windows must contain [start, end] ISO date pairs")
            start, end = map(date.fromisoformat, pair)
            if start < date.today() or not 0 <= (end - start).days < 366:
                raise ValueError("Use inclusive future windows of 1–366 days")
            days.extend(start + timedelta(i) for i in range((end - start).days + 1))
        if max(days) > date.max - timedelta(max(nights)):
            raise ValueError("Return date out of range")
        self.days = sorted(set(days))
        self.nights = sorted(set(nights))
        allowed = ("google", "booking", "skiplagged") if self.hotel else ("google",)
        if any(p not in allowed for p in providers):
            raise ValueError("Unsupported providers for this batch")
        self.providers = list(dict.fromkeys(providers))
        if "skiplagged" in providers and len(self.providers) != 1:
            raise ValueError("Search Skiplagged separately")
        fields = {"adults", "rooms"} if self.hotel else {"adults"}
        if any(
            not isinstance(p, dict)
            or set(p) != fields
            or any(type(n) is not int or n <= 0 for n in p.values())
            for p in parties
        ):
            raise ValueError(f"parties require positive integers for {sorted(fields)}")
        self.parties = [dict(p) for p in dict.fromkeys(tuple(sorted(p.items())) for p in parties)]
        self.filters = spec.get("filters", {})
        types: dict = dict(_HOTEL if self.hotel else _FLIGHT, top=int, sort=str)
        if not isinstance(self.filters, dict) or any(
            k not in types
            or not isinstance(v, types[k])
            or (type(v) is bool and types[k] is not bool)
            for k, v in self.filters.items()
        ):
            raise ValueError("Unknown or mistyped batch filters")
        if not 1 <= self.filters.get("top", 8) <= 100:
            raise ValueError("top must be 1–100")
        if self.filters.get("carry_on", 1) <= 0:
            raise ValueError("Public searches require a positive carry_on count")
        if "near" in self.filters and any(
            type(v) not in (int, float) for v in self.filters["near"].values()
        ):
            raise ValueError("near requires numeric coordinates")
        if "skiplagged" in providers and self.filters.get("free_cancellation", True):
            raise ValueError("Skiplagged requires explicit free_cancellation=false")
        self.origins = list(dict.fromkeys(_name(x, airport=True) for x in origins)) or [""]
        self.targets = list(dict.fromkeys(_name(x, airport=not self.hotel) for x in targets))
        currency = spec.get("currency")
        if currency is not None and (
            not isinstance(currency, str) or currency.strip().upper() not in ISO_4217_CODES
        ):
            raise ValueError("currency must be an ISO 4217 code")
        self.currency = {o: resolve_quote_currency(currency, o or None) for o in self.origins}
        if "skiplagged" in providers and self.currency[""] != "USD":
            raise ValueError("Skiplagged quotes USD only")
        self.width = math.prod(map(len, (self.days, self.nights, self.parties, self.providers)))
        self.counts = [len(self._destinations(o)) for o in self.origins]
        self.valid = sum(self.counts) * self.width
        self.raw = math.prod(
            len(a) for a in (origins or [""], targets, days, nights, parties, providers)
        )
        self.distinct = len(self.origins) * len(self.targets) * self.width
        # Provider checks depend on party, source and trip kind, not on each date.
        if self.valid:
            origin = next(o for o, count in zip(self.origins, self.counts, strict=True) if count)
            target = self._destinations(origin)[0]
            for party, source, length in product(
                self.parties, self.providers, {min(nights), max(nights)}
            ):
                params = self._params(origin, target, self.days[0], length, party, source)
                check_search_params(
                    search_hotels_tool if self.hotel else search_flights_tool, params
                )

    def _destinations(self, origin: str) -> list[str]:
        if self.hotel:
            return self.targets
        return [d for d in self.targets if (metro_of(d) or d) != (metro_of(origin) or origin)]

    def _params(
        self, origin: str, dest: str, day: date, nights: int, party: dict, source: str
    ) -> dict:
        common = dict(self.filters, **party, currency=self.currency[origin])
        end = day + timedelta(nights)
        if self.hotel:
            return dict(common, location=dest, check_in=str(day), check_out=str(end), source=source)
        route = f"{origin}-{dest}:{day}" + (f":{end}" if nights else "")
        return dict(common, routes=[route], trip="rt" if nights else "one-way", fetch="sweep")

    def plan(self, spec: dict) -> dict:
        version = package_version()
        key = json.dumps([SCHEMA, version, spec, self.currency], sort_keys=True, allow_nan=False)
        # Page attempts only; browser assets, redirects and consent are not predictable.
        maximum = (
            self.valid * 6
            if self.hotel
            else (self.valid // len(self.nights) * sum(18 if n else 2 for n in self.nights))
        )
        return stamp_local(
            dict(
                batch_id=hashlib.sha256(key.encode()).hexdigest(),
                batch_schema=SCHEMA,
                viajante_version=version,
                raw=self.raw,
                duplicates=self.raw - self.distinct,
                discarded=self.distinct - self.valid,
                valid=self.valid,
                requests={"unit": "search_pages", "min": self.valid, "max": maximum},
            )
        )


def search_batch(spec: Mapping[str, object]) -> dict:
    """Plan a flight or stay grid without provider requests."""
    if not isinstance(spec, dict):
        raise ValueError("spec must be an object")
    return _Grid(spec).plan(spec)
