"""Offline tests for the home-airport deal search, its filters and its seen state."""

from __future__ import annotations

import _isolate  # noqa: F401
import contextlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from test_recommend import make
from viajante import mcp_handlers
from viajante.airports import route_distance_km
from viajante.cli import main
from viajante.control import SearchControl, active
from viajante.deals import SEEN_FILE, default_start, search_deals
from viajante.deals_cli import _print_deal
from viajante.evidence import find_offer, verify_answer
from viajante.feeds import FeedError
from viajante.flights import search_flights
from viajante.history import ENV_RECORD
from viajante.models import (
    ExploreDestination,
    ExploreReport,
    FlightQuery,
    PriceInsight,
    QueryFailure,
    QuerySuccess,
    SearchError,
    SearchErrorCode,
    SearchReport,
)
from viajante.profile import update_profile

START = default_start(date.today())
NOW = datetime(2026, 11, 1, 9, tzinfo=timezone.utc)
FEED = "https://example.com/deals.xml?token=secret"
BLOCKED = SearchError(SearchErrorCode.BLOCKED, "paused", rate_limited=True)


class DealTests(unittest.TestCase):
    """Explore lists ``explored``; a live check answers from ``live`` (a price or an error)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.seen = Path(tmp.name) / SEEN_FILE
        self.explored: dict[str, float | None] = {"LHR": 200.0, "NRT": 400.0, "BOS": 40.0}
        self.live: dict[str, float | SearchError] = {"LHR": 210.0, "NRT": 390.0, "BOS": 40.0}
        self.by_day: dict[date, float | SearchError] = {}
        self.explore_error: SearchError | None = None
        self.typical: tuple[float, float] | None = None
        self.checked: list[tuple[str, str, date]] = []
        self.explores: list[dict] = []
        for item in (
            patch.dict(os.environ, {"VIAJANTE_STATE_DIR": tmp.name}),
            patch("viajante.deals.search_explore", self._explore),
            patch("viajante.deals.search_flights", self._flights),
        ):
            item.start()
            self.addCleanup(item.stop)
        os.environ.pop(ENV_RECORD, None)

    def _explore(self, origin, start, **kwargs) -> ExploreReport:
        self.explores.append({"origin": origin, **kwargs})
        rows = tuple(
            ExploreDestination(iata=code, city=code, country="", price=price)
            for code, price in self.explored.items()
            if (route_distance_km((origin, code)) or 0) >= (kwargs["min_distance_km"] or 0)
        )
        return ExploreReport(
            searched_at=NOW,
            currency="USD",
            origin=origin,
            start_date=start,
            days=1,
            destinations=() if self.explore_error else rows[: kwargs["top"]],
            fetch_backend="explore",
            error=self.explore_error,
        )

    def _flights(self, trips, *, currency, **_options) -> SearchReport:
        rows = []
        for trip in trips:
            query = getattr(trip, "outbound", trip)
            self.checked.append((query.origin, query.destination, query.departure_date))
            answer = self.by_day.get(query.departure_date, self.live[query.destination])
            if isinstance(answer, SearchError):
                rows.append(QueryFailure(query, answer))
                continue
            insight = None
            if self.typical:
                insight = PriceInsight("low", None, self.typical, "USD", "Prices are low")
            rows.append(
                QuerySuccess(
                    query, 1, 1, (make(price=answer, currency=currency),), price_insight=insight
                )
            )
        return SearchReport(searched_at=NOW, queries=tuple(rows), currency=currency)

    def run_deals(self, *args, **kwargs) -> dict:
        kwargs.setdefault("origins", ["JFK"])
        return search_deals(*args, **kwargs)

    def routes(self, rows) -> list[str]:
        return [row["destination"] for row in rows]

    def test_a_deal_carries_the_live_price_and_every_filter_is_proven(self) -> None:
        result = self.run_deals(min_distance_km=3000, max_price=300)
        self.assertEqual(self.routes(result["new_deals"]), ["LHR"])
        deal = result["new_deals"][0]
        self.assertEqual((deal["price"], deal["verified"]), (210.0, True))
        self.assertEqual(deal["price_per_km"], round(210 / deal["distance_km"], 4))
        self.assertIsNone(deal["below_typical_low_pct"])
        self.assertEqual(self.explores[0]["min_distance_km"], 3000)
        self.assertNotIn("NRT", {row[1] for row in self.checked})
        self.assertEqual((result["status"], result["completeness"]), ("ok", "complete"))
        self.assertIsNotNone(find_offer(deal["evidence_id"], 210.0, "USD"))
        self.assertTrue(verify_answer("JFK to LHR for 210 USD")["ok"])

    def test_origins_and_filters_fall_back_to_the_profile(self) -> None:
        with self.assertRaisesRegex(ValueError, "no home airport saved"):
            search_deals()
        update_profile({"home_airports": ["JFK"], "currency": "USD", "max_price_per_km": 0.037})
        self.assertEqual(self.routes(search_deals()["new_deals"]), ["NRT"])
        with self.assertRaisesRegex(ValueError, "saved max_price_per_km is in USD"):
            search_deals(currency="JPY")

    def test_below_typical_needs_the_page_range(self) -> None:
        self.assertEqual(self.run_deals(min_below_typical_pct=10)["empty_reason"], "filtered_out")
        self.typical = (300.0, 500.0)
        result = self.run_deals(min_below_typical_pct=10)
        self.assertEqual(sorted(self.routes(result["new_deals"])), ["BOS", "LHR"])
        self.assertEqual(result["new_deals"][0]["below_typical_low_pct"], 30.0)

    def test_below_typical_checks_the_original_same_currency_range(self) -> None:
        self.explored = {"LHR": 200.0}
        self.typical = (300.0, 500.0)
        self.live["LHR"] = 240.10
        self.assertEqual(self.run_deals()["new_deals"][0]["below_typical_low_pct"], 20.0)
        self.assertEqual(self.run_deals(min_below_typical_pct=20)["new_deals"], [])
        self.live["LHR"] = 240.0
        self.assertEqual(len(self.run_deals(min_below_typical_pct=20)["new_deals"]), 1)
        self.assertEqual(self.run_deals(min_below_typical_pct=20, currency="EUR")["new_deals"], [])

    def test_price_per_km_checks_both_explore_and_live_prices_before_rounding(self) -> None:
        distance = route_distance_km(("JFK", "LHR"))
        assert distance
        cap = distance / 20
        self.explored = {"LHR": cap + 0.01}
        self.assertEqual(self.run_deals(max_price_per_km=0.05)["new_deals"], [])
        self.assertEqual(self.checked, [])
        self.explored["LHR"] = cap
        self.live["LHR"] = cap + 0.01
        self.assertEqual(self.run_deals(max_price_per_km=0.05)["new_deals"], [])
        self.assertEqual(len(self.checked), 1)
        self.live["LHR"] = cap
        deal = self.run_deals(max_price_per_km=0.05)["new_deals"][0]
        self.assertEqual(deal["price_per_km"], 0.05)

    def test_a_drop_is_read_from_the_log_the_live_check_writes(self) -> None:
        self.explored = {"LHR": 200.0}

        def recorded(trips, **options):
            report = self._flights(trips, currency="USD")
            with (
                patch("viajante.flights._run_search", return_value=report),
                patch("viajante.flights.GoogleFlightsHttpSource"),
            ):
                return search_flights(trips, **options)

        with (
            patch.dict(os.environ, {ENV_RECORD: "1"}),
            patch("viajante.deals.search_flights", recorded),
        ):
            self.live["LHR"] = 300.0
            self.assertEqual(self.run_deals(min_drop_pct=20)["new_deals"], [])
            with patch.dict(os.environ, {ENV_RECORD: "0"}):
                self.live["LHR"] = 240.10
                self.assertEqual(self.run_deals(min_drop_pct=20)["new_deals"], [])
                self.live["LHR"] = 240.0
                self.assertEqual(len(self.run_deals(min_drop_pct=20)["new_deals"]), 1)
            self.live["LHR"] = 210.0
            deal = self.run_deals(min_drop_pct=20)["new_deals"][0]
        self.assertEqual((deal["prior_low"], deal["drop_from_prior_low_pct"]), (300.0, 30.0))

    def test_a_feed_only_suggests_the_route(self) -> None:
        self.live["SIN"] = 700.0
        body = b"<rss><channel><item><title>JFK-SIN $1</title></item></channel></rss>"
        with patch("viajante.deals.fetch_feed", return_value=body):
            result = self.run_deals(explore=False, rss=[FEED])
        self.assertEqual(self.checked, [("JFK", "SIN", START)])
        self.assertEqual(result["new_deals"][0]["price"], 700.0)
        self.assertNotIn("secret", json.dumps(result))

    def test_a_failed_feed_does_not_stop_explore(self) -> None:
        with patch("viajante.deals.fetch_feed", side_effect=FeedError("HTTP 500")):
            result = self.run_deals(rss=[FEED])
        self.assertEqual(len(result["new_deals"]), 3)
        self.assertEqual(result["coverage"]["sources"][0]["status"], "error")
        self.assertEqual((result["status"], result["completeness"]), ("ok", "partial"))

    def test_a_partial_explore_page_counts_when_its_fare_decides(self) -> None:
        self.explored = {"LHR": 200.0}
        gap = QueryFailure(
            FlightQuery("JFK", "LHR", START),
            SearchError(SearchErrorCode.CARDS_UNPARSED, "1 of 2 itinerary cards parsed."),
        )

        def explore(*args, **kwargs) -> ExploreReport:
            return replace(self._explore(*args, **kwargs), page_errors=(gap,))

        with patch("viajante.deals.search_explore", explore):
            kept = self.run_deals(verify=False)
            capped = self.run_deals(max_price=100)
            checked = self.run_deals()
        keys = ("status", "completeness", "empty_reason", "error_code")
        self.assertEqual(
            tuple(kept[key] for key in keys), ("ok", "partial", None, "cards_unparsed")
        )
        self.assertEqual(
            tuple(capped[key] for key in keys),
            ("failed", "partial", "not_loaded", "cards_unparsed"),
        )
        self.assertEqual(tuple(checked[key] for key in keys), ("ok", "complete", None, None))

    def test_a_block_sends_no_check(self) -> None:
        self.explore_error = BLOCKED
        result = self.run_deals(origins=["JFK", "BOS"], currency="USD")
        self.assertEqual((len(self.explores), self.checked), (1, []))
        self.assertEqual((result["status"], result["empty_reason"]), ("rate_limited", "not_loaded"))

    def test_a_block_without_a_cooldown_sends_no_check(self) -> None:
        paused = QueryFailure(
            FlightQuery("JFK", "CDG", START), SearchError(SearchErrorCode.BLOCKED, "paused")
        )

        def explore(*args, **kwargs) -> ExploreReport:
            return replace(self._explore(*args, **kwargs), pricing_errors=(paused,))

        with patch("viajante.deals.search_explore", explore):
            result = self.run_deals(origins=["JFK", "BOS"], currency="USD")
        self.assertEqual((len(self.explores), self.checked), (1, []))
        self.assertEqual((result["status"], result["empty_reason"]), ("blocked", "not_loaded"))
        coverage = result["coverage"]
        self.assertEqual(coverage["sources"][1]["reason"], "blocked")
        self.assertEqual({row["reason"] for row in coverage["unsearched"]}, {"blocked"})
        self.assertTrue(self.explores[0]["stop_on_block"])

    def test_the_budget_covers_pricing_and_checks(self) -> None:
        self.run_deals(query_budget=5)
        self.assertEqual(self.explores[0]["top"], 2)
        self.assertEqual(len(self.checked), 2)
        with self.assertRaisesRegex(ValueError, "use at least 4"):
            self.run_deals(query_budget=2, days=3)

    def test_the_cheapest_departure_day_wins(self) -> None:
        self.explored = {"LHR": 200.0}
        result = self.run_deals(days=3)
        self.assertEqual([row[2] for row in self.checked], [START + timedelta(n) for n in range(3)])
        self.assertEqual(len(result["new_deals"]), 1)

    def overlapping(self, *, starts=(0, 2), **kwargs) -> dict:
        items = "".join(
            f"<item><title>JFK-LHR {START + timedelta(days=n)}</title></item>" for n in starts
        )
        body = f"<rss><channel>{items}</channel></rss>".encode()
        kwargs.setdefault("explore", False)
        kwargs.setdefault("query_budget", 6)
        self.checked.clear()
        with patch("viajante.deals.fetch_feed", return_value=body):
            return self.run_deals(days=3, rss=[FEED], **kwargs)

    def test_overlapping_windows_check_and_alert_each_departure_once(self) -> None:
        shared = START + timedelta(days=2)
        self.by_day = {shared: 150.0}
        result = self.overlapping(since_last=True, nights=4)
        self.assertEqual([x[2] for x in self.checked], [START + timedelta(n) for n in range(5)])
        self.assertEqual(result["coverage"]["queries_used"], 5)
        self.assertEqual(len(result["new_deals"]), 1)
        deal = result["new_deals"][0]
        self.assertEqual(deal["departure_date"], shared.isoformat())
        self.assertEqual(deal["return_date"], (shared + timedelta(days=4)).isoformat())
        self.assertEqual(deal["sources"], ["rss"])
        seen = json.loads(self.seen.read_text(encoding="utf-8"))["deals"]
        self.assertEqual(list(seen), [f"JFK-LHR:{shared}:4:USD"])
        again = self.overlapping(since_last=True, nights=4, starts=(1,))
        self.assertEqual(again["new_deals"], [])
        self.assertEqual(len(again["skipped_seen"]), 1)
        moved = START + timedelta(days=1)
        self.by_day[moved] = 149.0
        changed = self.overlapping(since_last=True, nights=4, dry_run=True)
        self.assertEqual([d["departure_date"] for d in changed["new_deals"]], [moved.isoformat()])
        self.assertEqual(len(changed["skipped_seen"]), 1)
        self.assertEqual(json.loads(self.seen.read_text(encoding="utf-8"))["deals"], seen)

    def test_overlapping_windows_spend_only_the_incremental_budget(self) -> None:
        self.by_day = {START: 120.0, START + timedelta(days=4): 130.0}
        exact = self.overlapping(query_budget=5)
        self.assertEqual([d["price"] for d in exact["new_deals"]], [120.0, 130.0])
        self.assertEqual((len(self.checked), exact["coverage"]["queries_used"]), (5, 5))
        self.assertEqual(exact["coverage"]["unsearched"], [])
        short = self.overlapping(query_budget=4)
        self.assertEqual([d["price"] for d in short["new_deals"]], [120.0])
        self.assertEqual((len(self.checked), short["coverage"]["queries_used"]), (3, 3))
        self.assertEqual(short["coverage"]["unsearched"][0]["reason"], "query_budget")
        self.assertEqual(short["completeness"], "partial")

    def test_shared_errors_and_filters_count_once(self) -> None:
        shared = START + timedelta(days=2)
        self.by_day[shared] = SearchError(SearchErrorCode.FETCH_FAILED, "failed")
        result = self.overlapping()
        self.assertEqual(len(result["verification_errors"]), 1)
        self.assertEqual(result["completeness"], "partial")
        self.assertEqual(len(result["new_deals"]), 2)
        self.by_day[shared] = 300.0
        result = self.overlapping(max_price=250.0)
        self.assertEqual(result["coverage"]["filtered_out"], {"max_price": 1})

    def test_a_shared_winner_retains_both_sources(self) -> None:
        self.by_day[START + timedelta(days=2)] = 150.0
        self.explored = {"LHR": 200.0}
        result = self.overlapping(starts=(2,), explore=True, query_budget=8)
        self.assertEqual(len(self.checked), 5)
        self.assertEqual(result["coverage"]["queries_used"], 6)
        self.assertEqual([d["sources"] for d in result["new_deals"]], [["rss", "explore"]])

    def test_tied_fares_follow_each_windows_date_order(self) -> None:
        result = self.overlapping(starts=(2, 0), query_budget=5)
        self.assertEqual([(x[2] - START).days for x in self.checked], [2, 3, 4, 0, 1])
        self.assertEqual(
            [d["departure_date"] for d in result["new_deals"]],
            [(START + timedelta(days=2)).isoformat(), START.isoformat()],
        )

    def test_since_last_reports_once_until_a_real_drop_or_expiry(self) -> None:
        self.explored = {"LHR": 200.0}
        self.assertEqual(len(self.run_deals(since_last=True, dry_run=True)["new_deals"]), 1)
        self.assertFalse(self.seen.exists())
        self.assertEqual(len(self.run_deals(since_last=True)["new_deals"]), 1)
        self.live["LHR"] = 200.0
        again = self.run_deals(since_last=True)
        self.assertEqual((again["new_deals"], again["status"]), ([], "ok"))
        self.assertEqual(again["skipped_seen"][0]["alerted_price"], 210.0)
        self.live["LHR"] = 189.0
        self.assertEqual(len(self.run_deals(since_last=True)["new_deals"]), 1)
        data = json.loads(self.seen.read_text(encoding="utf-8"))
        for row in data["deals"].values():
            row["expires_at"] = "2020-01-01T00:00:00Z"
        self.seen.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(len(self.run_deals(since_last=True)["new_deals"]), 1)

    def test_failed_and_unverified_checks_leave_the_seen_state_alone(self) -> None:
        self.live = dict.fromkeys(self.live, BLOCKED)
        result = self.run_deals(since_last=True)
        self.assertEqual(len(result["verification_errors"]), 3)
        self.assertEqual(result["status"], "rate_limited")
        result = self.run_deals(since_last=True, verify=False)
        self.assertEqual({deal["verified"] for deal in result["new_deals"]}, {False})
        self.assertFalse(self.seen.exists())

    def test_since_last_accepts_exactly_ten_percent_on_fractional_prices(self) -> None:
        self.explored = {"LHR": 100.60}
        self.live["LHR"] = 100.60
        self.run_deals(since_last=True)
        self.live["LHR"] = 90.55
        self.assertEqual(self.run_deals(since_last=True)["new_deals"], [])
        self.live["LHR"] = 90.54
        self.assertEqual(len(self.run_deals(since_last=True)["new_deals"]), 1)

    def test_unreadable_seen_state_fails_before_any_search(self) -> None:
        self.seen.write_text("{", encoding="utf-8")
        result = mcp_handlers.search_deals_tool(["JFK"], since_last=True)
        self.assertEqual((result["status"], result["error_code"]), ("failed", "state_unreadable"))
        self.assertEqual(self.explores, [])

    def test_an_expired_deadline_reports_the_feed_as_unfinished(self) -> None:
        with active(SearchControl(deadline_seconds=0.000001)):
            result = self.run_deals(explore=False, rss=[FEED])
        self.assertEqual((result["status"], result["error_code"]), ("timeout", "deadline"))

    def test_cli_is_silent_only_when_it_looked_and_found_nothing_new(self) -> None:
        def cli(*extra: str) -> tuple[int, str, str]:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(["deals", "--origin", "JFK", "--json", "--since-last", *extra])
            return code, out.getvalue(), err.getvalue()

        code, out, _err = cli("--quiet-when-empty")
        self.assertEqual((code, len(json.loads(out)["new_deals"])), (0, 3))
        self.assertEqual(cli("--quiet-when-empty"), (0, "", ""))
        self.explore_error = BLOCKED
        code, out, err = cli("--quiet-when-empty")
        self.assertEqual((code, out), (0, ""))
        self.assertIn("rate_limited", err)
        # One live check is blocked while the others answer with fares already reported.
        self.explore_error = None
        self.live["NRT"] = BLOCKED
        code, out, err = cli("--quiet-when-empty")
        self.assertEqual((code, out), (0, ""))
        self.assertTrue(err.startswith("ok: "))

    def test_cli_prints_large_fares_in_full(self) -> None:
        deal = {
            **self.run_deals()["new_deals"][0],
            "price": 8765432.0,
            "currency": "IDR",
            "price_per_km": 12345.6789,
        }
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _print_deal(deal)
        self.assertIn("8765432 IDR", out.getvalue())
        self.assertIn("12345.6789/km", out.getvalue())

    def test_cli_names_a_source_that_failed_while_the_rest_answered(self) -> None:
        def cli() -> tuple[int, str, str]:
            out, err = io.StringIO(), io.StringIO()
            argv = ["deals", "--origin", "JFK", "--rss", FEED, "--since-last"]
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main([*argv, "--quiet-when-empty", "--json"])
            return code, out.getvalue(), err.getvalue()

        with patch("viajante.deals.fetch_feed", side_effect=FeedError("HTTP 500")):
            cli()
            code, out, err = cli()
        self.assertEqual((code, out), (0, ""))
        self.assertIn("HTTP 500", err)
        self.assertNotIn("secret", err)
        feed = b"<rss><channel><item><title>JFK-LHR</title></item></channel></rss>"
        self.explore_error = SearchError(SearchErrorCode.MARKUP_DRIFT, "catalog unreadable")
        with patch("viajante.deals.fetch_feed", return_value=feed):
            self.assertEqual(cli(), (0, "", "explore JFK failed: catalog unreadable\n"))


if __name__ == "__main__":
    unittest.main()
