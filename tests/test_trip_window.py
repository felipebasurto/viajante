import _isolate  # noqa: F401
import asyncio
import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from test_flights import FakeSource, card
from viajante import evidence, mcp_handlers, mcp_server
from viajante.cli import main
from viajante.cli_report import format_frontier
from viajante.flight_filters import parse_named_clock
from viajante.flights import get_flights
from viajante.history import flight_observations
from viajante.models import RawJourneyLeg, RawSegment

DAY = date(*_isolate.FROZEN_TODAY) + timedelta(days=34)
NIGHTS = timedelta(days=2)
ROUTE = f"MAD-LHR:{DAY}:{DAY + NIGHTS}"
DEADLINE = f"{DAY + NIGHTS}T22:00"
KEY = ("MAD", "LHR", DAY.isoformat(), 1)


def _fare(price, *, day=DAY, start="17:00", back="09:00", end="12:30", zone="Europe/London"):
    first = RawSegment(
        "MAD",
        "LHR",
        start,
        "18:30",
        departure_date=day,
        arrival_date=day,
        departure_timezone="Europe/Madrid",
        arrival_timezone=zone,
        flight_number="IB1",
    )
    last = RawSegment(
        "LHR",
        "MAD",
        back,
        end,
        departure_date=day + NIGHTS,
        arrival_date=day + NIGHTS,
        departure_timezone="Europe/London",
        arrival_timezone="Europe/Madrid",
        flight_number="IB2",
    )
    legs = (
        RawJourneyLeg(start, "18:30", "2 h 30 min", "Nonstop", segments=(first,)),
        RawJourneyLeg(back, end, "2 h 30 min", "Nonstop", segments=(last,)),
    )
    return card(price=f"{price} €", departure=start, arrival="18:30", legs=legs)


def _pool():
    return [
        _fare(30, zone=None),
        _fare(45, start="16:59"),
        _fare(50, back="18:31", end="22:01"),
        _fare(70, back="08:59", end="12:29"),
        _fare(80),
        _fare(95, back="18:30", end="22:00"),
    ]


