import _isolate  # noqa: F401
import random
import unittest
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from itertools import product
from unittest.mock import patch

from test_history import _State
from test_split import NOW, _offer, _ok, _segment
from viajante import evidence
from viajante import mcp_handlers as h
from viajante.combinations import _Ticket
from viajante.flight_evidence import _report_with_evidence
from viajante.meetup import MAX_RESULTS, _Arrival, _best, find_meetup
from viajante.models import FlightQuery, RoundTrip

DAY = date(*_isolate.FROZEN_TODAY) + timedelta(days=30)


def _out(origin, destination, *fares, adults=1):
    query = FlightQuery(origin, destination, DAY, adults=adults)
    return _ok(
        query,
        [
            _offer(price, [_segment(origin, destination, "06:00", arrival, on=DAY)])
            for price, arrival in fares
        ],
    )


def _rt(origin, *fares, on=DAY):
    back = on + timedelta(days=1)
    query = RoundTrip(origin, "CDG", on, back)
    packages = []
    for price, arrival, departure in fares:
        out = _offer(price, [_segment(origin, "CDG", "06:00", arrival, on=on)])
        inbound = _offer(price, [_segment("CDG", origin, departure, "17:00", on=back)])
        packages.append(replace(out, legs=out.legs + inbound.legs, completeness=None))
    return _ok(query, packages)


