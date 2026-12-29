import _isolate  # noqa: F401
import unittest
from datetime import date, datetime, timedelta, timezone
from itertools import product
from operator import itemgetter
from unittest.mock import patch

from test_flights import card
from viajante import airports, matrix
from viajante.flight_evidence import _report_with_evidence
from viajante.flight_offers import _normalize_offer
from viajante.models import QueryFailure, QuerySuccess, RawJourneyLeg, SearchError, SearchErrorCode

START = date(*_isolate.FROZEN_TODAY) + timedelta(days=30)
SCALES = ((10, 20), (100, 200))


def plan_axes(origins, destinations):
    """Disjoint local codes, so the valid count is the full Cartesian product."""
    codes = [
        code
        for code in sorted(airports._by_code())
        if code.isascii()
        and airports.is_known_iata(code)
        and not airports.metro_members(code)
        and not airports.metro_of(code)
    ]
    return dict(
        origins=codes[:origins],
        destinations=codes[origins : origins + destinations],
        start=START,
        end=START + timedelta(days=30),
        nights=[2, 3, 7],
        currency="EUR",
        query_budget=0,
    )


def replay_pages():
    """Compare with a small, independently enumerated product, including a cut page."""
    origins = ("MAD", "MAD", "LHR", "BCN")
    destinations = ("BCN", "LHR", "LGW", "CDG", "BCN")
    stays = (2, 3, 2)
    days = [START + timedelta(days=i) for i in range(3)]
    reference = list(
        dict.fromkeys(
            (o, d, day.isoformat(), (day + timedelta(days=n)).isoformat())
            for day, n, d, o in product(days, stays, destinations, origins)
            if o != d and (o, d) != ("LHR", "LGW")
        )
    )
    args = dict(
        origins=origins,
        destinations=destinations,
        start=days[0],
        end=days[-1],
        nights=stays,
        currency="EUR",
    )
    sent = []
    emitted = []
    deferred = []
    cell_key = itemgetter("origin", "destination", "departure_date", "return_date")
    cut = SearchError(SearchErrorCode.DEADLINE, "Fixture stopped before sending")
    fixture = card(
        legs=(
            RawJourneyLeg("08:00", "09:00", "1 h", "Nonstop"),
            RawJourneyLeg("16:00", "17:00", "1 h", "Nonstop"),
        )
    )

    def fake_search(trips, *, currency, **kwargs):
        quota = 2 if not sent else len(trips)
        results = []
        for i, trip in enumerate(trips):
            if i >= quota:
                results.append(QueryFailure(trip, cut))
                continue
            sent.append(
                (
                    trip.origin,
                    trip.destination,
                    trip.departure_date.isoformat(),
                    trip.return_date.isoformat(),
                )
            )
            offer = _normalize_offer(fixture, 1, round_trip=trip)
            results.append(QuerySuccess(trip, 1, 1, (offer,)))
        return _report_with_evidence(
            results,
            searched_at=datetime(*_isolate.FROZEN_TODAY, tzinfo=timezone.utc),
            currency=currency,
            locale="en",
            fetch_backend="sweep",
            fetch_ms=0,
        )

    with patch("viajante.flights.search_flights", side_effect=fake_search) as shop:
        plan = matrix.search_matrix(**args)
        cursor = plan["next_cursor"]
        # A smaller second page must leave the other deferred cells on the cursor.
        budgets = [5, 1, 2] + [7] * len(reference)
        for page, budget in enumerate(budgets):
            if cursor is None:
                break
            result = matrix.search_matrix(**args, query_budget=budget, cursor=cursor)
            if page == 0:
                deferred = result["retry_indices"]
                if deferred != [2, 3, 4]:
                    raise AssertionError("The deadline must defer the last three cells")
            emitted.extend(
                (row["index"], cell_key(row)) for row in result["cells"] if row["price"] is not None
            )
            if len(result["cells"]) > budget or result["remaining"] != len(reference) - len(sent):
                raise AssertionError("Incorrect page size or remaining count")
            cursor = result["next_cursor"]
    if cursor or sent != reference or emitted != list(enumerate(reference)):
        raise AssertionError("Replay dropped, duplicated or reordered cells")
    return dict(
        requested=plan["matrix"]["requested"],
        duplicates=plan["matrix"]["duplicates"],
        excluded_routes=plan["matrix"]["excluded_routes"],
        reference=len(reference),
        pages=shop.call_count,
        deferred_indices=deferred,
        simulated_sends=len(sent),
        repeated_sends=len(sent) - len(set(sent)),
    )


class MatrixScaleTests(unittest.TestCase):
    def test_preview_skips_empty_columns_and_nonadjacent_metro_members(self):
        for origins, expected in (
            (["LHR", "LGW"], [("LHR", "MAD"), ("LGW", "MAD")]),
            (
                ["LHR", "BCN", "LGW", "CDG"],
                [("BCN", "LHR"), ("CDG", "LHR"), ("BCN", "LGW"), ("CDG", "LGW"), ("LHR", "MAD")],
            ),
        ):
            result = matrix.search_matrix(
                origins, ["LHR", "LGW", "MAD"], START, START, currency="EUR"
            )
            self.assertEqual([(r["origin"], r["destination"]) for r in result["preview"]], expected)

    def test_large_plans_are_local_and_preview_does_not_consume_cursor(self):
        with patch(
            "viajante.flights.search_flights", side_effect=AssertionError("unexpected shop")
        ):
            for n, m in SCALES:
                with self.subTest(origins=n, destinations=m):
                    axes = plan_axes(n, m)
                    plan = matrix.search_matrix(**axes)
                    self.assertEqual(plan["matrix"]["valid"], n * m * 31 * 3)
                    self.assertEqual(plan["matrix"]["allocated"], 0)
                    self.assertEqual(plan["remaining"], n * m * 31 * 3)
                    self.assertEqual([row["index"] for row in plan["preview"]], list(range(5)))
                    self.assertTrue(plan["next_cursor"])
                    again = matrix.search_matrix(**axes, cursor=plan["next_cursor"])
                    self.assertEqual(again["preview"], plan["preview"])
                    self.assertEqual(again["next_cursor"], plan["next_cursor"])

    def test_resume_matches_distinct_product_in_order(self):
        self.assertEqual(
            replay_pages(),
            dict(
                requested=180,
                duplicates=108,
                excluded_routes=18,
                reference=54,
                pages=10,
                deferred_indices=[2, 3, 4],
                simulated_sends=54,
                repeated_sends=0,
            ),
        )
