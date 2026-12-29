import _isolate  # noqa: F401
import unittest
from dataclasses import replace
from datetime import date, timedelta

from viajante.flight_time import (
    matches_trip_window,
    meets_min_stay,
    stay_minutes,
    validate_trip_window,
)
from viajante.models import FlightOffer, RawJourneyLeg, RawSegment, RoundTrip
from viajante.validate import validate_itinerary

DAY = timedelta(days=1)
YEAR = date(*_isolate.FROZEN_TODAY).year + 1


def _sunday_on_or_before(day):
    return day - timedelta(days=(day.weekday() + 1) % 7)


SPRING = _sunday_on_or_before(date(YEAR, 3, 14))
FALL = _sunday_on_or_before(date(YEAR, 11, 7))


def _package(back=SPRING, *, outbound=None, inbound=None):
    trip = RoundTrip("LHR", "JFK", back - DAY, back)
    first = RawSegment(
        "LHR",
        "JFK",
        "15:00",
        "18:00",
        departure_date=back - DAY,
        arrival_date=back - DAY,
        departure_timezone="Europe/London",
        arrival_timezone="America/New_York",
    )
    last = RawSegment(
        "JFK",
        "LHR",
        "18:00",
        "06:00",
        departure_date=back,
        arrival_date=back + DAY,
        departure_timezone="America/New_York",
        arrival_timezone="Europe/London",
    )
    legs = (
        RawJourneyLeg(None, None, segments=(replace(first, **(outbound or {})),)),
        RawJourneyLeg(None, None, segments=(replace(last, **(inbound or {})),)),
    )
    offer = FlightOffer(None, None, None, "£100", 100, None, None, None, None, 0, False, legs=legs)
    return trip, offer


def _row(trip, offer):
    query = trip.to_dict()
    return {
        "status": "ok",
        "query": query,
        "offer": {
            "price": offer.price,
            "evidence": {"evidence_id": "rt", "currency": "GBP", "query": query},
            "legs": [leg.to_dict() for leg in offer.legs],
        },
    }


