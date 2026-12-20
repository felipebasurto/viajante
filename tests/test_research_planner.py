import _isolate  # noqa: F401
import os
import tempfile
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from test_batch import response
from viajante.control import SearchCancelled
from viajante.envelope import stamp_search
from viajante.research import research_optimizer

DAY = date(*_isolate.FROZEN_TODAY) + timedelta(days=90)
SPEC = dict(
    origins=["JFK", "JFK"],
    destinations=["LHR", "NRT"],
    windows=[[str(DAY), str(DAY + timedelta(days=4))]],
    nights=[0],
    max_queries=5,
)


def priced(amount, *, partial=False, currency="USD"):
    return stamp_search(
        dict(
            currency=currency,
            queries=[
                dict(
                    status="ok",
                    query={},
                    raw_count=1,
                    scope_bound=partial,
                    offers=[dict(price=amount, evidence=dict(journey_id="fixture"))],
                )
            ],
        )
    )


class Research(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = patch.dict(os.environ, VIAJANTE_STATE_DIR=tmp.name)
        state.start()
        self.addCleanup(state.stop)
        shop = patch("viajante.batch._shop")
        self.shop = shop.start()
        self.addCleanup(shop.stop)
        self.plan = research_optimizer(SPEC)
        self.key = self.plan["batch_id"]

    def wave(self, **kw):
        return research_optimizer(SPEC, batch_id=self.key, **kw)

    def test_diversity_evidence_and_lifetime_budget(self):
        self.assertEqual(self.plan["valid"], 10)
        self.shop.assert_not_called()
        self.shop.side_effect = [priced(n) for n in (500, 300, 400, 700, 200)]
        first = self.wave(budget=2)
        second = self.wave(budget=100)
        self.assertEqual(second["used"], 3)
        self.assertEqual(second["remaining_budget"], 0)
        self.assertEqual(second["progress"]["unsearched"], 5)
        self.assertEqual(second["completeness"], "partial")
        routes = [c["params"]["routes"][0] for c in second["cells"]]
        self.assertEqual([s[:7] for s in routes[:3]], ["JFK-LHR", "JFK-NRT", "JFK-NRT"])
        self.assertEqual(len(set(routes)), 5)
        self.assertEqual(
            [c["params"] for c in first["cells"]], [c["params"] for c in second["cells"][:2]]
        )
        self.assertEqual(second["finalists"][0]["price"], 200)
        self.assertEqual(self.wave(budget=1)["used"], 0)
        self.assertEqual(self.shop.call_count, 5)

    def test_bad_seed_and_expiry_do_not_steer_search(self):
        self.shop.side_effect = [priced(50, partial=True), priced(300), priced(400)]
        page = self.wave(budget=3)
        self.assertEqual(page["finalists"][0]["price"], 300)
        self.assertIn("NRT", page["cells"][2]["params"]["routes"][0])
        with patch("viajante.batch.time.time", return_value=4102444800):
            self.assertFalse(self.wave()["finalists"])

    def test_recheck_counts_and_matches_identity(self):
        self.shop.side_effect = [priced(500), priced(600), priced(800)]
        self.wave(budget=1)
        page = self.wave(budget=1, recheck=0, full=True)
        self.assertEqual(page["remaining_budget"], 3)
        self.assertEqual(
            page["cells"][0]["historical_result"]["queries"][0]["offers"][0]["price"], 500
        )
        self.assertEqual(page["revalidation"]["matched"][0]["delta"], 100)
        self.assertEqual(self.wave(budget=1)["remaining_budget"], 2)
        with self.assertRaises(ValueError):
            self.wave(budget=0, recheck=0)

    def test_lost_ack_and_block_do_not_replay(self):
        self.shop.side_effect = [SearchCancelled(), response("blocked"), priced(700)]
        with self.assertRaises(SearchCancelled):
            self.wave(budget=4)
        page = self.wave(budget=4)
        self.assertEqual(page["stopped"], "blocked")
        self.assertEqual(page["remaining_budget"], 3)
        self.assertEqual(page["progress"]["uncertain"], 1)
        self.assertEqual(self.wave(budget=1)["remaining_budget"], 2)
        self.assertEqual(len({str(x) for x in self.shop.call_args_list}), 3)

    def test_cap_and_scope_before_network(self):
        for change in (
            dict(max_queries=True),
            dict(max_queries=101),
            dict(parties=[{"adults": 1}, {"adults": 2}]),
            dict(origins=["JFK", "LHR"]),
        ):
            with self.assertRaises(ValueError):
                research_optimizer(dict(SPEC, **change))
        with self.assertRaises(ValueError):
            research_optimizer(SPEC, budget=1)
        self.shop.assert_not_called()