class TripWindowTests(unittest.TestCase):
    def test_cli_applies_window_to_whole_package_before_top_and_pareto(self):
        source = FakeSource({KEY: _pool()})
        out = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as folder,
            redirect_stdout(out),
            redirect_stderr(io.StringIO()),
            patch("viajante.flights.GoogleFlightsHttpSource", return_value=source),
        ):
            path = Path(folder) / "offers.json"
            code = main(
                [
                    "flights",
                    ROUTE,
                    "--trip",
                    "rt",
                    "--outbound-after",
                    "17:00",
                    "--return-by",
                    DEADLINE,
                    "--min-stay-hours",
                    "38.5",
                    "--sort",
                    "stay",
                    "--pareto",
                    "--top",
                    "1",
                    "--save",
                    str(path),
                ]
            )
            self.assertEqual(code, 0)
            row = json.loads(path.read_text())["queries"][0]
        self.assertEqual(source.fetch_calls, 1)
        self.assertIn("48h00m at destination", out.getvalue())
        self.assertEqual(row["offers"][0]["price"], 95)
        self.assertEqual(row["offers"][0]["stay_minutes"], 48 * 60)
        self.assertEqual(row["pareto"]["compared_count"], 2)
        self.assertEqual(row["pareto"]["frontier_size"], 2)
        self.assertTrue(row["pareto"]["truncated"])
        alternative = row["pareto"]["entries"][0]
        self.assertEqual((alternative["price"], alternative["stay_minutes"]), (80, 2310))
        self.assertEqual(alternative["offer"]["stay_minutes"], 2310)
        self.assertFalse(row["recommendation"]["relaxed_requirements"])

    def test_compare_longer_stays_with_fare_without_changing_travel_minutes(self):
        source = FakeSource(
            {KEY: [_fare(8, zone=None), _fare(80), _fare(90), _fare(95, back="18:30", end="22:00")]}
        )
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            ordinary = get_flights(ROUTE, trip="rt", pareto=True).queries[0]
            row = get_flights(ROUTE, trip="rt", sort="stay", pareto=True).queries[0]
        self.assertEqual(ordinary.pareto.frontier_size, 1)
        self.assertEqual(ordinary.pareto.entries[0].offer.price, 8)
        summary = row.to_dict("EUR")["pareto"]
        self.assertEqual(summary["criteria"], ["price", "stay_minutes", "stops_count"])
        self.assertEqual(summary["maximize"], ["stay_minutes"])
        self.assertEqual(summary["excluded_count"], 1)
        first, last = summary["entries"]
        self.assertEqual((first["price"], last["price"]), (80, 95))
        self.assertEqual(last["stay_minutes_delta"], 570)
        self.assertEqual((last["minutes_saved"], last["duration_minutes"]), (0, 300))
        table = format_frontier(row.pareto, "EUR")
        self.assertIn("Δ stay", table)
        self.assertIn("+570m", table)

    def test_missing_evidence_is_last_and_cannot_meet_even_a_zero_bound(self):
        source = FakeSource({KEY: [_fare(5, zone=None), _fare(75), _fare(70)]})
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            report = get_flights(ROUTE, trip="rt", sort="stay", top=3)
            known = get_flights(ROUTE, trip="rt", sort="stay", min_stay_hours=0)
        rows = report.queries[0].offers
        self.assertEqual([o.price for o in rows], [70, 75, 5])
        self.assertNotIn("stay_minutes", rows[-1].to_dict("EUR"))
        self.assertEqual(
            [o.evidence.evidence_id for o in known.queries[0].offers],
            [o.evidence.evidence_id for o in rows[:2]],
        )
        self.assertNotEqual(
            flight_observations(report, {})[0]["query_key"],
            flight_observations(report, {"min_stay_hours": 0})[0]["query_key"],
        )

    def test_nearby_dates_keep_absolute_deadline_and_minimum(self):
        class Source(FakeSource):
            def fetch_round_trip_window(self, trips, on_day, can_change=None):
                for i, trip in enumerate(trips):
                    day = trip.departure_date
                    on_day(i, [_fare(40, day=day, back="08:00"), _fare(80, day=day)])

        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=Source({KEY: _pool()})):
            row = get_flights(
                ROUTE,
                trip="rt",
                nearby_days=1,
                outbound_after=1020,
                return_by=DEADLINE,
                min_stay_hours=38.5,
                sort="stay",
                top=1,
            ).queries[0]
        self.assertEqual(row.offers[0].price, 95)
        self.assertEqual([cell.price for cell in row.nearby_dates.prices], [80, 80, None])

    @unittest.skipIf(importlib.util.find_spec("mcp") is None, "mcp extra missing")
    def test_mcp_compact_selection_and_constraint_round_trip(self):
        evidence.clear()
        mcp_handlers._CACHE.clear()
        self.addCleanup(evidence.clear)
        self.addCleanup(mcp_handlers._CACHE.clear)
        source = FakeSource({KEY: _pool()})

        async def run():
            server = mcp_server.build_server()
            schemas = {t.name: t.input_schema["properties"] for t in await server.list_tools()}
            for name in ("search_flights", "search_hotels"):
                self.assertIs(schemas[name]["compact"]["default"], False)
            self.assertIn("stay", schemas["search_flights"]["sort"]["enum"])
            self.assertNotIn("stay", str(schemas["search_flex"]["sort"]))
            args = dict(
                routes=[ROUTE],
                trip="rt",
                compact=True,
                outbound_after="17:00",
                min_stay_hours=38.5,
                return_by=DEADLINE,
                sort="fare",
                top=1,
            )
            for invalid in ({"compact": 1}, {"min_stay_hours": True}, {"outbound_after": "25:00"}):
                result = await server.call_tool("search_flights", {**args, **invalid})
                self.assertTrue(result.is_error)
                self.assertIn("invalid_parameter", result.content[0].text)
            self.assertEqual(source.fetch_calls, 0)
            result = await server.call_tool("search_flights", args)
            self.assertFalse(result.is_error, result.content)
            row = result.structured_content["queries"][0]
            offer = row["offers"][0]
            self.assertEqual((offer["price"], offer["stay_minutes"]), (80, 2310))
            check = await server.call_tool(
                "validate_itinerary",
                {"legs": [offer["evidence"]], "constraints": {"min_stay_hours": 39}},
            )
            self.assertFalse(check.is_error, check.content)
            self.assertIn("min_stay_hours", check.structured_content["violations"])
            empty = await server.call_tool("search_flights", {**args, "min_stay_hours": 49})
            self.assertEqual(empty.structured_content["empty_reason"], "filtered_out")
            self.assertNotIn("recommendation", empty.structured_content["queries"][0])

        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            asyncio.run(run())

    def test_user_clock_never_rolls_into_another_day(self):
        for value in ("24:05", "25:00", "00:00 am", "13 pm", "12:45 tomorrow"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_named_clock(value)
        self.assertEqual(parse_named_clock("5:30 pm"), 1050)

    def test_wrong_trip_and_invalid_limits_fail_before_provider(self):
        with patch("viajante.flights.GoogleFlightsHttpSource") as provider:
            for option in (
                dict(outbound_after=0),
                dict(sort="stay"),
                dict(min_stay_hours=1),
                dict(return_by=DEADLINE),
            ):
                with self.assertRaisesRegex(ValueError, "round trip"):
                    get_flights(ROUTE, **option)
            for bad in (
                dict(return_by=str(DAY)),
                dict(min_stay_hours=-1),
                dict(outbound_after=True),
            ):
                with self.assertRaises(ValueError):
                    get_flights(ROUTE, trip="rt", **bad)
            err = io.StringIO()
            with redirect_stderr(err):
                code = main(
                    ["flights", ROUTE, "--trip", "rt", "--split-tickets", "--min-stay-hours", "1"]
                )
            self.assertEqual(code, 1)
            self.assertIn("--split-tickets", err.getvalue())
            provider.assert_not_called()
