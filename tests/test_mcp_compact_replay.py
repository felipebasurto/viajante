import _isolate  # noqa: F401
import asyncio
import importlib.util
import json
import unittest
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from test_history import DEPART, _flight_report, _hotel_report, _State
from test_incremental_adaptive import apply_delta
from test_split import DAY, NOW, _offer, _ok, _segment
from viajante import evidence, mcp_server
from viajante import mcp_handlers as h
from viajante.flight_evidence import _report_with_evidence
from viajante.models import FlightQuery

ROUTES = [f"MAD-BCN:{DAY}", f"BCN-CDG:{DAY}"]


def _flights(price):
    a = _segment("MAD", "BCN", "06:00", "07:00")
    b = _segment("BCN", "CDG", "10:00", "12:00")
    return _report_with_evidence(
        [
            _ok(FlightQuery("MAD", "BCN", DAY), [_offer(price, [a])]),
            _ok(FlightQuery("BCN", "CDG", DAY), [_offer(90, [b])]),
        ],
        searched_at=NOW,
        locale="en",
        currency="EUR",
        fetch_backend="sweep",
        fetch_ms=1,
    )


class CompactReplayTests(_State):
    def setUp(self):
        super().setUp()
        evidence.clear()
        self.addCleanup(evidence.clear)

    def test_compact_first_retains_complete_evidence_for_local_tools_and_replay(self):
        with patch.object(h, "search_flights", return_value=_flights(60)) as shop:
            short = h.search_flights_tool(ROUTES, compact=True, incremental=True)
            self.assertTrue(short["compact"])
            self.assertFalse(short["cached"])
            selector = short["queries"][0]["offers"][0]["evidence"].copy()
            short["queries"][0]["offers"].clear()
            result = h.validate_itinerary_tool([selector], {"claimed_fare_total": 60})
            self.assertEqual((result["fare_total"], result["currency"]), (60, "EUR"))
            legs = [{"result_id": short["result_id"], "query_index": i} for i in range(2)]
            combined = h.combine_flights_tool(legs)
            self.assertEqual(combined["itineraries"][0]["total"], 150)
            full = h.search_flights_tool(ROUTES)
            self.assertTrue(full["cached"])
            self.assertNotIn("compact", full)
            proof = full["queries"][0]["offers"][0]["evidence"]
            self.assertEqual(proof["evidence_id"], selector["evidence_id"])
            self.assertEqual(proof["currency"], "EUR")
            shop.assert_called_once()

    def test_full_hotel_search_to_compact_replay_and_original_quote(self):
        report = _hotel_report(220)
        row = report.queries[0]
        offer = replace(row.offers[0], details="Courtyard and garden")
        report = replace(report, queries=(replace(row, offers=(offer,)),))
        args = dict(
            location="Lisbon",
            check_in=str(DEPART),
            check_out=str(DEPART + timedelta(days=3)),
            currency="GBP",
        )
        with patch.object(h, "search_hotels", return_value=report) as shop:
            full = h.search_hotels_tool(**args)
            original = full["queries"][0]["offers"][0]
            short = h.search_hotels_tool(**args, compact=True)
            self.assertTrue(short["compact"])
            self.assertTrue(short["cached"])
            self.assertNotIn("result_id", short)
            projected = short["queries"][0]["offers"][0]
            self.assertNotIn("details", projected)
            selection = projected["selection_id"]
            self.assertEqual(selection, original["selection_id"])
            projected.clear()
            detail = h.get_hotel_details_tool(selection)
            self.assertEqual(detail["original_quote"]["offer"], original)
            replay = h.search_hotels_tool(**args)
            self.assertEqual(replay["queries"][0]["offers"][0], original)
            shop.assert_called_once()

    @unittest.skipIf(importlib.util.find_spec("mcp") is None, "mcp extra missing")
    def test_hotel_media_reaches_view_and_details_but_stays_out_of_compact_text(self):
        report = _hotel_report(220)
        row = report.queries[0]
        url = "https://example.test/stay"
        photo = "https://lh3.googleusercontent.com/first"
        offer = replace(row.offers[0], link=url, link_context="stay", photos=(photo, "second"))
        report = replace(report, queries=(replace(row, offers=(offer,)),))
        args = dict(
            location="Lisbon",
            check_in=str(DEPART),
            check_out=str(DEPART + timedelta(days=3)),
            currency="GBP",
        )

        async def run():
            server = mcp_server.build_server()
            for options in ({"compact": True}, {"compact": True, "incremental": True}):
                reply = await server.call_tool("search_hotels", {**args, **options})
                self.assertFalse(reply.is_error, reply.content)
                self.assertEqual(json.loads(reply.content[0].text), reply.structured_content)
                item = reply.structured_content["queries"][0]["offers"][0]
                selection = item["selection_id"]
                self.assertNotIn("photos", item)
                self.assertNotIn("link", item)
                self.assertEqual(item["link_context"], "stay")
                self.assertEqual(
                    reply.meta["viajante/hotelMedia"][selection], {"photos": [photo], "link": url}
                )
                detail = h.get_hotel_details_tool(selection)["original_quote"]["offer"]
                self.assertEqual((detail["link"], detail["photos"]), (url, [photo, "second"]))
            full = await server.call_tool("search_hotels", args)
            self.assertNotIn("viajante/hotelMedia", full.meta or {})
            self.assertEqual(full.structured_content["queries"][0]["offers"][0]["link"], url)

        with patch.object(h, "search_hotels", return_value=report) as shop:
            asyncio.run(run())
            shop.assert_called_once()

    def test_patch_targets_the_requested_view_and_refuses_cross_view_ids_before_shop(self):
        with patch.object(h, "search_flights", side_effect=[_flights(60), _flights(45)]) as shop:
            first = h.search_flights_tool(ROUTES, compact=True, incremental=True)
            full = h.search_flights_tool(ROUTES, incremental=True)
            self.assertNotEqual(first["result_id"], full["result_id"])
            same = h.search_flights_tool(ROUTES, compact=True, since_result=first["result_id"])
            self.assertEqual(same["patch"], [])
            h._CACHE.clear()
            for compact, wrong in ((False, first), (True, full)):
                with self.assertRaisesRegex(ValueError, "result_id"):
                    h.search_flights_tool(ROUTES, compact=compact, since_result=wrong["result_id"])
            shop.assert_called_once()
            changed = h.search_flights_tool(ROUTES, compact=True, since_result=first["result_id"])
            self.assertTrue(changed["patch"])
            current = h.search_flights_tool(ROUTES, compact=True, incremental=True)
            self.assertEqual(apply_delta(first, changed), dict(current, cached=False))
            self.assertEqual(current["queries"][0]["offers"][0]["price"], 45)
            self.assertEqual(shop.call_count, 2)

    def test_empty_refresh_does_not_patch_or_reissue_a_result_id(self):
        route = [f"JFK-LHR:{DEPART}"]
        with patch.object(h, "search_flights", side_effect=[_flight_report(50), _flight_report()]):
            first = h.search_flights_tool(route, compact=True, incremental=True)
            h._CACHE.clear()
            empty = h.search_flights_tool(route, compact=True, since_result=first["result_id"])
            self.assertTrue(empty["compact"])
            self.assertEqual(empty["status"], "no_results")
            self.assertNotIn("result_id", empty)
            self.assertNotIn("patch", empty)

    def test_compact_is_strict_even_on_a_cache_hit(self):
        with patch.object(h, "search_flights", return_value=_flights(60)) as shop:
            h.search_flights_tool(ROUTES)
            for invalid in ("false", 1, None):
                with self.assertRaisesRegex(ValueError, "compact"):
                    h.search_flights_tool(ROUTES, compact=invalid)
            shop.assert_called_once()
