"""Packaged round-trip and multi-city offers: the package filters over every journey."""

from __future__ import annotations

from dataclasses import replace

from viajante.flight_filters import (
    OfferFilters,
    _passes_overnight_filters,
    _passes_packaged_leg,
    _passes_via_filters,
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
