import _isolate  # noqa: F401
import json
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from test_flights import FakeSource, card
from viajante.compact import compact_result
from viajante.envelope import stamp_search
from viajante.evidence import Snapshot, selection_records
from viajante.flights import get_flights
from viajante.hotels import search_hotels
from viajante.models import HotelQuery, RawJourneyLeg, RawSegment
from viajante.skiplagged_hotels import SkiplaggedHotelsSource, parse_search_page

DAY = date(*_isolate.FROZEN_TODAY) + timedelta(days=32)


def _size(payload):
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())


def _flights():
    cards = []
    for i in range(20):
        dep = datetime.combine(DAY, datetime.min.time()) + timedelta(hours=6, minutes=45 * i)
        departure = dep.strftime("%H:%M")
        arrival = (dep + timedelta(minutes=90)).strftime("%H:%M")
        segment = RawSegment(
            "MAD",
            "LHR",
            departure,
            arrival,
            "Iberia",
            f"IB{1500 + i}",
            DAY,
            "IB",
            DAY,
            "Europe/Madrid",
            "Europe/London",
            duration_minutes=150,
        )
        leg = RawJourneyLeg(departure, arrival, "2 h 30 min", "Nonstop", segments=(segment,))
        cards.append(
            card(
                price=f"{70 + i} €",
                departure=departure,
                arrival=arrival,
                airline="Iberia",
                duration=leg.duration,
                flight_numbers=(segment.flight_number,),
                legs=(leg,),
            )
        )
    source = FakeSource({("MAD", "LHR", str(DAY), 1): cards})
    with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
        report = get_flights(f"MAD-LHR:{DAY}", top=20, pareto=True)
    return stamp_search(dict(report.to_dict()))


