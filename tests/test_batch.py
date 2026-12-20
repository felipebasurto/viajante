import _isolate  # noqa: F401
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from viajante import search_batch
from viajante.cli import main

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
