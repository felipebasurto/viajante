from __future__ import annotations

import _isolate  # noqa: F401
import json
import unittest
from datetime import datetime

from viajante.validate import validate_itinerary


def _segment(
    origin: str,
    destination: str,
    *,
    departure: str = "08:00",
    arrival: str = "10:00",
    airline: str = "Example Air",
    flight_number: str = "EA100",
) -> dict[str, object]:
    return {
        "origin": origin,
        "destination": destination,
        "departure": departure,
        "arrival": arrival,
        "airline": airline,
        "flight_number": flight_number,
    }


def _row(
    origin: str,
    destination: str,
    departure_date: str,
    *,
    evidence_id: str,
    price: float = 100.0,
    currency: str = "USD",
    segments: list[dict[str, object]] | None = None,
    checked_bags: int | None = 1,
    carry_on: int | None = 1,
    stops_count: int = 0,
    url_kind: str = "query",
) -> dict[str, object]:
    query = {
        "trip": "one-way",
        "origin": origin,
        "destination": destination,
        "departure_date": departure_date,
        "max_stops": 2,
        "adults": 1,
        "cabin": "economy",
    }
    offer = {
        "price": price,
        "currency": currency,
        "baggage_buffer": 0,
        "needs_bag_verify": checked_bags is None,
        "checked_bags": checked_bags,
        "carry_on": carry_on,
        "stops_count": stops_count,
        "legs": [
            {
                "departure": "08:00",
                "arrival": "10:00",
                "segments": segments or [],
                "layovers": [],
            }
        ],
        "evidence": {
            "evidence_id": evidence_id,
            "source": "google_flights",
            "query": dict(query),
            "currency": currency,
            "retrieved_at": "2026-09-17T10:00:00Z",
            "fetch_backend": "sweep",
            "query_url": "https://example.test/search",
            "offer_url": "https://example.test/search",
            "url_kind": url_kind,
        },
    }
    return {"status": "ok", "query": query, "offer": offer}


def _status(report, name: str) -> str:
    return next(check.status for check in report.checks if check.constraint == name)