class CompactTests(unittest.TestCase):
    def test_wire_size_and_references_for_twenty_offers(self):
        full = _flights()
        original = full["queries"][0]
        self.assertEqual(len(original["offers"]), 20)
        snapshot = Snapshot(full)
        with patch.object(Snapshot, "__deepcopy__", create=True, side_effect=AssertionError):
            small = compact_result(snapshot)
        self.assertNotIsInstance(small, Snapshot)
        self.assertEqual(small.hotel_media, {})
        self.assertIs(small["compact"], True)
        self.assertLessEqual(_size(small) * 2, _size(full))
        row = small["queries"][0]
        self.assertEqual(row["query"], original["query"])
        self.assertIn("google_flights_url", row["query"])
        self.assertEqual(row["pareto"], original["pareto"])
        for before, after in zip(original["offers"], row["offers"], strict=True):
            for key in ("legs", "flight_numbers", "price", "price_text", "needs_bag_verify"):
                self.assertEqual(after[key], before[key])
            self.assertEqual(after["evidence"], {"evidence_id": before["evidence"]["evidence_id"]})
            self.assertEqual(after["completeness"]["baggage"], "unknown")
            self.assertNotIn("google_flights_url", after)
            self.assertNotIn("booking_token", after)
        row["offers"][0]["legs"][0]["segments"][0].clear()
        row["query"].clear()
        row["recommendation"]["shortlist"][0]["labels"].clear()
        self.assertEqual(snapshot, full)

    def test_fanout_preserves_gaps_constraints_links_and_embedded_alternatives(self):
        offer = {
            "price": 84,
            "baggage_buffer": 12,
            "checked_bags": 0,
            "needs_bag_verify": True,
            "carry_on": None,
            "stay_minutes": 920,
            "google_flights_url": "selected",
            "evidence": {"evidence_id": "gf_2"},
            "completeness": {"baggage": "unknown", "segment_dates": "unknown"},
            "legs": [{"layovers": [{"city": "LIS", "hours": 3}]}, {"layovers": []}],
        }
        short = {
            "labels": ["shortest"],
            "requirements": {"bags": "unknown"},
            "tradeoffs": ["Checked bag fee unknown"],
            "evidence_id": "gf_2",
            "offer": {**offer, "booking_token": "token"},
            "google_flights_url": "selected",
            "breakdown": {"price": 0.1},
        }
        entry = {
            "price_delta": 8,
            "minutes_saved": 20,
            "stops_delta": -1,
            "stay_minutes": 920,
            "evidence_id": "gf_2",
            "offer": {**offer, "booking_token": "token"},
        }
        row = {
            "query": {"google_flights_url": "query", "max_stops": 1},
            "page_errors": [{"code": "cards_unparsed", "diagnostics": {"seen": 7, "parsed": 6}}],
            "nearby_dates": {"prices": [{"price": None, "empty_reason": "not_loaded"}]},
            "recommendation": {"shortlist": [short], "relaxed_requirements": ["bags"]},
            "pareto": {"entries": [entry]},
        }
        full = {
            "completeness": "partial",
            "status": "ok",
            "coverage": {"complete": False},
            "queries": [{"queries": [row, {"error": {"code": "deadline"}}]}],
        }
        small = compact_result(full)
        self.assertEqual(small["completeness"], "partial")
        self.assertEqual(small["coverage"], full["coverage"])
        result, failure = small["queries"][0]["queries"]
        self.assertEqual(failure, {"error": {"code": "deadline"}})
        for key in ("page_errors", "query", "nearby_dates"):
            self.assertEqual(result[key], row[key])
        self.assertEqual(result["pareto"]["entries"], [{**entry, "offer": offer}])
        recommendation = result["recommendation"]
        self.assertEqual(recommendation["relaxed_requirements"], ["bags"])
        alternative = recommendation["shortlist"][0]
        self.assertEqual(alternative["offer"], offer)
        self.assertNotIn("google_flights_url", alternative)
        self.assertNotIn("breakdown", alternative)
        for key in ("labels", "requirements", "tradeoffs"):
            self.assertEqual(alternative[key], short[key])

    def test_hotel_unknowns_applied_filters_and_selection_survive(self):
        path = Path(__file__).parent / "fixtures" / "skiplagged" / "hotels_miami_search.json"
        page = parse_search_page(json.loads(path.read_text(encoding="utf-8")))
        day = date(*_isolate.FROZEN_TODAY) + timedelta(days=16)
        stay = HotelQuery("Miami", day, day + timedelta(days=3))
        with patch.object(SkiplaggedHotelsSource, "fetch", return_value=page):
            report = search_hotels([stay], top=8, source="skiplagged")
        full = stamp_search(dict(report.to_dict()))
        snapshot = Snapshot(full, selection_records(full, report))
        projected = compact_result(snapshot)
        row = projected["queries"][0]
        original = full["queries"][0]
        self.assertEqual(row["query"], stay.to_dict())
        self.assertEqual(row["applied"], original["applied"])
        self.assertEqual(row["applied"]["not_applied"], ["free_cancellation"])
        self.assertEqual(len(row["offers"]), 8)
        for before, after in zip(original["offers"], row["offers"], strict=True):
            self.assertIn(after["selection_id"], snapshot.selections)
            self.assertNotIn("details", after)
            if before["link"]:
                self.assertNotIn("link", after)
                self.assertEqual(
                    projected.hotel_media[after["selection_id"]]["link"], before["link"]
                )
            for key in (
                "link_context",
                "provider_id",
                "total_price",
                "cancellation_evidence",
                "priced_adults",
                "sleeps",
                "property_type_evidence",
                "lodging_evidence_conflict",
            ):
                self.assertEqual(after[key], before[key])
        self.assertLess(_size(projected), 0.9 * _size(full))
        row["applied"]["not_applied"].clear()
        self.assertEqual(snapshot, full)

    def test_only_one_photo_per_property(self):
        offer = {"total_price": 88, "photos": ["first", "second"], "latitude": 0.0}
        result = compact_result({"queries": [{"offers": [offer]}]})
        projected = result["queries"][0]["offers"][0]
        self.assertEqual(projected["photos"], ["first"])
        self.assertEqual(projected["latitude"], 0.0)
        self.assertEqual(offer["photos"], ["first", "second"])
