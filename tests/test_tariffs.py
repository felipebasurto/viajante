import _isolate  # noqa: F401
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from viajante import lookup_tariffs
from viajante.cli import main
from viajante.tariffs import _contracts

GSA = (
    "ITEM_NUM,AWARD_YEAR,ORIGIN_AIRPORT_ABBREV,DESTINATION_AIRPORT_ABBREV,"
    "ORIGIN_COUNTRY,DESTINATION_COUNTRY,AIRLINE_ABBREV,YCA_FARE,_CA_FARE,"
    "EFFECTIVE_DATE,EXPIRATION_DATE\n"
    "772,2027,BOS,DCA,UNITED STATES,UNITED STATES,AA,102,82,10/01/2026,09/30/2027\n"
)
BANFF = """<title>Fees - Banff National Park</title>
<h4>oTENTik – One Night</h4><table>
<tr><td>*</td><td>Two Jack Lakeside oTENTik</td><td>$&nbsp;147.50</td></tr></table>
<h4>Type</h4><table><tr><td></td><td>Online Reservation, Modification or Cancellation</td>
<td>$&nbsp;11.50</td></tr></table>"""


class Tariffs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, VIAJANTE_STATE_DIR=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.root = Path(tmp.name)

    def load(self, catalog, text, *args):
        src, out = self.root / "source", self.root / "result.json"
        src.write_text(text, encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                main(["tariffs", catalog, *args, "--import-file", str(src), "--save", str(out)]), 0
            )
        return json.loads(out.read_text())

    def test_federal_rates_have_dates_and_restrictions_not_retail_inventory(self):
        opts = dict(route="DCA-BOS", departure_date="2027-01-01")
        self.assertEqual(lookup_tariffs("gsa", **opts)["error_code"], "catalog_missing")
        report = self.load("gsa", GSA, "--route", "DCA-BOS", "--departure-date", "2027-01-01")
        self.assertEqual(report, lookup_tariffs("gsa", **opts))
        self.assertEqual([r["amount"] for r in report["rates"]], [102, 82])
        self.assertEqual(report["availability"], None)
        self.assertEqual(report["price_basis"], "per_person_one_way")
        self.assertEqual(report["access"], "eligible_government_travel_only")
        self.assertEqual(report["rates"][0]["published_route"], "BOS-DCA")
        expired = lookup_tariffs("gsa", route="BOS-DCA", departure_date="2027-10-01")
        self.assertEqual((expired["rates"], expired["empty_reason"]), ([], "filtered_out"))

    def test_hut_night_and_booking_fee_are_not_a_stay_total(self):
        report = self.load("banff", BANFF)
        self.assertEqual(report, lookup_tariffs("banff"))
        self.assertIsNone(report["publication_modified"])
        self.assertEqual(report["taxes_basis"], "reservation_policy")
        self.assertFalse(report["reservation_fee_refundable"])
        self.assertIsNone(report["free_cancellation"])
        self.assertEqual(report["currency"], "CAD")
        self.assertEqual(report["rates"][0]["amount"], 147.5)
        self.assertEqual(report["service_fees"][0]["amount"], 11.5)
        self.assertEqual(report["price_basis"], "per_unit_one_night")
        self.assertIsNone(report["priced_adults"])
        self.assertNotIn("total_price", report["rates"][0])
        with self.assertRaises(ValueError):
            lookup_tariffs("banff", route="BOS-DCA")

    def test_publication_date_is_not_a_quote_timestamp(self):
        tag = '<meta name="dcterms.modified" content="2026-02-12">'
        report = self.load("banff", tag + BANFF)
        self.assertEqual(report["publication_modified"], "2026-02-12")
        self.assertIsNone(report["observed_at"])
        wrong = self.root / "wrong"
        wrong.write_text('<meta property="og:url" content="https://example.org/other">' + BANFF)
        self.assertEqual(
            lookup_tariffs("banff", import_file=wrong)["error_code"], "catalog_unreadable"
        )
        self.assertEqual(lookup_tariffs("banff"), report)

    def test_bad_import_cannot_replace_a_readable_one(self):
        self.load("banff", BANFF)
        bad = self.root / "broken"
        bad.write_text(BANFF.replace("One Night", "Per Person"))
        self.assertEqual(main(["tariffs", "banff", "--import-file", str(bad)]), 2)
        self.assertEqual(lookup_tariffs("banff")["status"], "ok")
        with self.assertRaises(ValueError):
            lookup_tariffs("../other")

    def test_invalid_unrelated_row_cannot_replace_valid_contracts(self):
        args = dict(route="BOS-DCA", departure_date="2027-03-14")
        old = self.load("gsa", GSA, "--route", "BOS-DCA", "--departure-date", "2027-03-14")
        bad = self.root / "broken"
        bad.write_text(GSA + GSA.splitlines()[1].replace("BOS", "JFK").replace("102", "NaN"))
        result = lookup_tariffs("gsa", import_file=bad, **args)
        self.assertEqual(result["error_code"], "catalog_unreadable")
        self.assertEqual(old, lookup_tariffs("gsa", **args))
        self.assertIn("imported_at", old)
        self.assertIsNone(old["observed_at"])

    def test_reuse_is_content_bound_and_caller_cannot_change_rates(self):
        opts = dict(route="BOS-DCA", departure_date="2027-03-14")
        src = self.root / "source"
        text = "\ufeff" + GSA.replace("ITEM_NUM", "NOTE,ITEM_NUM").replace("772,", '"x\ny",772,')
        src.write_text(text)
        first = lookup_tariffs("gsa", import_file=src, **opts)
        first["rates"][0]["amount"] = 1
        hits = _contracts.cache_info().hits
        self.assertEqual(lookup_tariffs("gsa", **opts)["rates"][0]["amount"], 102)
        self.assertGreater(_contracts.cache_info().hits, hits)
        src.write_text(text.replace("102", "112"))
        updated = lookup_tariffs("gsa", import_file=src, **opts)
        self.assertNotEqual(updated["sha256"], first["sha256"])
        self.assertEqual(updated["rates"][0]["amount"], 112)