class MeetupTests(_State):
    def setUp(self):
        super().setUp()
        evidence.clear()
        self.addCleanup(evidence.clear)
        self.mad = _out("MAD", "CDG", (10, "10:00"))
        self.bcn = _out("BCN", "CDG", (20, "10:00"))

    def shop(self, *rows, currency="EUR", compact=False, unsearched=()):
        report = _report_with_evidence(
            rows, searched_at=NOW, locale="en", currency=currency, fetch_backend="sweep", fetch_ms=1
        )
        if unsearched:
            report = replace(
                report,
                coverage=replace(
                    report.coverage,
                    scope={"kind": "adaptive_one_way", "unsearched_queries": list(unsearched)},
                    complete=False,
                    strategy="heuristic",
                    stopping_reason="query_budget",
                ),
            )
        routes = []
        for row in rows:
            q = row.query
            route = f"{q.origin}-{q.destination}:{q.departure_date}"
            routes.append(route + f":{q.return_date}" if isinstance(q, RoundTrip) else route)
        h._CACHE.clear()
        with patch.object(h, "search_flights", return_value=report):
            result = h.search_flights_tool(
                routes,
                trip="rt" if isinstance(rows[0].query, RoundTrip) else "one-way",
                adults=rows[0].query.adults,
                currency=currency,
                incremental=True,
                compact=compact,
            )
        return result["result_id"]

    def test_cheapest_fares_do_not_meet_and_each_party_is_counted_once(self):
        a = self.shop(
            _out("MAD", "CDG", (1, "08:00"), (110.1, "10:00"), (110.1, "10:00"), adults=2),
            compact=True,
        )
        b = self.shop(_out("BCN", "CDG", (22.2, "10:30")))
        self.assertFalse(evidence.verify_answer("EUR 132.30")["ok"])
        with patch.object(h, "search_flights", side_effect=AssertionError):
            data = h.find_meetup_tool([a, b], max_arrival_gap_minutes=30)
        self.assertTrue(evidence.verify_answer("EUR 132.30")["ok"])
        self.assertEqual(
            (data["status"], data["completeness"], data["currency"]), ("ok", "complete", "EUR")
        )
        self.assertEqual(data["parties"]["MAD"]["adults"], 2)
        self.assertEqual(data["origins"], ["BCN", "MAD"])
        self.assertEqual(data["rejected_offers"], {"duplicate": 1})
        (meeting,) = data["meetups"]
        self.assertEqual((meeting["total"], meeting["arrival_gap_minutes"]), (132.3, 30))
        self.assertEqual(meeting["first_arrival_utc"], f"{DAY}T09:00:00Z")
        self.assertNotIn("shared_minutes", meeting)
        self.assertEqual([part["offer_index"] for part in meeting["parts"]], [0, 1])
        for part in meeting["parts"]:
            offer = evidence.referenced_flight({"evidence_id": part["evidence_id"]}, field="offer")
            self.assertEqual(offer["price"], part["price"])
        self.assertFalse(find_meetup([a, b], max_arrival_gap_minutes=29)["meetups"])

    def test_multiple_airports_rank_by_total_then_gap_before_top(self):
        ref = self.shop(
            self.mad,
            self.bcn,
            _out("MAD", "FCO", (5, "11:00"), (7, "10:45")),
            _out("BCN", "FCO", (25, "10:45")),
            _out("MAD", "ORY", (3, "11:00")),
        )
        data = find_meetup([ref], max_arrival_gap_minutes=20, top=1)
        self.assertTrue(data["truncated"])
        self.assertEqual(data["coverage"]["matched_destinations"], 2)
        self.assertEqual(
            data["coverage"]["unmatched"], [{"destination": "ORY", "missing_origins": ["BCN"]}]
        )
        self.assertEqual([m["destination"] for m in data["meetups"]], ["CDG"])
        second = find_meetup([ref], max_arrival_gap_minutes=20)["meetups"][1]
        self.assertEqual(
            (second["destination"], second["total"], second["arrival_gap_minutes"]), ("FCO", 30, 15)
        )

    def test_round_trip_package_is_indivisible_and_shared_time_is_inclusive(self):
        refs = [
            self.shop(_rt("MAD", (30, "10:00", "09:00"), (90, "10:00", "12:30"))),
            self.shop(_rt("BCN", (70, "11:00", "13:00"))),
        ]
        data = h.find_meetup_tool(refs, max_arrival_gap_minutes=60, min_shared_hours=25.5)
        (meeting,) = data["meetups"]
        self.assertEqual((meeting["total"], meeting["shared_minutes"]), (160, 1530))
        self.assertEqual(
            meeting["first_return_departure_utc"], f"{DAY + timedelta(days=1)}T11:30:00Z"
        )
        self.assertEqual(meeting["parts"][1]["offer_index"], 1)
        self.assertFalse(
            find_meetup(refs, max_arrival_gap_minutes=60, min_shared_hours=25.51)["meetups"]
        )

    def test_round_trips_always_require_positive_overlap_and_proven_return(self):
        mad = _rt("MAD", (30, "10:00", "09:00"))
        bcn = _rt("BCN", (70, "09:00", "13:00"), on=DAY + timedelta(days=1))
        refs = [self.shop(mad), self.shop(bcn)]
        self.assertFalse(find_meetup(refs, max_arrival_gap_minutes=1440)["meetups"])
        invalid = replace(mad.offers[0], legs=mad.offers[0].legs[:1])
        refs = [self.shop(_ok(mad.query, [invalid])), self.shop(_rt("BCN", (70, "10:00", "13:00")))]
        data = find_meetup(refs, max_arrival_gap_minutes=10)
        self.assertFalse(data["meetups"])
        self.assertEqual(data["rejected_offers"], {"evidence_unproven": 1})

    def test_filtered_unknown_and_unsearched_origins_never_disappear(self):
        empty = replace(_out("FCO", "CDG"), empty_reason="filtered_out")
        ref = self.shop(self.mad, self.bcn, empty)
        data = find_meetup([ref], max_arrival_gap_minutes=0)
        self.assertFalse(data["meetups"])
        self.assertEqual(data["coverage"]["empty_queries"][0]["empty_reason"], "filtered_out")
        self.assertEqual(data["coverage"]["unmatched"][0]["missing_origins"], ["FCO"])
        unknown = replace(_segment("FCO", "CDG", "06:00", "10:00", on=DAY), arrival_date=None)
        ref = self.shop(self.mad, self.bcn, _ok(empty.query, [_offer(8, [unknown])]))
        data = find_meetup([ref], max_arrival_gap_minutes=0)
        self.assertEqual(data["completeness"], "partial")
        self.assertFalse(data["meetups"])
        missing = {
            "origin": "FCO",
            "destination": "CDG",
            "departure_date": str(DAY),
            "empty_reason": "not_loaded",
        }
        ref = self.shop(self.mad, self.bcn, unsearched=[missing])
        data = find_meetup([ref], max_arrival_gap_minutes=0)
        self.assertEqual(data["origins"], ["BCN", "FCO", "MAD"])
        self.assertEqual(data["parties"]["FCO"], data["parties"]["MAD"])
        self.assertFalse(data["meetups"])
        self.assertEqual(data["completeness"], "partial")
        self.assertEqual(data["coverage"]["unsearched_queries"], [{"result_id": ref, **missing}])

    def test_invalid_or_incompatible_references(self):
        ref = self.shop(self.mad, self.bcn)
        for ids, reason in (
            ([ref, ref], "distinct searches"),
            ([self.shop(self.mad)], "distinct origin"),
            ([ref, self.shop(self.bcn, currency="USD")], "currency"),
            ([ref, self.shop(_out("BCN", "CDG", (50, "11:00"), adults=2))], "passenger counts"),
            ([ref, self.shop(_rt("MAD", (50, "11:00", "10:00")))], "round-trip"),
            (
                [
                    self.shop(
                        replace(self.mad, query=replace(self.mad.query, nearby_label="nearby")),
                        self.bcn,
                    )
                ],
                "nearby",
            ),
            ([ref] * (MAX_RESULTS + 1), "result_ids"),
            ([], "result_ids"),
            (ref, "result_ids"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                find_meetup(ids, max_arrival_gap_minutes=0)
        for args in (
            {"max_arrival_gap_minutes": True},
            {"max_arrival_gap_minutes": -1},
            {"top": 0},
            {"top": 51},
            {"min_shared_hours": float("nan")},
            {"min_shared_hours": 0},
        ):
            with self.assertRaises(ValueError):
                find_meetup([ref], **{"max_arrival_gap_minutes": 0, **args})
        evidence.clear()
        with self.assertRaisesRegex(ValueError, "recent search_flights"):
            find_meetup([ref], max_arrival_gap_minutes=0)

    def test_trillion_possible_groupings(self):
        origins = ["MAD", "BCN", "FCO", "MUC", "FRA", "VIE"]
        fares = [(100 - i, f"{8 + i // 60:02}:{i % 60:02}") for i in range(100)]
        ref = self.shop(*[_out(origin, "CDG", *fares) for origin in origins])
        data = find_meetup([ref], max_arrival_gap_minutes=0)
        self.assertEqual(data["coverage"]["eligible_offers"], 600)
        self.assertEqual(data["meetups"][0]["total"], 6)
        seventh = self.shop(_out("LIS", "CDG", (10, "08:00")))
        with self.assertRaisesRegex(ValueError, "distinct origin"):
            find_meetup([ref, seventh], max_arrival_gap_minutes=0)


class SweepTests(unittest.TestCase):
    def test_matches_small_exhaustive_search_with_ties(self):
        def score(selection):
            times = [a.ticket.arrival for a in selection]
            return sum(a.ticket.price for a in selection), max(times) - min(times), max(times)

        rng = random.Random(4)
        for size in range(2, 6):
            origins = [str(i) for i in range(size)]
            for shared in (None, 0, 1):
                for gap in (0, 30, 90):
                    pools = []
                    for origin in origins:
                        pool = []
                        for i in range(4):
                            arrival = NOW + timedelta(minutes=30 * rng.randrange(1, 6))
                            back = (
                                arrival + timedelta(minutes=30 * rng.randrange(1, 6))
                                if shared is not None
                                else None
                            )
                            ticket = _Ticket(
                                i,
                                str(i),
                                Decimal(rng.randrange(1, 4)),
                                NOW,
                                arrival,
                                "stamp",
                                False,
                                back,
                            )
                            pool.append(_Arrival(origin, "ref", 0, ticket))
                        pools.append(pool)
                    expected = []
                    for group in product(*pools):
                        value = score(group)
                        if value[1] > timedelta(minutes=gap):
                            continue
                        if shared is not None:
                            stay = min(a.ticket.return_departure for a in group) - value[2]
                            if stay <= timedelta() or stay < timedelta(hours=shared):
                                continue
                        expected.append(value)
                    best = _best([a for pool in pools for a in pool], origins, gap, shared or 0)
                    self.assertEqual(score(best) if best else None, min(expected, default=None))
