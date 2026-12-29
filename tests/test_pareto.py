import _isolate  # noqa: F401
import asyncio
import importlib.util
import io
import json
import random
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from test_flights import FakeSource, card
from viajante import evidence, mcp_handlers, mcp_server
from viajante.cli import main
from viajante.flight_offers import _normalize_offer, flight_frontier
from viajante.flights import get_flights
from viajante.models import RawJourneyLeg

DAY = date(*_isolate.FROZEN_TODAY) + timedelta(days=30)
ROUTE = f"MAD-LHR:{DAY}"
KEY = ("MAD", "LHR", DAY.isoformat(), 1)

CARDS = (
    card(price="80.10 €", duration="7 h", stops="1 stop", airline="Ryanair"),
    card(price="81 €", duration="8 h", stops="1 stop"),
    card(price="90 €", duration="5 h", stops="1 stop"),
    card(price="105.30 €", duration="3 h", airline="Fast"),
    card(price="111 €", duration="2 h", departure="05:00"),
)


class FrontierTests(unittest.TestCase):
    def test_exact_against_all_pairs_with_ties(self):
        rng = random.Random(142)
        offer = _normalize_offer(card(), 2)
        for _ in range(40):
            points = [
                (rng.randrange(1, 21), rng.randrange(30, 48), rng.randrange(3)) for _ in range(50)
            ]
            offers = [
                replace(offer, price=p, duration_hours=m / 60, stops_count=s) for p, m, s in points
            ]
            expected = sorted(
                (p, m, s)
                for p, m, s in set(points)
                if not any(
                    a <= p and b <= m and c <= s and (a, b, c) != (p, m, s) for a, b, c in points
                )
            )
            result = flight_frontier(offers, currency="EUR", journeys=1, top=len(offers))
            self.assertEqual(
                [(e.offer.price, e.duration_minutes, e.stops_count) for e in result.entries],
                expected,
            )
            self.assertEqual(result.frontier_size, len(expected))

    def test_distinct_extremes_and_missing_evidence(self):
        cheap = _normalize_offer(card(price="50 €", duration="6 h", stops="2 stops"), 2)
        choices = [
            cheap,
            replace(cheap, duration_hours=5, price=52),
            replace(cheap, duration_hours=3, price=80, stops_count=1),
            replace(cheap, duration_hours=7, price=90, stops_count=0),
            replace(cheap, duration_hours=None, price=1),
            replace(cheap, stops_count=None, price=2),
            replace(cheap, airline="Equal objectives"),
        ]
        for top, expected in ((1, [50]), (2, [50, 80]), (3, [50, 80, 90]), (4, [50, 52, 80, 90])):
            result = flight_frontier(choices, currency="EUR", journeys=1, top=top)
            self.assertEqual((result.compared_count, result.excluded_count), (5, 2))
            self.assertEqual(result.frontier_size, 4)
            self.assertEqual([e.offer.price for e in result.entries], expected)
            self.assertIs(result.entries[0].offer, cheap)
        self.assertEqual(
            (result.entries[-1].minutes_saved, result.entries[-1].stops_delta), (-60, -2)
        )

    def test_unknown_duration_does_not_erase_a_real_offer(self):
        with patch(
            "viajante.flights.GoogleFlightsHttpSource",
            return_value=FakeSource({KEY: [card(duration="?")]}),
        ):
            result = get_flights(ROUTE, pareto=True).queries[0]
        self.assertEqual(len(result.offers), 1)
        self.assertIsNone(result.empty_reason)
        self.assertEqual(result.pareto.entries, ())
        self.assertEqual(result.pareto.excluded_count, 1)
        self.assertIsNone(result.to_dict("EUR")["pareto"]["reference_evidence_id"])

    def test_compares_quoted_fares_even_when_ranking_hides_a_connection(self):
        with patch(
            "viajante.flights.GoogleFlightsHttpSource", return_value=FakeSource({KEY: CARDS})
        ):
            result = get_flights(ROUTE, pareto=True, top=1, baggage_buffer=100).queries[0]
        self.assertNotEqual(result.offers[0].price, 80.10)
        self.assertEqual(result.pareto.entries[0].offer.price, 80.10)
        self.assertEqual(result.pareto.entries[0].offer.baggage_buffer, 100)
        self.assertFalse(flight_frontier(result.offers, currency="USD", journeys=1, top=1).entries)

    def test_package_tail_respects_both_journeys_and_preserves_original_results(self):
        def package(price, hours, back="09:00"):
            return card(
                price=f"{price} €",
                legs=(
                    RawJourneyLeg("07:00", "09:00", "2 h", "Nonstop"),
                    RawJourneyLeg(back, "18:00", f"{hours} h", "1 stop"),
                ),
            )

        source = FakeSource(
            {
                KEY: [
                    package(100, 8),
                    package(101, 9),
                    package(120, 2, "05:00"),
                    package(130, 4),
                    card(price="140 €"),
                ]
            }
        )
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):

            def shop(pareto):
                return get_flights(
                    f"{ROUTE}:{DAY + timedelta(days=4)}",
                    trip="rt",
                    pareto=pareto,
                    depart_after=360,
                    top=2,
                    sort="fare",
                ).queries[0]

            standard, extra = shop(False), shop(True)
        self.assertEqual(source.fetch_calls, 2)
        self.assertEqual(standard.eligible_count, 2)
        self.assertIsNone(standard.pareto)
        self.assertNotIn("pareto", standard.to_dict("EUR"))
        self.assertEqual(
            standard.to_dict("EUR")["recommendation"], extra.to_dict("EUR")["recommendation"]
        )
        self.assertEqual([o.price for o in extra.offers], [100, 101])
        frontier = extra.pareto
        self.assertEqual(frontier.compared_count, 3)
        self.assertEqual(
            [(e.offer.price, e.duration_minutes, e.stops_count) for e in frontier.entries],
            [(100, 600, 1), (130, 360, 1)],
        )

    def test_cli_and_saved_report_before_top(self):
        source = FakeSource({KEY: CARDS})
        out = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as folder,
            redirect_stdout(out),
            redirect_stderr(io.StringIO()),
            patch("viajante.flights.GoogleFlightsHttpSource", return_value=source),
        ):
            path = Path(folder) / "report.json"
            code = main(
                [
                    "flights",
                    ROUTE,
                    "--pareto",
                    "--sort",
                    "fare",
                    "--top",
                    "2",
                    "--depart-after",
                    "06:00",
                    "--save",
                    str(path),
                ]
            )
            self.assertEqual(code, 0)
            row = json.loads(path.read_text())["queries"][0]
        self.assertEqual(source.fetch_calls, 1)
        self.assertIn("Pareto  2 of 3", out.getvalue())
        self.assertIn("+25.2", out.getvalue())
        self.assertIn("-240m", out.getvalue())
        self.assertEqual([o["price"] for o in row["offers"]], [80.10, 81])
        frontier = row["pareto"]
        self.assertTrue(frontier["truncated"])
        first, last = frontier["entries"]
        self.assertNotIn("offer", first)
        self.assertEqual(frontier["reference_evidence_id"], first["evidence_id"])
        self.assertEqual(first["evidence_id"], row["offers"][0]["evidence"]["evidence_id"])
        self.assertEqual(last["offer"]["evidence"]["evidence_id"], last["evidence_id"])
        self.assertEqual(last["offer"]["airline"], "Fast")
        self.assertTrue(last["offer"]["google_flights_url"])
        self.assertEqual(
            (last["price_delta"], last["minutes_saved"], last["stops_delta"]), (25.2, 240, -1)
        )

    @unittest.skipIf(importlib.util.find_spec("mcp") is None, "mcp extra missing")
    def test_mcp_schema_replay_ledger_and_query_identity(self):
        evidence.clear()
        mcp_handlers._CACHE.clear()
        self.addCleanup(evidence.clear)
        self.addCleanup(mcp_handlers._CACHE.clear)
        source = FakeSource({KEY: CARDS})

        async def exercise():
            server = mcp_server.build_server()
            schemas = {t.name: t.input_schema for t in await server.list_tools()}
            for name in ("search_flights", "combine_flights"):
                field = schemas[name]["properties"]["pareto"]
                self.assertEqual(field["type"], "boolean")
                self.assertIs(field["default"], False)
            args = {
                "routes": [ROUTE],
                "pareto": True,
                "sort": "fare",
                "top": 2,
                "depart_after": "06:00",
                "incremental": True,
            }
            reply = await server.call_tool("search_flights", args)
            self.assertFalse(reply.is_error, reply.content)
            data = reply.structured_content
            self.assertEqual(data["status"], "ok")
            last = data["queries"][0]["pareto"]["entries"][-1]
            ref = {"evidence_id": last["evidence_id"]}
            self.assertEqual(evidence.referenced_flight(ref, field="offer")["price"], 105.3)
            self.assertTrue(evidence.verify_answer("25.20 EUR")["ok"])
            args["since_result"] = data["result_id"]
            replay = await server.call_tool("search_flights", args)
            self.assertEqual(replay.structured_content["patch"], [])
            args["pareto"] = False
            self.assertTrue((await server.call_tool("search_flights", args)).is_error)

        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            asyncio.run(exercise())
        self.assertEqual(source.fetch_calls, 1)

    def test_invalid_mode_is_rejected_before_provider_work(self):
        with patch("viajante.flights.GoogleFlightsHttpSource") as provider:
            with self.assertRaisesRegex(ValueError, "pareto"):
                get_flights(ROUTE, pareto="no")
            provider.assert_not_called()
