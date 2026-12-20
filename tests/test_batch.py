import _isolate  # noqa: F401
import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from viajante import search_batch
from viajante.cli import main
from viajante.control import SearchCancelled, SearchDeadline
from viajante.envelope import stamp_search
from viajante.mcp_errors import SearchInProgress
from viajante.mcp_handlers import _SEARCH_LOCK
from viajante.ratelimit import note_rate_limited

START = date(*_isolate.FROZEN_TODAY) + timedelta(days=90)
WINDOW = [str(START), str(START + timedelta(days=30))]
GRID = {
    "origins": "JFK MIA SEA DEN DFW ORD SFO LAX ATL BOS".split(),
    "destinations": "NRT LHR SIN GRU EZE CDG SYD HKG ICN MEX LIM BOG YYZ YVR DXB DOH FRA AMS PVG TPE".split(),  # noqa: E501
    "windows": [WINDOW],
    "nights": [3, 7, 14],
    "filters": {"max_stops": 1},
}


class Planning(unittest.TestCase):
    @patch("viajante.mcp_handlers.search_flights", side_effect=AssertionError)
    def test_cli_and_large_grid(self, fetch):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()) as output:
            path = Path(tmp) / "plan.json"
            self.assertEqual(main(["batch", json.dumps(GRID), "--save", str(path)]), 0)
            plan = json.loads(path.read_text())
        self.assertIn("18600", output.getvalue())
        self.assertEqual(plan["valid"], 18600)
        self.assertEqual(plan, search_batch(GRID))
        self.assertEqual(plan["requests"]["min"], 18600)
        large = search_batch(dict(GRID, nights=list(range(1, 301))))
        self.assertEqual(large["valid"], 1860000)
        fetch.assert_not_called()

    def test_duplicate_dimensions_overlap_same_metro_and_unknown(self):
        plan = search_batch(
            dict(
                GRID,
                origins=["JFK", "jfk"],
                destinations=["EWR", "NRT"],
                windows=[WINDOW, WINDOW],
                nights=[0, 0],
            )
        )
        self.assertEqual(
            (plan["raw"], plan["duplicates"], plan["discarded"], plan["valid"]), (496, 434, 31, 31)
        )
        for change in (
            {"origins": ["ZZZ"]},
            {"currency": "ZZZ"},
            {"windows": []},
            {"nights": [True]},
            {"filters": {"proxy": "not stored"}},
            {"providers": ["booking"]},
            {"filters": {"max_stops": 3}},
            {"filters": {"carry_on": 0}},
            {"filters": {"top": True}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                search_batch(dict(GRID, **change))

    def test_hotel_occupancy_and_source_preflight(self):
        spec = dict(
            locations=["Astún", "Grau Roig", "Saint-Lary-Soulan", "Pradollano", "La Mongie"],
            parties=[{"adults": a, "rooms": r} for a in (2, 6) for r in (1, 2)],
            windows=[WINDOW],
            nights=[7],
            providers=["google", "booking"],
            filters={"entire_home": True, "free_cancellation": True},
        )
        with self.assertRaisesRegex(ValueError, "currency"):
            search_batch(spec)
        self.assertEqual(search_batch(dict(spec, currency="EUR"))["valid"], 1240)
        with self.assertRaises(ValueError):
            search_batch(dict(spec, currency="USD", providers=["google", "skiplagged"]))


def response(code=None):
    row = {"status": "ok", "offers": [], "raw_count": 0}
    if code:
        row = {"status": "error", "error": {"code": code, "message": "test"}}
    return stamp_search({"queries": [dict(row, query={})], "currency": "EUR", "provider": "google"})


class Waves(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, VIAJANTE_STATE_DIR=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.spec = dict(
            GRID, origins=["MAD"], destinations=["HAN"], nights=[14], parties=[{"adults": 2}]
        )
        self.key = search_batch(self.spec)["batch_id"]
        stub = patch("viajante.batch._shop", return_value=response())
        self.fetch = stub.start()
        self.addCleanup(stub.stop)

    def wave(self, **opts):
        return search_batch(self.spec, batch_id=self.key, **opts)

    def test_lost_ack_cancel_and_retry_only_by_number(self):
        self.fetch.side_effect = [response(), SearchCancelled()]
        with self.assertRaises(SearchCancelled):
            self.wave(budget=5)
        self.fetch.side_effect = None
        page = self.wave(budget=2, limit=2)
        self.assertEqual(page["progress"]["uncertain"], 1)
        self.assertEqual(page["progress"]["unsearched"], 27)
        self.assertEqual(page["next_cursor"], 2)
        self.assertEqual(page["cells"][1]["state"], "uncertain")
        self.assertEqual(len({str(c) for c in self.fetch.call_args_list}), 4)
        self.assertNotIn("result", page["cells"][0])
        self.assertEqual(self.wave(cursor=2, full=True)["cells"][0]["result"], response())
        self.assertEqual(self.fetch.call_count, 4)
        retry = self.wave(budget=1, retry_cell=1)
        self.assertEqual(retry["progress"]["uncertain"], 0)
        self.assertEqual(self.fetch.call_args_list[1], self.fetch.call_args_list[-1])
        with self.assertRaises(ValueError):
            self.wave(budget=1, retry_cell=1)

    def test_expired_is_not_live_and_budget_never_refreshes_it_implicitly(self):
        with patch("viajante.batch.time.time", return_value=1000):
            self.wave(budget=1)
        page = self.wave(budget=1)
        self.assertEqual(page["progress"]["expired"], 1)
        self.assertEqual(page["cells"][0]["state"], "expired")
        self.assertNotEqual(*self.fetch.call_args_list)
        self.assertEqual(self.wave(budget=1, retry_cell=0)["progress"]["expired"], 0)

    def test_errors_are_not_coverage(self):
        self.fetch.side_effect = [response("markup_drift")] * 29 + [response()] * 2
        page = self.wave(budget=31)
        self.assertEqual(page["progress"]["failed"], 29)
        self.assertEqual(page["progress"]["provider_empty"], 2)
        self.assertEqual((page["completeness"], page["empty_reason"]), ("partial", "not_loaded"))
        self.assertEqual(page["error_code"], "markup_drift")
        self.assertEqual(self.wave(budget=1)["used"], 0)

    def test_block_deadline_and_lock(self):
        with _SEARCH_LOCK, self.assertRaises(SearchInProgress):
            self.wave(budget=1)
        event = threading.Event()
        event.set()
        with self.assertRaises(SearchCancelled):
            self.wave(budget=1, cancel=event)
        self.fetch.assert_not_called()
        self.fetch.side_effect = [response("blocked"), SearchDeadline()]
        page = self.wave(budget=5)
        self.assertEqual((page["used"], page["status"]), (1, "blocked"))
        self.assertEqual(page["progress"]["unsearched"], 30)
        self.assertEqual(self.wave(budget=2)["stopped"], "deadline")
        self.assertEqual(self.fetch.call_count, 2)

    def test_mismatch_never_shops(self):
        for opts in (
            dict(budget=1),
            dict(batch_id=self.key, budget=32),
            dict(batch_id="bad", budget=1),
            dict(batch_id=self.key, cursor=-1),
        ):
            with self.assertRaises(ValueError):
                search_batch(self.spec, **opts)
        with self.assertRaises(ValueError):
            search_batch(dict(self.spec, nights=[7]), batch_id=self.key, budget=1)
        self.fetch.assert_not_called()

    def test_recorded_cooldown_keeps_cell_unsearched(self):
        note_rate_limited(retry_after=90)
        page = self.wave(budget=2)
        self.assertEqual((page["used"], page["stopped"]), (0, "blocked"))
        self.assertEqual(page["progress"]["unsearched"], 31)
        self.assertEqual(page["status"], "rate_limited")
        self.assertGreater(page["retry_after_seconds"], 0)
        self.fetch.assert_not_called()

    def test_booking_waits_across_waves_and_does_not_allocate_on_deadline(self):
        spec = dict(
            locations=["Pradollano"],
            windows=[WINDOW],
            nights=[3],
            providers=["booking"],
            currency="EUR",
        )
        key = search_batch(spec)["batch_id"]
        search_batch(spec, batch_id=key, budget=1)
        with patch("viajante.batch.interruptible_sleep", side_effect=SearchDeadline()) as wait:
            page = search_batch(spec, batch_id=key, budget=2)
        self.assertGreater(wait.call_args.args[0], 4)
        self.assertEqual((page["used"], page["stopped"]), (0, "deadline"))
        self.assertEqual(page["progress"]["unsearched"], 30)
        self.assertEqual(self.fetch.call_count, 1)

    def test_named_radii_and_other_landmarks_use_one_search_per_place(self):
        # Synthetic coordinates, not real lifts.
        places = ["Astún", "Grau Roig", "Saint-Lary-Soulan", "Pradollano", "La Mongie"]
        points = {
            place: {"lift": {"lat": 40 + i, "lng": 1}, "centre": {"lat": 40 + i, "lng": 2}}
            for i, place in enumerate(places)
        }
        spec = dict(
            locations=places,
            landmarks=points,
            currency="EUR",
            nights=[4],
            windows=[[WINDOW[0], WINDOW[0]]],
            filters={"near": "lift", "max_distance_km": 1},
        )
        key = search_batch(spec)["batch_id"]
        self.fetch.side_effect = [
            stamp_search(
                dict(
                    queries=[
                        dict(
                            status="ok",
                            query={},
                            raw_count=2,
                            offers=[
                                dict(latitude=40 + i, longitude=1),
                                dict(latitude=None, longitude=1),
                            ],
                        )
                    ]
                )
            )
            for i in range(5)
        ]
        page = search_batch(spec, batch_id=key, budget=5)
        full = search_batch(spec, batch_id=key, full=True)
        for i, cell in enumerate(page["cells"]):
            self.assertEqual(cell["params"]["near"], points[places[i]]["lift"])
            first, missing = cell["straight_line_km"]
            self.assertEqual(first["lift"], 0)
            self.assertGreater(first["centre"], 70)
            self.assertIsNone(missing)
            self.assertEqual(full["cells"][i]["straight_line_km"], cell["straight_line_km"])
        self.assertEqual(self.fetch.call_count, 5)
        for bad in (
            {},
            dict(points, Astún={"lift": {"lat": True, "lng": 0}}),
            dict(points, **{"La Mongie": {"lift": {"lat": 93, "lng": 0}}}),
            dict(points, Pradollano={"centre": {"lat": 1, "lng": 0}}),
        ):
            with self.assertRaises(ValueError):
                search_batch(dict(spec, landmarks=bad))

    def test_compact_flight_matches_original(self):
        offer = dict(
            airline="fixture",
            duration_hours=9,
            stops_count=1,
            price=123,
            carry_on=1,
            needs_bag_verify=True,
            evidence={"source": "google_flights", "evidence_id": "gf_test"},
        )
        self.fetch.return_value = stamp_search(
            dict(
                currency="EUR",
                queries=[
                    dict(status="ok", query={"cabin": "business"}, offers=[offer], raw_count=1)
                ],
            )
        )
        cell = self.wave(budget=1)["cells"][0]
        self.assertEqual(cell["provider"], "google_flights")
        self.assertEqual(cell["requested_cabin"], "business")
        self.assertIsNone(cell["price_basis"])
        short = cell["offers"][0]
        self.assertTrue(short["needs_bag_verify"])
        self.assertEqual(short["carry_on"], 1)
        self.assertNotIn("checked_bags", short)
        self.assertEqual((short["duration_hours"], short["stops_count"]), (9, 1))
        self.assertEqual(short["evidence_id"], "gf_test")
        self.assertEqual(
            self.wave(full=True)["cells"][0]["result"]["queries"][0]["offers"], [offer]
        )
        self.fetch.assert_called_once()

    def test_priced_only_skips_gaps_and_expiry_without_hiding_failures(self):
        priced = stamp_search(
            dict(
                currency="EUR",
                queries=[dict(status="ok", query={}, offers=[dict(price=123)], raw_count=1)],
            )
        )
        self.fetch.side_effect = (
            [priced, response("markup_drift")]
            + [response()] * 13
            + [priced, *[response()] * 14, priced]
        )
        with patch("viajante.batch.time.time", return_value=1000):
            self.wave(budget=1)
        self.wave(budget=30)
        pages = [self.wave(cursor=i) for i in range(0, 31, 5)]
        expected = [c for p in pages for c in p["cells"] if c["state"] == "priced"]
        short = self.wave(priced_only=True)
        self.assertEqual([c["index"] for c in expected], [15, 30])
        self.assertEqual([c["index"] for c in short["cells"]], [15, 30])
        self.assertIsNone(short["next_cursor"])
        self.assertEqual(short["progress"], pages[0]["progress"])
        self.assertEqual(short["error_code"], "markup_drift")
        first = self.wave(priced_only=True, limit=1)
        self.assertEqual(first["next_cursor"], 30)
        last = self.wave(priced_only=True, cursor=first["next_cursor"], full=True)
        self.assertEqual(last["cells"][0]["result"], priced)
        with patch("viajante.batch.time.time", return_value=4102444800):
            self.assertEqual(self.wave(priced_only=True)["cells"], [])
        self.assertEqual(self.fetch.call_count, 31)
