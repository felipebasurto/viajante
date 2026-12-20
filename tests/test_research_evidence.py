import _isolate  # noqa: F401
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest.mock import patch

from test_booking import provider_card
from test_flights import overnight_card
from test_hotels import FakeSource, _two_stays, card, offer
from test_split import NOW, _offer, _ok
from test_validate_itinerary import _row, _status
from viajante import search_batch, validate_itinerary
from viajante.booking import BookingHotelsSource
from viajante.cli import main
from viajante.cli_report import _join_cancellation_rows
from viajante.flight_evidence import _stamp_offer_evidence
from viajante.flight_filters import _passes_overnight_filters
from viajante.hotels import _normalize_card
from viajante.models import FlightQuery, HotelPage, OfferEvidence, RawJourneyLeg, RawSegment


class ResearchEvidence(unittest.TestCase):
    def test_booking_terms_retain_only_explicit_card_lines(self):
        def from_card(details, **kwargs):
            raw = BookingHotelsSource._extract_card(provider_card(details=details, **kwargs))
            return _normalize_card(raw).to_dict()

        text = "Breakfast included · Free cancellation until 20 Oct\n+ USD 42 taxes and charges"
        item = from_card(text)
        self.assertEqual(
            item["card_terms"],
            {
                "meal_plan": "Breakfast included",
                "cancellation_deadline": "Free cancellation until 20 Oct",
                "charges": "+ USD 42 taxes and charges",
            },
        )
        self.assertEqual(item["total_price"], 400)
        self.assertIsNone(item["priced_adults"])
        for other in (
            "Breakfast extra\nNo free cancellation until 20 Oct\nTaxes may apply",
            "Breakfast included if you upgrade\nFree cancellation until further notice",
            "Free cancellation until 20 Oct · Non-refundable",
            "Breakfast included · Room only",
        ):
            self.assertNotIn("card_terms", from_card(other))
        self.assertNotIn("card_terms", from_card("Breakfast included", title="Breakfast included"))
        self.assertNotIn(
            "card_terms", _normalize_card(replace(card(details=text), unit_details="")).to_dict()
        )

    def test_cancellation_join_needs_more_than_a_name(self):
        same = replace(offer(), address=None)
        rows = _join_cancellation_rows([same], [same])
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(a is None or b is None for _, a, b in rows))

    def test_identical_segments_link_quotes_but_never_merge_prices(self):
        day = date(*_isolate.FROZEN_TODAY) + timedelta(days=81)
        q = FlightQuery("GRU", "LIM", day)
        s = RawSegment(
            origin="GRU",
            destination="LIM",
            flight_number="TA101",
            departure="09:00",
            departure_date=day,
            departure_timezone="America/Sao_Paulo",
        )
        offers = [
            _offer(100, [s]),
            _offer(120, [s]),
            _offer(100, [replace(s, departure="10:00")]),
            _offer(100, [replace(s, flight_number=None)]),
        ]
        result = _stamp_offer_evidence(
            _ok(q, offers), retrieved_at=NOW, fetch_backend="sweep", currency="BRL"
        )
        a, b, c, d = [item.evidence for item in result.offers]
        self.assertNotEqual(a.evidence_id, b.evidence_id)
        self.assertIsNotNone(a.journey_id)
        self.assertEqual(a.journey_id, b.journey_id)
        self.assertNotEqual(a.journey_id, c.journey_id)
        self.assertIsNone(d.journey_id)

    def test_operating_text_is_evidence_even_without_marketing_airline(self):
        segment = RawSegment(operated_by="Regional")
        self.assertEqual(_offer(100, [segment]).completeness.segment_operators, "known")
        silent = replace(segment, operated_by="  ", airline="Example Air")
        self.assertEqual(_offer(100, [silent]).completeness.segment_operators, "unknown")

    def test_ski_grid_filters_actual_occupancy_and_radius_without_claiming_access(self):
        day = str(date(*_isolate.FROZEN_TODAY) + timedelta(days=80))
        # Arbitrary test points, not coordinates for any real resort or lift.
        spec = dict(
            locations=["Astún", "Grau Roig", "Saint-Lary-Soulan", "Pradollano", "La Mongie"],
            windows=[[day, day]],
            nights=[7],
            currency="EUR",
            parties=[dict(adults=a, rooms=r) for a in (2, 6) for r in (1, 2)],
            filters=dict(
                near={"lat": 44, "lng": 1},
                max_distance_km=2,
                entire_home=True,
                free_cancellation=True,
            ),
        )
        pages = []
        for _ in spec["locations"]:
            for p in spec["parties"]:
                match = replace(card(), latitude=44.01, longitude=1, priced_adults=p["adults"])
                pages.append(
                    HotelPage(
                        cards=(
                            match,
                            replace(match, title="Too far", latitude=44.1),
                            replace(match, title="Mismatched", priced_adults=1),
                            replace(match, title="Prepaid", details="Non-refundable"),
                        )
                    )
                )
        source = FakeSource(pages)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, VIAJANTE_STATE_DIR=tmp),
            patch("viajante.hotels.GoogleHotelsSource", return_value=source),
        ):
            key = search_batch(spec)["batch_id"]
            page = search_batch(spec, batch_id=key, budget=20, limit=20, full=True)
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["batch", json.dumps(spec), "--batch-id", key]), 0)
            self.assertIn("Casa Azul", out.getvalue())
            self.assertIn("400", out.getvalue())
        self.assertEqual(page["progress"]["priced"], 20)
        for cell in page["cells"]:
            [offer] = cell["result"]["queries"][0]["offers"]
            self.assertEqual(offer["priced_adults"], cell["params"]["adults"])
            self.assertLess(offer["distance_km"], 2)
            self.assertNotIn("selection_id", offer)
            self.assertNotIn("ski_in", offer)

    def test_same_name_and_price_do_not_establish_identity_or_equal_terms(self):
        bare = card(address=None, link=None)
        matrix = _two_stays([bare, bare], [bare]).to_dict()
        self.assertEqual(len(matrix["queries"][0]["offers"]), 2)
        self.assertEqual(len(matrix["property_matrix"]), 3)
        a = replace(bare, provider_id="a")
        b = replace(bare, provider_id="b")
        alt = replace(a, details="Free cancellation · 4 bedrooms")
        report = _two_stays([a, b, alt], [b]).to_dict()
        self.assertEqual(len(report["queries"][0]["offers"]), 3)
        self.assertEqual(len(report["property_matrix"]), 2)
        self.assertEqual(sum(r["prices"][1] is None for r in report["property_matrix"]), 1)

    def test_utc_is_derived_only_for_unique_civil_times(self):
        segment = RawSegment(
            departure_date=date(*_isolate.FROZEN_TODAY),
            departure="01:30",
            departure_timezone="America/New_York",
            arrival="20:00",
            arrival_date=date(*_isolate.FROZEN_TODAY),
            arrival_timezone="Asia/Tokyo",
        )
        self.assertIsNone(segment.to_dict().get("departure_utc"))
        self.assertEqual(segment.to_dict()["arrival_utc"], "2026-11-01T11:00:00Z")
        self.assertIsNone(replace(segment, arrival_timezone=None).to_dict().get("arrival_utc"))

    def test_selected_outbound_is_never_booking_evidence(self):
        evidence = OfferEvidence(
            evidence_id="test",
            query={},
            currency="JPY",
            retrieved_at=datetime(2026, 11, 1),
            fetch_backend="sweep",
            query_url="https://example.org/search",
            offer_url="https://example.org/search",
            url_kind="query",
        )
        self.assertEqual(evidence.to_dict()["link_precision"], "query")
        selected = replace(evidence, outbound_selected=True, offer_url="https://example.org/out")
        self.assertEqual(selected.to_dict()["link_precision"], "outbound_selected")
        self.assertEqual(selected.to_dict()["url_kind"], "query")

    def test_connection_does_not_imply_protection(self):
        day = date(*_isolate.FROZEN_TODAY)
        a = RawSegment(destination="HND", arrival_date=day, arrival_timezone="Asia/Tokyo")
        b = RawSegment(
            origin="NRT", departure_date=day + timedelta(days=1), departure_timezone="Asia/Tokyo"
        )
        leg = RawJourneyLeg(None, None, segments=(a, b, RawSegment()))
        first, second = leg.to_dict()["connections"]
        self.assertTrue(first["airport_change"])
        self.assertTrue(first["overnight"])
        self.assertIsNone(first["connection_protected"])
        self.assertIsNone(second["overnight"])
        self.assertIsNone(second["airport_change"])

    def test_same_local_dates_drive_overnight_evidence_filter_and_validation(self):
        day = date(*_isolate.FROZEN_TODAY)
        for offset, clock, expected in (
            (0, "12:00", False),
            (1, "12:00", True),
            (0, "08:00", None),
        ):
            with self.subTest(offset=offset, clock=clock):
                raw = overnight_card(
                    city="NRT", inbound_arr="10:00", outbound_dep=clock, hours=None
                )
                a, b = raw.legs[0].segments
                segments = (
                    replace(a, arrival_date=day, arrival_timezone="Asia/Tokyo"),
                    replace(
                        b,
                        departure_date=day + timedelta(days=offset),
                        departure_timezone="Asia/Tokyo",
                    ),
                )
                leg = replace(raw.legs[0], segments=segments)
                raw = replace(raw, legs=(leg,))
                self.assertIs(leg.to_dict()["connections"][0]["overnight"], expected)
                self.assertIs(
                    _passes_overnight_filters(raw, no_overnight=("any",)), expected is False
                )
                self.assertIs(
                    _passes_overnight_filters(raw, require_overnight=("any",)), expected is True
                )
                row = _row(
                    "JFK",
                    "BKK",
                    str(day),
                    evidence_id="test",
                    stops_count=1,
                    segments=[dict(s.to_dict()) for s in segments],
                )
                result = validate_itinerary([row], {"no_overnight": True}, currency="USD")
                self.assertEqual(
                    _status(result, "no_overnight"),
                    {True: "fail", False: "pass", None: "unknown"}[expected],
                )

    def test_transfer_gap_uses_actual_instants_not_wall_clock_difference(self):
        day = date(*_isolate.FROZEN_TODAY)
        a = RawSegment(
            destination="JFK",
            arrival_date=day,
            arrival="00:30",
            arrival_timezone="America/New_York",
        )
        b = RawSegment(
            origin="EWR",
            departure_date=day,
            departure="02:30",
            departure_timezone="America/New_York",
        )
        for left, right, minutes in (
            (a, b, 180),
            (a, replace(b, departure="01:30"), None),
            (replace(a, arrival="03:00"), b, None),
            (a, replace(b, departure=None), None),
        ):
            [connection] = RawJourneyLeg(None, None, segments=(left, right)).to_dict()[
                "connections"
            ]
            self.assertEqual(connection["connection_minutes"], minutes)
            self.assertTrue(connection["airport_change"])
            self.assertIsNone(connection["connection_protected"])
