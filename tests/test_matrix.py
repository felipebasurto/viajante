import _isolate  # noqa: F401
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

from test_flights import FakeSource, card
from test_history import _State
from test_matrix_cli import _page
from test_split import _segment
from viajante import evidence, search_matrix
from viajante import mcp_handlers as h
from viajante.control import SearchCancelled, SearchControl, active
from viajante.mcp_errors import SearchInProgress
from viajante.models import QueryFailure, RawJourneyLeg, SearchError, SearchErrorCode, SearchReport

DAY = date(*_isolate.FROZEN_TODAY) + timedelta(days=30)
BASE = dict(origins=["MAD", "BCN"], destinations=["CDG", "LHR"], start=str(DAY), end=str(DAY))


class MatrixPlanningTests(unittest.TestCase):
    def test_normalization_and_non_consuming_preview(self):
        plan = search_matrix(**{**BASE, "origins": ["mad", " MAD ", "bcn"]})
        self.assertEqual(plan["matrix"]["duplicates"], 2)
        self.assertEqual(plan["matrix"]["valid"], 4)
        self.assertEqual(plan["next_cursor"], search_matrix(**BASE)["next_cursor"])
        self.assertIsNone(plan["observed_at"])
        self.assertNotIn("price", plan["preview"][0])
        with patch("viajante.flights.search_flights", side_effect=AssertionError):
            for changes in (
                dict(destinations=["CDG"]),
                dict(nights=[1]),
                dict(country="ES"),
                dict(adults=2),
                dict(max_stops=0),
                dict(cabin="first"),
                dict(top=2),
                dict(price_cap=100),
                dict(currency="USD"),
                dict(depart_weekdays=[1, 2]),
                dict(origins=["BCN", "MAD"]),
            ):
                with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "cursor"):
                    search_matrix(**{**BASE, **changes}, cursor=plan["next_cursor"], query_budget=1)

    def test_invalid_plans_fail_before_network_even_when_empty(self):
        with patch("viajante.flights.search_flights", side_effect=AssertionError):
            for changes in (
                dict(origins="MAD"),
                dict(origins=["NYC"]),
                dict(destinations=[]),
                dict(origins=["MAD", "JFK"]),
                dict(destinations=["ZZZ"]),
                dict(nights=[]),
                dict(nights=[True]),
                dict(nights=[366]),
                dict(nights=3),
                dict(nights=list(range(1, 33))),
                dict(query_budget=32),
                dict(query_budget=True),
                dict(depart_weekdays=[0]),
                dict(return_weekdays=[2]),
                dict(top=11),
                dict(start="20270101"),
                dict(end=DAY + timedelta(days=31)),
                dict(max_stops=True),
                dict(origins=["LHR"], destinations=["LGW"], cabin="unknown"),
            ):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    search_matrix(**{**BASE, **changes})
            empty = search_matrix(["LHR"], ["LHR", "LGW"], DAY, DAY, query_budget=5)
            self.assertEqual(empty["matrix"]["excluded_routes"], 2)
            self.assertEqual(empty["remaining"], 0)
            self.assertIsNone(empty["next_cursor"])
            self.assertIsNone(empty["empty_reason"])

    def test_blocked_hole_is_revisited_without_repeating_completed_cells(self):
        def blocked(trips, **kwargs):
            report = _page(110, 120, 130)(trips, **kwargs)
            fail = QueryFailure(
                trips[1], SearchError(SearchErrorCode.BLOCKED, "paused", rate_limited=True)
            )
            return SearchReport(
                report.searched_at, (report.queries[0], fail, report.queries[2]), currency="EUR"
            )

        with patch("viajante.flights.search_flights", side_effect=blocked):
            page = search_matrix(**BASE, query_budget=3)
        self.assertEqual((page["completeness"], page["error_code"]), ("partial", "blocked"))
        self.assertEqual(page["retry_indices"], [1])
        self.assertEqual(page["remaining"], 2)
        self.assertEqual(page["cells"][1]["empty_reason"], "not_loaded")
        with patch("viajante.flights.search_flights", side_effect=_page(180, 120)):
            last = search_matrix(**BASE, query_budget=2, cursor=page["next_cursor"])
        self.assertEqual([c["index"] for c in last["cells"]], [1, 3])
        self.assertEqual(last["cells"][0]["reference_index"], 3)
        self.assertEqual(last["cells"][0]["price_delta_pct"], 50)
        self.assertIsNone(last["next_cursor"])
        self.assertEqual(last["coverage"]["scope"]["outside_page_cells"], 2)
        self.assertEqual(last["completeness"], "partial")

    def test_empty_one_page_never_proves_entire_matrix_empty(self):
        def empty(trips, **kwargs):
            rows = tuple(
                QueryFailure(t, SearchError(SearchErrorCode.NO_RESULTS, "empty")) for t in trips
            )
            return SearchReport(datetime(*_isolate.FROZEN_TODAY), rows, currency="EUR")

        with patch("viajante.flights.search_flights", side_effect=empty):
            sample = search_matrix(**BASE, query_budget=1)
            whole = search_matrix(**BASE, query_budget=4)
        self.assertEqual(sample["cells"][0]["empty_reason"], "provider_empty")
        self.assertEqual(sample["empty_reason"], "not_loaded")
        self.assertEqual(whole["empty_reason"], "provider_empty")
        self.assertEqual(whole["completeness"], "complete")


