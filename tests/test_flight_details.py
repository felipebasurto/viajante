import _isolate  # noqa: F401
import unittest
from datetime import date, timedelta

from viajante import evidence
from viajante.flight_details import get_flight_details
from viajante.models import RawJourneyLeg, RawSegment

TODAY = date(*_isolate.FROZEN_TODAY)
DAY = TODAY + timedelta(days=31)
TOMORROW = DAY + timedelta(days=1)
FETCHED = f"{TODAY}T13:15:00Z"
LONDON = "Europe/London"
NY = "America/New_York"
MADRID = "Europe/Madrid"


def _segment(origin, destination, departure, arrival, start, end, zone, other):
    return RawSegment(
        origin,
        destination,
        departure,
        arrival,
        departure_date=start,
        arrival_date=end,
        departure_timezone=zone,
        arrival_timezone=other,
    )


def _offer():
    first = _segment("MAD", "LHR", "22:15", "23:40", DAY, DAY, MADRID, LONDON)
    second = _segment("LGW", "JFK", "06:00", "09:20", TOMORROW, TOMORROW, LONDON, NY)
    back = DAY + timedelta(days=7)
    last = _segment("JFK", "MAD", "10:00", "23:10", back, back, NY, MADRID)
    return {
        "price": 480,
        "evidence": {
            "evidence_id": "gf_1",
            "source": "google_flights",
            "currency": "EUR",
            "query": {
                "trip": "rt",
                "origin": "MAD",
                "destination": "JFK",
                "departure_date": str(DAY),
                "return_date": str(back),
            },
            "retrieved_at": FETCHED,
            "query_url": "https://example.test/flight",
        },
        "legs": [
            RawJourneyLeg(None, None, stops="1 stop", segments=(first, second)).to_dict(),
            RawJourneyLeg(None, None, stops="Nonstop", segments=(last,)).to_dict(),
        ],
    }


