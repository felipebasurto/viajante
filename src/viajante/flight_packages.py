"""Packaged round-trip and multi-city offers: the package filters over every journey."""

from __future__ import annotations

from dataclasses import replace
from typing import Sequence

from viajante.flight_filters import (
    OfferFilters,
    _passes_overnight_filters,
    _passes_packaged_leg,
    _passes_via_filters,
)
from viajante.flight_offers import (
    FlightSearchSort,
    _offer_sort_key,
    _rank_offers,
)
from viajante.models import FlightOffer, Trip


def package_shop_filters(filters: OfferFilters, packaged: bool) -> OfferFilters:
    """Filters the one-way normalizer must not judge on a package total.

    Via, overnight, and the duration cap are applied to every journey by the
    package pass. The cap is per journey; the offer's duration is the sum.
    """
    if not packaged:
        return filters
    return replace(
        filters,
        via=None,
        exclude_via=None,
        no_overnight=None,
        require_overnight=None,
        max_duration_hours=None,
    )


def _package_pools(
    offers: Sequence[FlightOffer],
    trip: Trip,
    filters: OfferFilters,
    *,
    top: int,
    sort: FlightSearchSort,
    pareto: bool,
) -> tuple[list[FlightOffer], list[FlightOffer]]:
    """Keep the original ranking prefix. Only Pareto needs the remaining passing rows.

    Judge chunks of ``top`` at a time until there are enough distinct ranked offers.
    Later rows must not change the ordinary ranking, recommendation or stops comparison.
    """
    candidates = sorted(offers, key=lambda offer: _offer_sort_key(offer, sort))
    eligible: list[FlightOffer] = []
    for start in range(0, len(candidates), top):
        eligible.extend(
            offer
            for offer in candidates[start : start + top]
            if _passes_packaged_filters(offer, trip, filters)
        )
        if len(_rank_offers(eligible, top=top, sort=sort)) >= top:
            if pareto:
                rest = [
                    offer
                    for offer in candidates[start + top :]
                    if _passes_packaged_filters(offer, trip, filters)
                ]
                return eligible, eligible + rest
            break
    return eligible, eligible


def _passes_packaged_filters(offer: FlightOffer, trip: Trip, filters: OfferFilters) -> bool:
    if filters.named and len(offer.legs) != len(trip.legs):
        return False
    if not _passes_via_filters(offer, via=filters.via, exclude_via=filters.exclude_via):
        return False
    if not _passes_overnight_filters(
        offer, no_overnight=filters.no_overnight, require_overnight=filters.require_overnight
    ):
        return False
    for leg, query in zip(offer.legs, trip.legs, strict=False):
        if not _passes_packaged_leg(leg, query.max_stops, filters):
            return False
    return True