class MatrixSearchTests(_State):
    def setUp(self):
        super().setUp()
        evidence.clear()
        self.addCleanup(evidence.clear)

    def test_actual_sweep_runner_price_cap_and_fare_order(self):
        source = FakeSource(
            {
                (k, "CDG", str(DAY), 1): [card(price=f"{price} €") for price in amounts]
                for k, amounts in [("MAD", (90, 81, 120)), ("BCN", (130,))]
            }
        )
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            page = search_matrix(**BASE, query_budget=2, price_cap=100)
        self.assertEqual(source.fetch_calls, 2)
        self.assertEqual(page["cells"][0]["price"], 81)
        self.assertEqual(page["cells"][1]["empty_reason"], "filtered_out")
        self.assertEqual(len(page["queries"][0]["offers"]), 1)
        self.assertEqual(page["coverage"]["stopping_reason"], "query_budget")

    def test_unsearched_airports_and_dates_never_verify_a_draft(self):
        later = str(DAY + timedelta(days=7))
        with patch("viajante.flights.search_flights", side_effect=_page(110)):
            h.search_matrix_tool(**{**BASE, "end": later}, query_budget=1)
        self.assertTrue(h.verify_answer_tool(f"MAD-CDG {DAY}")["ok"])
        self.assertFalse(h.verify_answer_tool(f"BCN-LHR {later}")["ok"])

    def test_misaligned_provider_rows_cannot_supply_a_different_cell(self):
        def reversed_rows(trips, **kwargs):
            return _page(110, 95)(trips[::-1], **kwargs)

        with (
            patch("viajante.flights.search_flights", side_effect=reversed_rows),
            self.assertRaises(RuntimeError),
        ):
            h.search_matrix_tool(**BASE, query_budget=2)
        self.assertFalse(h._CACHE)

    def test_public_runner_keeps_package_total_and_occupancy(self):
        def package(origin, fare):
            outbound = _segment(origin, "CDG", "08:00", "10:00", on=DAY)
            inbound = _segment("CDG", origin, "16:00", "18:00", on=DAY + timedelta(days=2))
            return card(
                price=f"{fare} €",
                legs=(
                    RawJourneyLeg("08:00", "10:00", "2 h", "Nonstop", segments=(outbound,)),
                    RawJourneyLeg("16:00", "18:00", "2 h", "Nonstop", segments=(inbound,)),
                ),
            )

        source = FakeSource(
            {(k, "CDG", str(DAY), 1): [package(k, n)] for k, n in (("MAD", 110), ("BCN", 130))}
        )
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            page = h.search_matrix_tool(
                **BASE, nights=[2], adults=2, query_budget=2, incremental=True
            )
            result = h.find_meetup_tool(
                [page["result_id"]], max_arrival_gap_minutes=0, min_shared_hours=54
            )
        self.assertEqual(source.fetch_calls, 2)
        self.assertEqual([c["price"] for c in page["cells"]], [110, 130])
        self.assertEqual(result["parties"]["BCN"]["adults"], 2)
        self.assertEqual(result["meetups"][0]["total"], 240)
        self.assertEqual(result["meetups"][0]["shared_minutes"], 54 * 60)

    def test_lock_cancellation_and_deadline_keep_plans_out_of_the_ledger(self):
        with h._SEARCH_LOCK, patch("viajante.flights.search_flights", side_effect=AssertionError):
            self.assertEqual(h.search_matrix_tool(**BASE)["mode"], "plan")
            with self.assertRaises(SearchInProgress):
                h.search_matrix_tool(**BASE, query_budget=2)
        control = SearchControl()

        def cancel(trips, **kwargs):
            page = _page(80)(trips, **kwargs)
            control.cancel.set()
            return page

        with (
            active(control),
            patch("viajante.flights.search_flights", side_effect=cancel),
            self.assertRaises(SearchCancelled),
        ):
            h.search_matrix_tool(**BASE, query_budget=1)
        self.assertFalse(h._SEARCH_LOCK.locked())
        self.assertFalse(h._CACHE)
        self.assertFalse(evidence.verify_answer("80 EUR")["searches"])
        with patch("viajante.flights.search_flights", side_effect=_page("deadline")):
            page = h.search_matrix_tool(**BASE, query_budget=1)
        self.assertEqual(page["remaining"], 4)
        self.assertEqual(page["error_code"], "deadline")
        self.assertFalse(h._CACHE)