class ValidateItineraryTests(unittest.TestCase):
    def test_segment_count_counts_segments_not_rows(self) -> None:
        first = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="one",
            segments=[_segment("JFK", "BOS"), _segment("BOS", "LHR")],
            stops_count=1,
        )
        second = _row(
            "LHR",
            "CDG",
            "2026-10-04",
            evidence_id="two",
            segments=[_segment("LHR", "AMS"), _segment("AMS", "CDG")],
            stops_count=1,
        )
        report = validate_itinerary(
            [first, second],
            {"max_segments": 4},
            currency="USD",
            now=datetime(2026, 9, 17, 10, 0, 0),
        )
        self.assertEqual(report.offer_row_count, 2)
        self.assertEqual(report.journey_leg_count, 2)
        self.assertEqual(report.segment_count, 4)
        self.assertEqual(_status(report, "max_segments"), "pass")

    def test_consecutive_same_operator_fails(self) -> None:
        row = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="same",
            segments=[
                _segment("JFK", "BOS", airline="Same Air"),
                _segment("BOS", "LHR", airline="Same Air"),
            ],
            stops_count=1,
        )
        report = validate_itinerary([row], {"no_consecutive_same_operator": True}, currency="USD")
        self.assertFalse(report.feasible)
        self.assertEqual(_status(report, "no_consecutive_same_operator"), "fail")

    def test_travel_window_rejects_proxy_date(self) -> None:
        row = _row(
            "JFK",
            "LHR",
            "2026-06-01",
            evidence_id="proxy",
            segments=[_segment("JFK", "LHR")],
        )
        report = validate_itinerary(
            [row],
            {"travel_start": "2026-09-01", "travel_end": "2026-10-15"},
            currency="USD",
        )
        self.assertFalse(report.feasible)
        self.assertEqual(_status(report, "travel_window"), "fail")

    def test_segment_clock_bounds_fail_early_and_late(self) -> None:
        row = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="clock",
            segments=[_segment("JFK", "LHR", departure="03:40", arrival="23:45")],
        )
        report = validate_itinerary(
            [row],
            {"depart_after": "07:00", "arrive_before": "23:30"},
            currency="USD",
        )
        self.assertEqual(_status(report, "depart_after"), "fail")
        self.assertEqual(_status(report, "arrive_before"), "fail")

    def test_clock_bounds_accept_the_search_grammar(self) -> None:
        row = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="clock-grammar",
            segments=[_segment("JFK", "LHR", departure="15:30", arrival="23:45")],
        )
        report = validate_itinerary(
            [row],
            {"depart_after": "3pm", "arrive_before": "11:50 pm"},
            currency="USD",
        )
        self.assertEqual(_status(report, "depart_after"), "pass")
        self.assertEqual(_status(report, "arrive_before"), "pass")

    def test_clock_bounds_use_the_journey_the_search_filters(self) -> None:
        connecting = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="connect",
            stops_count=1,
            segments=[
                _segment("JFK", "BOS", departure="15:00", arrival="16:30"),
                _segment("BOS", "LHR", departure="06:00", arrival="18:00"),
            ],
        )
        kept = validate_itinerary(
            [connecting],
            {"depart_after": "09:00", "arrive_before": "19:00"},
            currency="USD",
        )
        self.assertEqual(_status(kept, "depart_after"), "pass")
        self.assertEqual(_status(kept, "arrive_before"), "pass")
        early = validate_itinerary([connecting], {"depart_after": "16:00"}, currency="USD")
        self.assertEqual(_status(early, "depart_after"), "fail")

        packaged = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="rt-clock",
            segments=[_segment("JFK", "LHR", departure="15:00", arrival="18:00")],
        )
        packaged["query"]["trip"] = "rt"
        packaged["query"]["return_date"] = "2026-10-08"
        packaged["offer"]["evidence"]["query"] = dict(packaged["query"])
        packaged["offer"]["legs"] = [
            {
                "segments": [_segment("JFK", "LHR", departure="15:00", arrival="18:00")],
                "layovers": [],
            },
            {
                "segments": [_segment("LHR", "JFK", departure="06:00", arrival="09:00")],
                "layovers": [],
            },
        ]
        # The search applies both bounds to every journey of a package.
        round_trip = validate_itinerary(
            [packaged], {"depart_after": "09:00", "arrive_before": "18:00"}, currency="USD"
        )
        self.assertEqual(_status(round_trip, "depart_after"), "fail")
        self.assertEqual(_status(round_trip, "arrive_before"), "pass")
        packaged["offer"]["legs"][1]["segments"][0]["arrival"] = "19:00"
        late = validate_itinerary([packaged], {"arrive_before": "18:00"}, currency="USD")
        self.assertEqual(_status(late, "arrive_before"), "fail")

        later = _row(
            "LHR",
            "NRT",
            "2026-10-02",
            evidence_id="later",
            segments=[_segment("LHR", "NRT", departure="03:00", arrival="18:00")],
        )
        both = validate_itinerary([connecting, later], {"depart_after": "09:00"}, currency="USD")
        self.assertEqual(_status(both, "depart_after"), "fail")

    def test_fare_total_mismatch_fails(self) -> None:
        row = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="fare",
            price=88.0,
            segments=[_segment("JFK", "LHR")],
        )
        report = validate_itinerary([row], {"claimed_fare_total": 96.0}, currency="USD")
        self.assertEqual(report.fare_total, 88.0)
        self.assertEqual(_status(report, "fare_total"), "fail")

    def test_a_large_fare_mismatch_prints_in_full(self) -> None:
        row = _row("JFK", "LHR", "2026-10-01", evidence_id="fare", price=8765432.0)
        report = validate_itinerary([row], {"claimed_fare_total": 8765400}, currency="USD")
        detail = next(check.detail for check in report.checks if check.constraint == "fare_total")
        self.assertEqual(detail, "claimed 8765400; owned fares total 8765432")

    def test_unknown_evidence_does_not_hide_a_proven_failure(self) -> None:
        gap = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="gap",
            checked_bags=None,
            carry_on=None,
            segments=[_segment("JFK", "LHR", departure="", airline="")],
        )
        gap["offer"]["stops_count"] = None
        del gap["offer"]["evidence"]["url_kind"]
        broken = _row(
            "LHR",
            "CDG",
            "2026-10-04",
            evidence_id="broken",
            checked_bags=0,
            carry_on=0,
            stops_count=2,
            url_kind="none",
            segments=[
                _segment("LGW", "AMS", departure="05:00"),
                _segment("AMS", "BRU"),
                _segment("CRL", "CDG"),
            ],
        )
        # A detail card keeps only its longest layover.
        broken["offer"]["legs"][0]["layovers"] = [{"city": "Brussels", "hours": 10.0}]
        constraints = {
            "depart_after": "07:00",
            "max_stops": 1,
            "max_layover": 5,
            "bags": 1,
            "carry_on": 1,
            "no_airport_changes": True,
            "no_consecutive_same_operator": True,
            "require_reproducible": True,
        }
        report = validate_itinerary([gap, broken], constraints, currency="USD")
        self.assertEqual(set(report.violations), set(constraints))
        alone = validate_itinerary([gap], constraints, currency="USD")
        self.assertEqual(alone.violations, ())

        gap["offer"]["price"] = None
        other = _row("CDG", "NRT", "2026-10-06", evidence_id="gbp", currency="GBP")
        mixed = validate_itinerary([gap, broken, other], {})
        self.assertEqual(_status(mixed, "currency"), "fail")

    def test_non_finite_amounts_do_not_pass(self) -> None:
        nan_price = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="nan-price",
            price=float("nan"),
            segments=[_segment("JFK", "LHR")],
        )
        priced = validate_itinerary([nan_price], {}, currency="USD")
        self.assertEqual(_status(priced, "currency"), "unknown")
        self.assertIsNone(priced.feasible)
        self.assertIsNone(priced.fare_total)

        infinite = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="inf-price",
            price=float("inf"),
            segments=[_segment("JFK", "LHR")],
        )
        infinite_report = validate_itinerary([infinite], {}, currency="USD")
        self.assertEqual(_status(infinite_report, "currency"), "unknown")

        layover = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="nan-layover",
            stops_count=1,
            segments=[
                _segment("JFK", "BOS"),
                _segment("BOS", "LHR"),
            ],
        )
        layover["offer"]["legs"][0]["layovers"] = [{"hours": float("nan")}]
        report = validate_itinerary([layover], {"min_layover": 1, "max_layover": 4}, currency="USD")
        self.assertEqual(_status(report, "min_layover"), "unknown")
        self.assertEqual(_status(report, "max_layover"), "unknown")
        self.assertIsNone(report.feasible)

        owned = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="nan-claim",
            segments=[_segment("JFK", "LHR")],
        )
        for claimed in (float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                validate_itinerary([owned], {"claimed_fare_total": claimed}, currency="USD")
        poisoned = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="nan-buffer",
            segments=[_segment("JFK", "LHR")],
        )
        poisoned["offer"]["baggage_buffer"] = float("nan")
        with self.assertRaises(ValueError):
            validate_itinerary([poisoned], {}, currency="USD")

    def test_missing_segments_yields_unknown_segment_checks(self) -> None:
        row = _row("JFK", "LHR", "2026-10-01", evidence_id="aggregate")
        report = validate_itinerary(
            [row],
            {
                "max_segments": 4,
                "no_consecutive_same_operator": True,
                "depart_after": "07:00",
            },
            currency="USD",
        )
        self.assertIsNone(report.segment_count)
        self.assertIsNone(report.feasible)
        self.assertEqual(_status(report, "max_segments"), "unknown")
        self.assertEqual(_status(report, "no_consecutive_same_operator"), "unknown")
        self.assertEqual(_status(report, "depart_after"), "unknown")

    def test_error_leg_fails_evidence(self) -> None:
        row = {
            "status": "error",
            "query": {"origin": "JFK", "destination": "LHR", "departure_date": "2026-10-01"},
            "error": {"code": "blocked", "message": "blocked"},
        }
        report = validate_itinerary([row], {}, currency="USD")
        self.assertFalse(report.feasible)
        self.assertEqual(_status(report, "evidence"), "fail")
        detail = next(check.detail for check in report.checks if check.constraint == "evidence")
        self.assertIn("legs[0]", detail)
        self.assertIn("'error'", detail)
        self.assertIn("status 'ok'", detail)

    def test_query_mutation_fails_binding(self) -> None:
        row = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="bound",
            segments=[_segment("JFK", "LHR")],
        )
        row["query"]["departure_date"] = "2026-10-02"
        report = validate_itinerary([row], {}, currency="USD")
        self.assertEqual(_status(report, "query_binding"), "fail")

    def test_mixed_currency_omits_total(self) -> None:
        first = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="usd",
            currency="USD",
            segments=[_segment("JFK", "LHR")],
        )
        second = _row(
            "LHR",
            "CDG",
            "2026-10-04",
            evidence_id="gbp",
            currency="GBP",
            segments=[_segment("LHR", "CDG")],
        )
        report = validate_itinerary([first, second], {})
        self.assertIsNone(report.currency)
        self.assertIsNone(report.fare_total)
        self.assertEqual(_status(report, "currency"), "fail")

    def test_offer_currency_cannot_differ_from_evidence(self) -> None:
        row = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="currency-bound",
            currency="USD",
            segments=[_segment("JFK", "LHR")],
        )
        row["offer"]["currency"] = "GBP"
        report = validate_itinerary([row], {})
        self.assertIsNone(report.fare_total)
        self.assertEqual(_status(report, "currency"), "fail")

    def test_needs_bag_verify_is_unknown_for_bags(self) -> None:
        row = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="bags",
            checked_bags=None,
            segments=[_segment("JFK", "LHR")],
        )
        report = validate_itinerary([row], {"bags": 1}, currency="USD")
        self.assertEqual(_status(report, "bags"), "unknown")
        self.assertIsNone(report.feasible)

    def test_partial_itinerary_keeps_segment_cap_unknown(self) -> None:
        first = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="partial-one",
            segments=[_segment("JFK", "LHR")],
        )
        second = _row(
            "LHR",
            "CDG",
            "2026-10-04",
            evidence_id="partial-two",
            segments=[_segment("LHR", "CDG")],
        )
        report = validate_itinerary(
            [first, second],
            {"required_leg_count": 3, "max_segments": 18},
            currency="USD",
        )
        self.assertEqual(_status(report, "required_leg_count"), "fail")
        self.assertEqual(_status(report, "max_segments"), "unknown")

    def test_comparative_savings_without_evidence_is_unknown(self) -> None:
        row = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="comparison",
            segments=[_segment("JFK", "LHR")],
        )
        report = validate_itinerary([row], {"minimum_savings": 200}, currency="USD")
        self.assertEqual(_status(report, "minimum_savings"), "unknown")

    def test_empty_selection_does_not_pass(self) -> None:
        report = validate_itinerary(
            [],
            {
                "depart_after": "09:00",
                "arrive_before": "18:00",
                "max_segments": 2,
                "max_stops": 1,
                "min_layover": 1,
                "max_layover": 4,
                "bags": 1,
                "carry_on": 1,
                "no_airport_changes": True,
                "no_overnight": True,
                "no_consecutive_same_operator": True,
                "require_reproducible": True,
                "travel_start": "2026-10-01",
                "travel_end": "2026-10-15",
            },
            currency="USD",
        )
        self.assertIsNone(report.feasible)
        passed = [check.constraint for check in report.checks if check.status == "pass"]
        self.assertEqual(passed, [])

    def test_route_break_fails(self) -> None:
        first = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="route-one",
            segments=[_segment("JFK", "LHR")],
        )
        second = _row(
            "CDG",
            "NRT",
            "2026-10-04",
            evidence_id="route-two",
            segments=[_segment("CDG", "NRT")],
        )
        report = validate_itinerary([first, second], {}, currency="USD")
        self.assertEqual(_status(report, "route_continuity"), "fail")

    def test_relaxations_are_separate_from_scenario(self) -> None:
        row = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="relaxed",
            segments=[_segment("JFK", "LHR")],
        )
        report = validate_itinerary(
            [row],
            {
                "travel_start": "2026-10-01",
                "travel_end": "2026-10-02",
                "relaxations": [{"constraint": "travel_start", "from": "2026-09-01"}],
            },
            currency="USD",
        )
        self.assertNotIn("relaxations", report.scenario)
        self.assertEqual(report.relaxations[0]["constraint"], "travel_start")

    def test_schema_v2_shape_is_json_serialisable(self) -> None:
        row = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="json",
            segments=[_segment("JFK", "LHR")],
        )
        data = validate_itinerary([row], {}, currency="USD").to_dict()
        self.assertEqual(data["schema_version"], 2)
        self.assertEqual(
            set(data),
            {
                "schema_version",
                "validated_at",
                "scenario",
                "relaxations",
                "feasible",
                "currency",
                "fare_total",
                "ranked_total",
                "offer_row_count",
                "journey_leg_count",
                "segment_count",
                "trip_span_days",
                "violations",
                "unknown",
                "checks",
                "legs",
            },
        )
        self.assertNotIn("price_eur", json.dumps(data))

    def test_missing_provenance_stays_unknown(self) -> None:
        row = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="owned",
            segments=[_segment("JFK", "LHR")],
        )
        del row["offer"]["evidence"]["evidence_id"]
        report = validate_itinerary([row], {}, currency="USD")
        self.assertEqual(_status(report, "evidence"), "unknown")
        self.assertIsNone(report.feasible)

        owned = _row(
            "JFK",
            "LHR",
            "2026-10-01",
            evidence_id="owned",
            segments=[_segment("JFK", "LHR")],
        )
        reproducible = validate_itinerary([owned], {"require_reproducible": True}, currency="USD")
        self.assertEqual(_status(reproducible, "require_reproducible"), "pass")
        self.assertTrue(reproducible.feasible)

        for kind in (None, "query"):
            bare = _row(
                "JFK",
                "LHR",
                "2026-10-01",
                evidence_id="bare",
                segments=[_segment("JFK", "LHR")],
            )
            if kind is None:
                del bare["offer"]["evidence"]["url_kind"]
            else:
                bare["offer"]["evidence"]["url_kind"] = kind
                bare["offer"]["evidence"]["query_url"] = None
            checked = validate_itinerary([bare], {"require_reproducible": True}, currency="USD")
            self.assertEqual(
                _status(checked, "require_reproducible"),
                "unknown" if kind is None else "fail",
            )
            self.assertIs(checked.feasible, None if kind is None else False)

    def test_no_overnight_reads_dates_or_layover_hours(self) -> None:
        day, after = "2026-12-01", "2026-12-02"

        def check(arrived=None, left=None, hours=None, *, dep="12:00", hub="BOS", stops=1):
            inbound = {**_segment("JFK", "BOS"), "arrival_date": arrived}
            outbound = {**_segment(hub, "LAX", departure=dep), "departure_date": left}
            row = _row(
                "JFK", "LAX", day, evidence_id="n", segments=[inbound, outbound], stops_count=stops
            )
            if hours is not None:
                row["offer"]["legs"][0]["layovers"] = [{"city": "Boston", "hours": hours}]
            return _status(validate_itinerary([row], {"no_overnight": True}), "no_overnight")

        self.assertEqual(check(day, day), "pass")
        self.assertEqual(check(day, after), "fail")
        self.assertEqual(check(hours=2.0), "pass")
        self.assertEqual(check(hours=26.0), "fail")
        self.assertEqual(check(dep="08:00"), "fail")
        for unproven in (
            check(),
            check(day),
            check(after, day, 2.0),
            check(day, day, dep="08:00"),
            check(day, "soon", 2.0),
            check(hours=12.0),
            check(hours=0.5),
            check(hours="2"),
            check(day, day, 2.0, hub="MHT"),
            check(day, day, stops=2),
        ):
            self.assertEqual(unproven, "unknown")

    def test_unknown_constraint_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsupported itinerary constraints"):
            validate_itinerary([], {"optimal": True}, currency="USD")


if __name__ == "__main__":
    unittest.main()