class FlightDetailsTests(unittest.TestCase):
    def setUp(self):
        evidence.clear()
        self.addCleanup(evidence.clear)

    def details(self, offer, **kwargs):
        evidence.record({"queries": [{"offers": [offer]}]})
        return get_flight_details("gf_1", **kwargs)

    def test_round_trip_retains_evidence_and_never_joins_the_stay(self):
        offer = _offer()
        result = self.details(offer)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["completeness"], "complete")
        self.assertIsNone(result["observed_at"])
        self.assertEqual(result["offer"], offer)
        out, back = result["timeline"]
        self.assertEqual((out["journey_index"], back["journey_index"]), (0, 1))
        self.assertEqual((out["origin"], out["destination"]), ("MAD", "JFK"))
        self.assertEqual(out["departure_utc"], f"{DAY}T21:15:00Z")
        self.assertEqual(out["arrival_utc"], f"{TOMORROW}T14:20:00Z")
        self.assertEqual(out["elapsed_minutes"], 1025)
        self.assertNotIn("scenario", out)
        self.assertEqual(
            out["connections"],
            [
                {
                    "arrival_airport": "LHR",
                    "departure_airport": "LGW",
                    "airport_change": True,
                    "arrival_utc": f"{DAY}T23:40:00Z",
                    "departure_utc": f"{TOMORROW}T06:00:00Z",
                    "minutes": 380,
                    "overnight": True,
                }
            ],
        )
        self.assertEqual(back["connections"], [])
        self.assertEqual(back["elapsed_minutes"], 430)
        result["offer"]["evidence"].clear()
        self.assertEqual(get_flight_details("gf_1")["offer"]["evidence"]["retrieved_at"], FETCHED)

    def test_each_scenario_uses_only_the_named_minutes(self):
        result = self.details(_offer(), access_minutes=90, egress_minutes=40)
        out, back = result["timeline"]
        self.assertEqual(
            out["scenario"],
            {
                "access_minutes": 90,
                "egress_minutes": 40,
                "leave_utc": f"{DAY}T19:45:00Z",
                "arrive_utc": f"{TOMORROW}T15:00:00Z",
                "elapsed_minutes": 1155,
            },
        )
        self.assertEqual(back["scenario"]["elapsed_minutes"], 560)
        one = get_flight_details("gf_1", access_minutes=0)["timeline"][0]
        self.assertEqual(one["scenario"]["leave_utc"], one["departure_utc"])
        self.assertIsNone(one["scenario"]["arrive_utc"])
        self.assertIsNone(one["scenario"]["elapsed_minutes"])
        other = get_flight_details("gf_1", egress_minutes=15)["timeline"][0]
        self.assertIsNone(other["scenario"]["leave_utc"])
        self.assertEqual(other["scenario"]["arrive_utc"], f"{TOMORROW}T14:35:00Z")
        self.assertIsNone(other["scenario"]["elapsed_minutes"])

    def test_dst_folds_gaps_and_missing_times_are_not_estimated(self):
        # US transitions are the first Sunday in November and the second Sunday in March.
        year = DAY.year + 1
        fall, spring = date(year, 11, 7), date(year, 3, 14)
        fall -= timedelta(days=(fall.weekday() + 1) % 7)
        spring -= timedelta(days=(spring.weekday() + 1) % 7)
        for edits in (
            {"departure": "01:15", "departure_date": str(fall)},
            {"departure": "02:30", "departure_date": str(spring)},
            {"departure_date": None},
            {"departure_timezone": None},
            {"departure": None},
            {"origin": None},
        ):
            with self.subTest(edits=edits):
                offer = _offer()
                offer["legs"][1]["segments"][0].update(edits)
                result = self.details(offer, access_minutes=0, egress_minutes=15)
                self.assertEqual(result["completeness"], "partial")
                row = result["timeline"][1]
                self.assertIsNone(row["departure_utc"])
                self.assertIsNone(row["elapsed_minutes"])
                self.assertIsNone(row["scenario"]["leave_utc"])
                self.assertIsNone(row["scenario"]["elapsed_minutes"])
                self.assertIsNotNone(row["scenario"]["arrive_utc"])

    def test_overnight_uses_local_dates_and_minutes_use_utc(self):
        offer = _offer()
        first, second = offer["legs"][0]["segments"]
        first.update(destination="CDG", arrival="23:45", arrival_timezone="Europe/Paris")
        second.update(origin="CDG", departure="00:35", departure_timezone="Europe/Paris")
        conn = self.details(offer)["timeline"][0]["connections"][0]
        self.assertIs(conn["airport_change"], False)
        self.assertEqual(conn["minutes"], 50)
        self.assertIs(conn["overnight"], True)
        first.update(arrival="00:05", arrival_date=str(TOMORROW))
        conn = self.details(offer)["timeline"][0]["connections"][0]
        self.assertEqual(conn["minutes"], 30)
        self.assertIs(conn["overnight"], False)
        for edits in ({"arrival": "00:50"}, {"arrival_date": None}, {"arrival_timezone": NY}):
            with self.subTest(edits=edits):
                first.update(arrival="00:05", arrival_date=str(TOMORROW))
                first.update(edits)
                result = self.details(offer)
                self.assertEqual(result["completeness"], "partial")
                conn = result["timeline"][0]["connections"][0]
                self.assertIsNone(conn["minutes"])
                self.assertIsNone(conn["overnight"])

    def test_missing_segments_are_never_bridged_or_marked_nonstop(self):
        offer = _offer()
        first, last = offer["legs"][0]["segments"]
        for observed in ([], [first], [first, None, last], [first, {}, last]):
            with self.subTest(observed=observed):
                offer["legs"][0].update(segments=observed)
                result = self.details(offer)
                self.assertEqual(result["completeness"], "partial")
                row = result["timeline"][0]
                self.assertIsNone(row["connections"])
                self.assertIsNone(row["elapsed_minutes"])

    def test_partial_round_trip_preserves_the_known_journey(self):
        offer = _offer()
        offer["legs"][0] = None
        result = self.details(offer)
        self.assertEqual(result["completeness"], "partial")
        out, back = result["timeline"]
        self.assertIsNone(out["connections"])
        self.assertEqual(back["journey_index"], 1)
        self.assertEqual(back["elapsed_minutes"], 430)
        offer = _offer()
        offer["legs"].pop()
        self.assertEqual(self.details(offer)["completeness"], "partial")

    def test_rejects_bad_reference_or_unrepresentable_scenario(self):
        self.details(_offer())
        for key in ("access_minutes", "egress_minutes"):
            for value in (True, -1, 0.1, "2", 10**30):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                    get_flight_details("gf_1", **{key: value})
        evidence.clear()
        with self.assertRaisesRegex(ValueError, "evidence_id"):
            get_flight_details("gf_1")
