import _isolate  # noqa: F401
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import patch

from test_batch import response
from test_google_flights_public import _card
from test_hotels import FakeSource, card
from viajante.airports import _by_code
from viajante.control import SearchCancelled
from viajante.envelope import stamp_search
from viajante.models import HotelPage
from viajante.research import research_optimizer, search_anywhere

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

    def test_hundred_queries_restart_and_full_coverage(self):
        spec = dict(SPEC, max_queries=100, windows=[[str(DAY), str(DAY + timedelta(days=49))]])
        key = research_optimizer(spec)["batch_id"]
        self.shop.return_value = priced(100)
        for budget in (37, 63, 100):
            result = research_optimizer(spec, batch_id=key, budget=budget)
        self.assertEqual(result["remaining_budget"], 0)
        self.assertEqual(result["progress"]["priced"], 100)
        self.assertEqual(len({str(c) for c in self.shop.call_args_list}), 100)
        self.assertEqual(self.shop.call_count, 100)


class Anywhere(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = patch.dict(os.environ, VIAJANTE_STATE_DIR=tmp.name)
        state.start()
        self.addCleanup(state.stop)
        self.spec = dict(
            SPEC,
            destinations=["NRT"],
            windows=[[str(DAY)] * 2],
            nights=[5],
            currency="USD",
            total_cap=800,
            parties=[{"adults": 2}],
        )
        self.key = search_anywhere(self.spec)["batch_id"]
        self.flight = priced(500, partial=True)
        self.flight["queries"][0]["offers"][0]["legs"] = [
            {
                "segments": [
                    dict(
                        origin="JFK",
                        destination="NRT",
                        departure_date=str(DAY),
                        arrival_date=str(DAY + timedelta(days=1)),
                    )
                ]
            },
            {
                "segments": [
                    dict(
                        origin="NRT", destination="JFK", departure_date=str(DAY + timedelta(days=5))
                    )
                ]
            },
        ]
        self.hotel = stamp_search(
            dict(
                currency="USD",
                price_basis="total_stay",
                queries=[
                    dict(
                        status="ok",
                        query={},
                        raw_count=3,
                        offers=[
                            dict(title="A", total_price=100, priced_adults=1),
                            dict(title="B", total_price=300, priced_adults=2),
                            dict(title="C", total_price=350, priced_adults=2),
                        ],
                    )
                ],
            )
        )

    def test_provider_cards_through_normal_handlers(self):
        outbound = _card("JFK", "NRT", DAY, "10:00", "TA100", "$200")
        inbound = _card("NRT", "JFK", DAY + timedelta(days=5), "09:00", "TA200", "$500")
        leg = outbound.legs[0]
        segment = replace(leg.segments[0], arrival_date=DAY + timedelta(days=1))
        outbound = replace(outbound, legs=(replace(leg, segments=(segment,)),))
        hotel = replace(
            card(title="Fixture", address=None, link=None, total_price="$300"), priced_adults=2
        )
        source = FakeSource([HotelPage(cards=(hotel,))])
        with (
            patch(
                "viajante.google_flights_public.PublicGoogleFlightsHttpSource._ensure_client",
                return_value=object(),
            ),
            patch(
                "viajante.google_flights_public.PublicGoogleFlightsHttpSource._read_page",
                side_effect=[(outbound,), (inbound,)],
            ) as pages,
            patch("viajante.hotels.GoogleHotelsSource", return_value=source),
            patch("socket.socket.connect", side_effect=AssertionError("unexpected network")),
        ):
            result = search_anywhere(self.spec, batch_id=self.key, budget=2, full=True)
        self.assertEqual(pages.call_count, 2)
        self.assertEqual(len(source.fetch_calls), 1)
        self.assertEqual(result["trips"][0]["quoted_total"], 800)
        self.assertEqual(result["cells"][0]["price_scope"], "package")
        self.assertEqual(result["cells"][1]["price_scope"], "stay")

    @patch("viajante.batch._shop")
    def test_arrival_night_budget_and_occupancy(self, shop):
        shop.side_effect = [self.flight, self.hotel]
        first = search_anywhere(self.spec, batch_id=self.key, budget=1)
        self.assertEqual(first["pending_stays"], 1)
        second = search_anywhere(self.spec, batch_id=self.key, budget=4)
        self.assertEqual(shop.call_count, 2)
        self.assertEqual(second["cells"][1]["params"]["check_in"], str(DAY + timedelta(days=1)))
        self.assertEqual(second["cells"][1]["params"]["adults"], 2)
        self.assertEqual([t["quoted_total"] for t in second["trips"]], [800])
        self.assertIsNone(second["trips"][0]["final_total"])
        self.assertEqual(search_anywhere(self.spec, batch_id=self.key)["trips"], second["trips"])
        with patch("viajante.batch.time.time", return_value=4102444800):
            self.assertFalse(search_anywhere(self.spec, batch_id=self.key)["trips"])

    @patch("viajante.batch._shop")
    def test_no_speculative_stay(self, shop):
        shop.return_value = priced(100)
        result = search_anywhere(self.spec, batch_id=self.key, budget=4)
        self.assertEqual(shop.call_count, 1)
        self.assertFalse(result["trips"])
        self.assertEqual(result["completeness"], "partial")

    def test_open_country_and_filters(self):
        spec = dict(self.spec, countries=["JP", "BR", "ZA"])
        del spec["destinations"]
        plan = search_anywhere(spec)
        self.assertTrue({"NRT", "GRU", "JNB"} <= set(plan["destinations"]))
        for change in (
            dict(nights=[0]),
            dict(currency=None),
            dict(rooms=False),
            dict(total_cap=-1),
            dict(hotel_filters={"bags": 1}),
        ):
            with self.assertRaises(ValueError):
                search_anywhere(dict(self.spec, **change))

    def test_worldwide_has_no_silent_cut_or_duplicate_airport(self):
        spec = dict(self.spec, countries=["*"])
        del spec["destinations"]
        catalog = {a.iata for a in _by_code().values() if a.city and a.country}
        seen = set()
        while True:
            plan = search_anywhere(spec)
            self.assertEqual(plan["catalog_size"], len(catalog))
            self.assertTrue(seen.isdisjoint(plan["destinations"]))
            seen.update(plan["destinations"])
            if plan["next_airport_cursor"] is None:
                break
            spec["airport_cursor"] = plan["next_airport_cursor"]
        self.assertSetEqual(seen, catalog)
        with self.assertRaises(ValueError):
            search_anywhere(dict(spec, airport_cursor=len(catalog)))