class FlightTimeTests(unittest.TestCase):
    def test_elapsed_stay_across_dst_and_fractional_bound(self):
        self.assertEqual(stay_minutes(*_package(SPRING)), 23 * 60)
        self.assertEqual(stay_minutes(*_package(FALL)), 25 * 60)
        self.assertTrue(meets_min_stay(61, 61 / 60))
        self.assertFalse(meets_min_stay(61, 1.017))
        self.assertTrue(meets_min_stay(0, 0))
        self.assertFalse(meets_min_stay(None, 0))

    def test_outbound_connection_is_not_a_stay(self):
        trip, offer = _package()
        outbound, inbound = offer.legs
        first = replace(
            outbound.segments[0],
            destination="DUB",
            arrival="16:20",
            arrival_timezone="Europe/Dublin",
        )
        onward = replace(
            outbound.segments[0],
            origin="DUB",
            departure="19:00",
            departure_timezone="Europe/Dublin",
            arrival="21:30",
        )
        outbound = replace(outbound, segments=(first, onward))
        offer = replace(offer, legs=(outbound, inbound))
        self.assertEqual(stay_minutes(trip, offer), 19 * 60 + 30)
        self.assertFalse(matches_trip_window(trip, offer, outbound_after=901, return_by=None))

    def test_stay_needs_both_destination_instants_and_bound_dates(self):
        for outbound, inbound in [
            ({"arrival": None}, {}),
            ({"arrival_date": None}, {}),
            ({"arrival_timezone": None}, {}),
            ({"destination": "EWR"}, {}),
            ({"departure_date": SPRING}, {}),
            ({}, {"departure": "02:30"}),  # skipped New York clock
            ({}, {"departure_timezone": "Europe/London"}),
            ({}, {"departure_date": None}),
            ({}, {"origin": "EWR"}),
            ({"arrival_date": SPRING, "arrival": "18:01"}, {}),
            ({"arrival_date": SPRING - 2 * DAY}, {}),
            ({}, {"arrival_date": SPRING}),
        ]:
            with self.subTest(outbound=outbound, inbound=inbound):
                self.assertIsNone(stay_minutes(*_package(outbound=outbound, inbound=inbound)))
        self.assertIsNone(stay_minutes(*_package(FALL, inbound={"departure": "01:30"})))
        trip, offer = _package()
        self.assertIsNone(stay_minutes(trip, replace(offer, legs=offer.legs[:1])))

    def test_overnight_return_deadline_is_dated_and_inclusive(self):
        trip, offer = _package()
        for deadline, expected in [
            (f"{SPRING}T23:59", False),
            (f"{SPRING + DAY}T06:00", True),
            (f"{SPRING + DAY}T05:59Z", False),
            (f"{SPRING + DAY}T02:00-04:00", True),
        ]:
            self.assertEqual(
                matches_trip_window(trip, offer, outbound_after=900, return_by=deadline), expected
            )
        self.assertFalse(matches_trip_window(trip, offer, outbound_after=901, return_by=None))

    def test_only_the_named_journey_needs_proof(self):
        trip, offer = _package(inbound={"arrival_date": None})
        self.assertTrue(matches_trip_window(trip, offer, outbound_after=900, return_by=None))
        deadline = f"{SPRING + DAY}T06:00"
        self.assertFalse(matches_trip_window(trip, offer, outbound_after=None, return_by=deadline))
        for fields in ({"departure": None}, {"origin": "LGW"}, {"departure_date": SPRING}):
            trip, offer = _package(outbound=fields)
            self.assertFalse(matches_trip_window(trip, offer, outbound_after=0, return_by=None))
            self.assertTrue(
                matches_trip_window(trip, offer, outbound_after=None, return_by=deadline)
            )
        for fields in ({"destination": "LGW"}, {"departure_date": SPRING - DAY}):
            trip, offer = _package(inbound=fields)
            self.assertFalse(
                matches_trip_window(trip, offer, outbound_after=None, return_by=deadline)
            )

    def test_ambiguous_local_departure_and_deadline_do_not_pass(self):
        fold = _sunday_on_or_before(date(YEAR, 10, 31))
        trip, offer = _package(fold + DAY, outbound={"departure": "01:30"})
        self.assertFalse(matches_trip_window(trip, offer, outbound_after=0, return_by=None))
        trip, offer = _package(fold - DAY, inbound={"arrival": "00:30"})
        self.assertFalse(
            matches_trip_window(trip, offer, outbound_after=None, return_by=f"{fold}T01:30")
        )
        self.assertTrue(
            matches_trip_window(trip, offer, outbound_after=None, return_by=f"{fold}T01:30Z")
        )

    def test_invalid_bounds_name_the_parameter(self):
        defaults = dict(min_stay_hours=None, outbound_after=None, return_by=None)
        for field, invalid in [
            ("outbound_after", [False, 1.5, -1, 1440, "08:00"]),
            ("min_stay_hours", [True, -0.5, 10**400, float("nan"), float("inf"), "3"]),
            (
                "return_by",
                [False, "", str(SPRING), "08:00", f"{SPRING}T25:00", f"{SPRING}T12:00+01:60"],
            ),
        ]:
            for value in invalid:
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaisesRegex(ValueError, field),
                ):
                    validate_trip_window(**{**defaults, field: value})
                if field == "min_stay_hours":
                    with self.assertRaisesRegex(ValueError, field):
                        validate_itinerary([], {field: value})
        validate_trip_window(min_stay_hours=0.5, outbound_after=0, return_by=f"{SPRING}T00:00Z")

    def test_itinerary_validates_elapsed_hours_separately_from_calendar_days(self):
        row = _row(*_package(inbound={"departure": "18:30"}))
        report = validate_itinerary([row], {"min_stay_days": 1, "min_stay_hours": 24})
        self.assertIn("min_stay_hours", report.violations)
        self.assertNotIn("min_stay_days", report.violations)
        self.assertTrue(validate_itinerary([row], {"min_stay_hours": 23.5}).feasible)
        for fields in ({"departure": "02:30"}, {"origin": "EWR"}, {"departure_date": None}):
            row = _row(*_package(inbound=fields))
            self.assertIn(
                "min_stay_hours", validate_itinerary([row], {"min_stay_hours": 0}).unknown
            )

    def test_each_intervening_stay_is_checked(self):
        first = _row(*_package())
        second = _row(*_package(SPRING + 2 * DAY))
        second["offer"]["evidence"]["evidence_id"] = "rt2"
        # Both packages leave over 22h at JFK, but there are only 9h at LHR between them.
        report = validate_itinerary([first, second], {"min_stay_hours": 10})
        self.assertIn("min_stay_hours", report.violations)
        self.assertTrue(validate_itinerary([first, second], {"min_stay_hours": 9}).feasible)
