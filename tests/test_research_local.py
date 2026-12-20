import _isolate  # noqa: F401
import unittest
from datetime import date, timedelta

from viajante.comparison import search_tradeoffs

DAY = date(*_isolate.FROZEN_TODAY) + timedelta(days=83)
START = DAY.isoformat()
END = (DAY + timedelta(days=2)).isoformat()
BASE = dict(
    provider="Fixture",
    destination="SIN",
    currency="SGD",
    date=START,
    nights=2,
    basis="group",
    refund="free",
    taxes_included=True,
    extra_fees=0,
)
FLIGHT = dict(
    BASE,
    id="A",
    kind="package",
    origin="HKG",
    adults=1,
    priced_adults=1,
    amount=400,
    stops=0,
    cabin="economy",
    minutes=240,
)
STAY = dict(
    BASE,
    id="S",
    kind="stay",
    location="Singapore",
    adults=2,
    priced_adults=2,
    rooms=1,
    priced_rooms=1,
    amount=100.01,
)


class Tradeoffs(unittest.TestCase):
    def test_one_change_inclusive_price(self):
        other = dict(FLIGHT, id="B", stops=1, amount=300, extra_fees=20, minutes=360)
        rows = [
            FLIGHT,
            other,
            dict(other, id="C", currency="HKD"),
            dict(other, id="D", refund=None),
            dict(other, id="E", date=END),
            dict(other, id="F", taxes_included=None),
        ]
        result = search_tradeoffs(rows, reference="A", preference="stops")
        self.assertEqual(len(result["changes"]), 1)
        self.assertEqual(result["changes"][0]["delta"], -80)
        self.assertEqual(result["changes"][0]["delta_pct"], -20)
        self.assertEqual(len(result["excluded"]), 4)

    def test_distance_needs_same_landmark(self):
        stay = dict(STAY, point="Station", distance_km=0.1)
        rows = [
            stay,
            dict(stay, id="T", amount=70, distance_km=3),
            dict(stay, id="U", amount=20, point="Airport", distance_km=2),
        ]
        result = search_tradeoffs(rows, reference="S", preference="distance_km")
        self.assertEqual([r["id"] for r in result["changes"]], ["T"])
        with self.assertRaises(ValueError):
            search_tradeoffs(rows, reference="S", preference="currency")
