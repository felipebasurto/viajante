import _isolate  # noqa: F401
import unittest
from datetime import date, timedelta

from viajante import evidence

DAY = str(date(*_isolate.FROZEN_TODAY) + timedelta(days=31))
OTHER = str(date(*_isolate.FROZEN_TODAY) + timedelta(days=35))
URL = "https://example.test/flight?dest=BER&trip=IB9999"


def _flight(key="one", price=125.50, destination="LHR", day=DAY, number="IB461"):
    segment = {
        "origin": "MAD",
        "destination": destination,
        "departure_date": day,
        "arrival_date": day,
        "departure": "17:15",
        "arrival": "18:35",
        "flight_number": number,
    }
    return {
        "evidence": {
            "source": "google_flights",
            "evidence_id": key,
            "currency": "EUR",
            "query": {"origin": "MAD", "destination": destination, "departure_date": day},
            "retrieved_at": f"{OTHER}T05:05:00Z",
            "query_url": URL,
        },
        "price": price,
        "baggage_buffer": 20,
        "typical": 230,
        "booking_token": "JFK 04:00 AA1234",
        "legs": [{"segments": [segment]}],
    }


class BoundClaimsTests(unittest.TestCase):
    def setUp(self):
        evidence.clear()
        self.addCleanup(evidence.clear)

    def verify(self, answer):
        return evidence.verify_answer(answer, evidence_id="one")

    def test_exact_flight_facts_even_if_only_embedded_in_frontier(self):
        evidence.record({"queries": [{"pareto": {"entries": [{"offer": _flight()}]}}]})
        reply = self.verify(f"MAD → LHR {DAY} IB 461 17:15–18:35 125,50 € [{DAY}]({URL}).")
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["scope"], "flight_offer")
        self.assertEqual(reply["evidence_id"], "one")
        self.assertEqual(reply["searches"], 1)
        self.assertIn("clock", reply["checked_kinds"])
        self.assertTrue(self.verify("125.50 EUR")["ok"])
        self.assertTrue(self.verify("EUR125.5")["ok"])
        self.assertTrue(self.verify("Salida MAD 125.50 EUR")["ok"])
        self.assertTrue(self.verify("EUR 125.50 MAD")["ok"])
        self.assertTrue(self.verify("125,50 euros")["ok"])
        self.assertTrue(self.verify("125.50 eur")["ok"])
        self.assertTrue(self.verify("125.50 EUR 17:15–18:35")["ok"])
        self.assertFalse(self.verify("125.50 EUR 18:35–17:15")["ok"])
        self.assertTrue(self.verify(f"IB-461 {DAY}T17:15")["ok"])
        self.assertFalse(self.verify(f"IB-461 {OTHER}T17:15")["ok"])

    def test_a_batch_does_not_own_another_offers_claims(self):
        other = _flight("two", 126, "CDG", OTHER, "AF7")
        other["legs"][0]["segments"][0]["departure"] = "04:00"
        other["evidence"]["query_url"] = "https://example.test/second"
        evidence.record({"currency": "EUR", "queries": [{"offers": [_flight(), other]}]})
        # The backwards-compatible search-wide check still sees all the facts.
        self.assertTrue(evidence.verify_answer(f"LHR {OTHER} 126 EUR")["ok"])
        result = self.verify(f"MAD-CDG {OTHER} AF7 04:00 126 EUR https://example.test/second")
        self.assertFalse(result["ok"])
        self.assertTrue(
            {"airport", "date", "flight_number", "clock", "amount", "url"}
            <= {item["kind"] for item in result["unowned"]}
        )

    def test_no_rounding_currency_substitution_or_related_amounts(self):
        evidence.record({"offers": [_flight()]})
        for wrong in ("125.49 EUR", "125.51 €", "GBP 125.50", "$125.50", "€20", "230 EUR"):
            with self.subTest(wrong=wrong):
                self.assertFalse(self.verify("IB461 " + wrong)["ok"])
        self.assertIn(
            {"kind": "currency", "text": "GBP 125.50"}, self.verify("GBP 125.50")["unowned"]
        )

    def test_ordinary_words_are_not_lowercase_currencies(self):
        evidence.record({"offers": [_flight()]})
        for prose in ("top 3: 125.50 EUR", "125.50 EUR for all 3", "Try 2 bags, 125.50 eur"):
            with self.subTest(prose=prose):
                self.assertTrue(self.verify(prose)["ok"])
        for wrong in ("TOP 125.50", "125.50 usd", "top 125.50 usd"):
            with self.subTest(wrong=wrong):
                self.assertFalse(self.verify("IB461 " + wrong)["ok"])
        lira = _flight()
        lira["evidence"]["currency"] = "TRY"
        evidence.record({"offers": [lira]})
        self.assertTrue(self.verify("125.50 try")["ok"])

    def test_facts_are_not_mined_from_metadata_or_inside_tokens(self):
        evidence.record({"offers": [_flight()]})
        for wrong in (
            "LHR-MAD",
            "LHR to MAD",
            "BER",
            "IB9999",
            "JFK",
            "04:00",
            "05:05",
            "AA1234",
            OTHER,
        ):
            with self.subTest(wrong=wrong):
                self.assertFalse(self.verify("125.50 EUR " + wrong)["ok"])
        for empty in (
            "",
            "Nice flight",
            "xIB461x",
            "k_MAD_125EUR",
            "prefix17:15",
            "XX125.50EURx",
            "prefix125.50EUR",
        ):
            with self.subTest(empty=empty):
                result = self.verify(empty)
                self.assertFalse(result["ok"])
                self.assertEqual(result["checked"], 0)

    def test_connections_check_segment_and_journey_routes_without_inventing_a_leg(self):
        offer = _flight()
        first = offer["legs"][0]["segments"][0]
        second = dict(
            first,
            origin="CDG",
            flight_number="U2454",
            departure="20:05",
            arrival="00:30",
            arrival_date=OTHER,
        )
        first["destination"] = "CDG"
        offer["legs"][0]["segments"].append(second)
        evidence.record({"offers": [offer]})
        self.assertTrue(self.verify("MAD-CDG-LHR U2 454")["ok"])
        self.assertTrue(self.verify("MAD-LHR")["ok"])
        self.assertFalse(self.verify("MAD-LHR-CDG")["ok"])
        self.assertFalse(self.verify(f"{OTHER}T17:15")["ok"])
        self.assertTrue(self.verify(f"{OTHER}T00:30")["ok"])

    def test_missing_fields_never_prove_the_requested_flight(self):
        offer = _flight()
        offer["legs"] = []
        evidence.record({"offers": [offer]})
        for missing in ("MAD-LHR", DAY, "17:15", "IB461"):
            with self.subTest(missing=missing):
                self.assertFalse(self.verify("125.50 EUR " + missing)["ok"])

    def test_ids_are_private_to_the_ledger(self):
        evidence.record({"offers": [_flight()]})
        for key in ("", "unknown", {"evidence_id": "one"}):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "evidence_id"):
                evidence.verify_answer("125.50 EUR", evidence_id=key)
        for _ in range(evidence.LEDGER_SIZE):
            evidence.record({"offers": []})
        with self.assertRaisesRegex(ValueError, "evidence_id"):
            self.verify("125.50 EUR")
