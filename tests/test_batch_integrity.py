import _isolate  # noqa: F401
import os
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from test_batch import START, WINDOW, response
from viajante import search_batch
from viajante.control import SearchCancelled, SearchDeadline
from viajante.envelope import stamp_search


class Integrity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enter = patch.dict(os.environ, VIAJANTE_STATE_DIR=tmp.name)
        self.enter.start()
        self.addCleanup(self.enter.stop)
        self.spec = dict(origins=["NRT"], destinations=["SYD"], windows=[WINDOW], nights=[0])
        self.key = search_batch(self.spec)["batch_id"]
        self.path = Path(tmp.name) / "batches" / (self.key + ".sqlite")
        fake = patch("viajante.batch._shop", return_value=response())
        self.fetch = fake.start()
        self.addCleanup(fake.stop)

    def wave(self, **args):
        return search_batch(self.spec, batch_id=self.key, **args)

    def test_civil_rollover_preserves_history_and_next_future_day(self):
        class Tomorrow(date):
            @classmethod
            def today(cls):
                return START + timedelta(days=1)

        with patch("viajante.batch.time.time", return_value=1000):
            self.wave(budget=1)
        with patch("viajante.batch.date", Tomorrow):
            with self.assertRaises(ValueError):
                search_batch(self.spec)
            self.assertEqual(self.wave(full=True)["cells"][0]["state"], "expired")
            with self.assertRaisesRegex(ValueError, "past"):
                self.wave(budget=1, retry_cell=0)
            page = self.wave(budget=1, cursor=1)
            self.assertEqual(page["next_index"], 2)
            self.assertEqual(page["cells"][0]["index"], 1)
        self.assertEqual(self.fetch.call_count, 2)

    def test_gap_or_incompatible_database_stops_before_any_new_work(self):
        self.wave(budget=3)
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        with db:
            db.execute("DELETE FROM cells WHERE id=1")
        with self.assertRaisesRegex(RuntimeError, "checkpoint"):
            self.wave(budget=1)
        with db:
            db.execute("PRAGMA user_version=12345")
        with self.assertRaisesRegex(RuntimeError, "schema"):
            self.wave(budget=1)
        self.assertEqual(self.fetch.call_count, 3)

    def test_rollover_skips_unsent_past_day_without_spending_budget(self):
        class Later(date):
            @classmethod
            def today(cls):
                return START + timedelta(days=2)

        self.wave(budget=1)
        with patch("viajante.batch.date", Later):
            page = self.wave(budget=1, cursor=1)
            self.assertEqual(page["used"], 1)
            self.assertEqual(page["next_index"], 3)
            self.assertEqual(page["progress"]["past_date"], 1)
            self.assertEqual(page["progress"]["unsearched"], 28)
            skipped, sent = page["cells"]
            self.assertEqual(skipped["state"], "past_date")
            self.assertEqual(skipped["empty_reason"], "not_loaded")
            self.assertIsNone(skipped["age_seconds"])
            self.assertEqual(sent["params"]["routes"], [f"NRT-SYD:{Later.today()}"])
            self.assertEqual(self.wave()["completeness"], "partial")
            with self.assertRaises(ValueError):
                self.wave(budget=1, retry_cell=1)
        self.assertEqual(self.fetch.call_count, 2)

    def test_empty_page_has_no_price_and_future_work_is_not_a_provider_failure(self):
        page = self.wave(budget=1)
        self.assertEqual((page["status"], page["completeness"]), ("no_results", "partial"))
        self.assertEqual(page["empty_reason"], "not_loaded")
        self.assertEqual(page["cells"][0]["empty_reason"], "provider_empty")
        self.assertEqual(page["progress"]["failed"], 0)
        self.assertEqual(page["next_index"], 1)
        self.assertIsNone(page["next_cursor"])

    def test_rate_limit_seconds_are_not_restarted_by_reading_an_old_response(self):
        blocked = response("blocked")
        blocked.update(
            status="rate_limited", retry_after="2026-01-01T00:00:00Z", retry_after_seconds=65
        )
        self.fetch.return_value = blocked
        page = self.wave(budget=1)
        self.assertIsNone(page["retry_after_seconds"])
        self.assertIsNone(page["retry_after"])
        self.assertEqual(page["cells"][0]["error_code"], "blocked")
        self.assertEqual(self.wave(full=True)["cells"][0]["result"], blocked)

    def test_refresh_cancellation_and_failure_preserve_historical_prices(self):
        earlier = stamp_search(
            dict(
                currency="JPY",
                queries=[dict(status="ok", query={}, offers=[dict(price=123)], raw_count=1)],
            )
        )
        self.fetch.side_effect = [earlier, SearchCancelled(), response("markup_drift")]
        with patch("viajante.batch.time.time", return_value=1000):
            self.wave(budget=1)
        with self.assertRaises(SearchCancelled):
            self.wave(budget=1, retry_cell=0)
        for expected in ("uncertain", "failed"):
            if expected == "failed":
                self.wave(budget=1, retry_cell=0)
            page = self.wave(full=True)
            self.assertEqual(page["progress"]["priced"], 0)
            self.assertEqual(page["cells"][0]["state"], expected)
            self.assertEqual(page["cells"][0]["historical_result"], earlier)
            self.assertNotIn("historical_result", self.wave()["cells"][0])
            self.assertEqual(self.wave(priced_only=True)["cells"], [])
        self.assertEqual(self.fetch.call_count, 3)

    def test_deadline_classification_survives_an_empty_price_page(self):
        self.fetch.side_effect = [SearchDeadline(), response("currency_mismatch")]
        wave = self.wave(budget=2)
        self.assertEqual(wave["used"], 1)
        for page in (wave, self.wave(priced_only=True), self.wave(cursor=1)):
            self.assertEqual(page["error_code"], "deadline")
            self.assertEqual(page["empty_reason"], "not_loaded")
            self.assertEqual(page["completeness"], "partial")
            self.assertEqual(page["status"], "timeout")
        self.wave(budget=1)
        brief = self.wave(priced_only=True)
        self.assertEqual(brief["error_code"], "currency_mismatch")
        self.assertEqual(brief["empty_reason"], "not_loaded")
        self.assertEqual(self.fetch.call_count, 2)
