import _isolate  # noqa: F401
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta

from test_hotels import _two_stays, card
from viajante.models import OfferEvidence, RawJourneyLeg, RawSegment


class ResearchEvidence(unittest.TestCase):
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
