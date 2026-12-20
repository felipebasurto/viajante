import _isolate  # noqa: F401
import io
import json
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta

from viajante import compare_quotes
from viajante.cli import main

DAY = str(date(*_isolate.FROZEN_TODAY) + timedelta(days=85))
FLIGHT = dict(
    id="f",
    provider="A",
    kind="package",
    origin="SYD",
    destination="NRT",
    date=DAY,
    nights=7,
    adults=2,
    priced_adults=2,
    basis="group",
    currency="AUD",
    amount=1000,
    extra_fees=0,
    taxes_included=True,
    refund="non_refundable",
    minutes=720,
    stops=1,
    cabin="economy",
)
STAY = dict(
    id="s",
    provider="B",
    kind="stay",
    location="Tokyo",
    destination="NRT",
    date=DAY,
    nights=7,
    adults=2,
    rooms=1,
    priced_adults=2,
    priced_rooms=1,
    basis="group",
    currency="AUD",
    amount=800,
    extra_fees=0,
    taxes_included=True,
    refund="free",
)


class Comparisons(unittest.TestCase):
    def test_one_explicit_axis_at_a_time_and_no_relaxed_joint_cost(self):
        later = str(date.fromisoformat(DAY) + timedelta(days=1))
        options = [
            FLIGHT,
            dict(FLIGHT, id="later", date=later, amount=980),
            dict(FLIGHT, id="longer", nights=10, amount=1200),
            dict(FLIGHT, id="both", nights=10, date=later, amount=1100),
            dict(FLIGHT, id="fx", date=later, amount=200, currency="NZD"),
        ]
        for axis, expected in (
            ("exact", [0, None, None, None, None]),
            ("date", [0, -20, None, None, None]),
            ("nights", [0, None, 200, None, None]),
        ):
            report = compare_quotes(options, reference="f", vary=axis)
            self.assertEqual(report["vary"], axis)
            self.assertEqual([c["delta"] for c in report["cells"]], expected)
            self.assertTrue(report["cells"][2]["non_dominated"])
        with self.assertRaises(ValueError):
            compare_quotes(options, reference="f", vary="adults")
        with self.assertRaises(ValueError):
            compare_quotes(
                [FLIGHT, dict(STAY, date=later)], reference="f", vary="date", combine_with="s"
            )
        splits = [dict(FLIGHT, kind="split"), dict(FLIGHT, kind="split", id="one", nights=0)]
        self.assertIsNone(compare_quotes(splits, reference="f", vary="nights")["cells"][1]["delta"])

    def test_provider_disagreement_and_frontier(self):
        rows = [
            FLIGHT,
            dict(FLIGHT, id="fast", provider="B", amount=1200, minutes=600),
            dict(FLIGHT, id="slow", amount=1250, minutes=800),
            dict(FLIGHT, id="unknown", amount=900, minutes=None),
        ]
        report = compare_quotes(rows, reference="f")
        self.assertEqual([c["quote"] for c in report["cells"]], rows)
        self.assertEqual([c["non_dominated"] for c in report["cells"]], [True, True, False, None])
        fast = report["cells"][1]
        self.assertEqual((fast["delta"], fast["delta_pct"]), (200, 20))
        self.assertEqual(report["evidence"], "caller_supplied")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["compare", json.dumps(rows), "--reference", "f"]), 0)
        self.assertIn("fast", out.getvalue())

    def test_apparent_saving_reversed_or_unproved(self):
        quotes = [
            STAY,
            dict(STAY, id="fee", amount=750, extra_fees=100),
            dict(STAY, id="wrong", priced_adults=1, amount=500),
            dict(STAY, id="silent", priced_rooms=None),
            dict(STAY, id="unknown", extra_fees=None),
        ]
        cells = compare_quotes(quotes, reference="s")["cells"]
        self.assertEqual(cells[1]["delta"], 50)
        for cell in cells[2:]:
            self.assertIsNone(cell["delta"])
            self.assertIsNone(cell["total"])
            self.assertTrue(cell["unverified"])

    def test_no_cross_basis_or_conditions(self):
        for change in (
            dict(currency="JPY"),
            dict(basis="person"),
            dict(refund="free"),
            dict(taxes_included=None),
            dict(taxes_included=False),
            dict(refund=None),
            dict(kind="split"),
            dict(nights=6),
            dict(cabin="business"),
            dict(adults=1, priced_adults=1),
            dict(kind="one_way", nights=0),
        ):
            with self.subTest(change=change):
                second = dict(FLIGHT, id="other", **change)
                cell = compare_quotes([FLIGHT, second], reference="f")["cells"][1]
                self.assertIsNone(cell["delta"])
        for change in (
            dict(amount=True),
            dict(amount=float("inf")),
            dict(extra_fees=-1),
            dict(provider="Skiplagged"),
            dict(rooms=1),
            dict(currency="XXX"),
            dict(price=0),
            dict(nights=True),
        ):
            with self.assertRaises(ValueError):
                compare_quotes([FLIGHT, dict(FLIGHT, id="other", **change)], reference="f")
        with self.assertRaises(ValueError):
            compare_quotes([FLIGHT, FLIGHT], reference="f")

    def test_joint_cost_is_opt_in_and_exact_scope_only(self):
        self.assertIsNone(compare_quotes([FLIGHT, STAY], reference="f")["combined"])
        result = compare_quotes([FLIGHT, STAY], reference="f", combine_with="s")
        self.assertEqual(result["combined"]["total"], 1800)
        for change in (
            dict(destination="HND"),
            dict(currency="JPY"),
            dict(nights=3),
            dict(priced_rooms=2),
            dict(taxes_included=None),
            dict(basis="person"),
        ):
            with self.assertRaises(ValueError):
                compare_quotes([FLIGHT, dict(STAY, **change)], reference="f", combine_with="s")
        with self.assertRaises(ValueError):
            compare_quotes([FLIGHT, dict(FLIGHT, id="s")], reference="f", combine_with="s")
