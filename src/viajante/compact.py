"""Opt-in MCP projection of a flight or hotel search, after evidence recording."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping


class CompactResult(dict[str, Any]):
    """Only public JSON is diffed. The MCP App receives hotel assets via result metadata."""

    def __init__(self, payload: Mapping[str, object]) -> None:
        super().__init__(deepcopy(dict(payload)))
        self.hotel_media: dict[str, dict[str, Any]] = {}


def compact_result(payload: Mapping[str, object]) -> CompactResult:
    """Detach public JSON only, leaving the snapshot and its private indexes alone."""
    result = CompactResult(payload)
    result["compact"] = True
    _compact_queries(result, result.hotel_media)
    return result


def _compact_queries(report: dict[str, Any], media: dict[str, dict[str, Any]]) -> None:
    for row in report.get("queries", []):
        if "queries" in row:  # A nearby fan-out nests whole reports.
            _compact_queries(row, media)
            continue
        url = row.get("query", {}).get("google_flights_url")
        links = {url}
        for offer in row.get("offers", []):
            if "total_price" in offer:
                _compact_hotel(offer, media)
                continue
            links.add(offer.get("google_flights_url"))
            _compact_offer(offer, url)
        for block, field in (("recommendation", "shortlist"), ("pareto", "entries")):
            for entry in row.get(block, {}).get(field, []):
                entry.pop("breakdown", None)
                entry.pop("highlights", None)
                embedded = entry.get("offer")
                if embedded:
                    links.add(embedded.get("google_flights_url"))
                    _compact_offer(embedded, url)
                if entry.get("google_flights_url") in links:
                    entry.pop("google_flights_url", None)


def _compact_hotel(offer: dict[str, Any], media: dict[str, dict[str, Any]]) -> None:
    offer.pop("details", None)
    if offer.get("photos"):
        offer["photos"] = offer["photos"][:1]
    else:
        offer.pop("photos", None)
    # A client without a view can still recover links through get_hotel_details.
    selection = offer.get("selection_id")
    if selection:
        assets = {k: offer.pop(k) for k in ("link", "photos") if offer.get(k)}
        if assets:
            media[selection] = assets
    if not offer.get("place_types"):
        offer.pop("place_types", None)
    # A Skiplagged provider_id is also the hotel_id for a room lookup.
    for key in (
        "provider_id",
        "class_label",
        "latitude",
        "longitude",
        "review_count",
        "distance_km",
    ):
        if offer.get(key) is None:
            offer.pop(key, None)


def _compact_offer(offer: dict[str, Any], query_url: object) -> None:
    offer.pop("booking_token", None)
    if offer.get("google_flights_url") == query_url:
        offer.pop("google_flights_url", None)
    proof = offer.get("evidence")
    if isinstance(proof, dict) and "evidence_id" in proof:
        offer["evidence"] = {"evidence_id": proof["evidence_id"]}
    # Keep every gap and the explicit bag status. The journeys carry the known facts.
    completeness = offer.get("completeness")
    if isinstance(completeness, dict):
        offer["completeness"] = {
            k: v for k, v in completeness.items() if k == "baggage" or v != "known"
        }
    for key in (
        "typical",
        "vs_typical",
        "vs_typical_pct",
        "typical_deal",
        "layover_city",
        "layover_hours",
    ):
        if offer.get(key) is None:
            offer.pop(key, None)
