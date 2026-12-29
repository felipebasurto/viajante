import _isolate  # noqa: F401
import json
from unittest.mock import patch

from test_history import _State
from test_matrix import BASE
from test_matrix_cli import _page
from test_mcp_compat import NEEDS_SDK, _error_body, _session_call
from test_meetup import _rt
from test_split import NOW
from viajante import evidence, mcp_server
from viajante import mcp_handlers as h
from viajante.flight_evidence import _report_with_evidence


@NEEDS_SDK
class MatrixSessionTests(_State):
    def setUp(self):
        super().setUp()
        evidence.clear()
        self.addCleanup(evidence.clear)
        self.server = mcp_server.build_server()

    async def call(self, session, tool, **args):
        reply = await session.call_tool(tool, args)
        self.assertFalse(reply.is_error, reply.content[0].text[:200])
        data = json.loads(reply.content[0].text)
        self.assertEqual(data, reply.structured_content)
        return data

    def test_radius_to_flight_details_and_checked_draft(self):
        async def run(session):
            airports = await session.call_tool(
                "lookup_airports", {"query": "MAD", "radius_km": 0, "scheduled_only": True}
            )
            self.assertFalse(airports.is_error)
            airport = json.loads(airports.content[0].text)
            self.assertEqual(
                (airport["iata"], airport["distance_km"], airport["scheduled_service"]),
                ("MAD", 0, True),
            )
            args = dict(BASE, origins=[airport["iata"], "BCN"])
            with h._SEARCH_LOCK:
                plan = await self.call(session, "search_matrix", **args)
                self.assertEqual(plan["matrix"]["valid"], 4)
                self.assertNotIn("result_id", plan)
            query = dict(args, query_budget=2, cursor=plan["next_cursor"], incremental=True)
            page = await self.call(session, "search_matrix", **query)
            self.assertEqual(page["completeness"], "partial")
            self.assertTrue(page["compact"])
            ref = page["result_id"]
            patch_result = await self.call(session, "search_matrix", **query, since_result=ref)
            self.assertTrue(patch_result["cached"])
            self.assertEqual(patch_result["patch"], [])
            wrong = await session.call_tool(
                "search_matrix", {**query, "cursor": page["next_cursor"], "since_result": ref}
            )
            self.assertTrue(wrong.is_error)
            full = await self.call(session, "search_matrix", **query, compact=False)
            self.assertTrue(full["cached"])
            self.assertNotEqual(full["result_id"], ref)
            with h._SEARCH_LOCK:
                match = await self.call(
                    session, "find_meetup", result_ids=[ref], max_arrival_gap_minutes=0
                )
                self.assertEqual(match["completeness"], "partial")
                self.assertEqual(match["meetups"][0]["total"], 205)
                key = page["cells"][0]["evidence_id"]
                self.assertEqual(key, match["meetups"][0]["parts"][1]["evidence_id"])
                self.assertEqual(page["queries"][0]["offers"][0]["evidence"], {"evidence_id": key})
                detail = await self.call(
                    session,
                    "get_flight_details",
                    evidence_id=key,
                    access_minutes=60,
                    egress_minutes=35,
                )
                self.assertEqual(detail["offer"], full["queries"][0]["offers"][0])
                self.assertEqual(detail["timeline"][0]["scenario"]["elapsed_minutes"], 335)
                for text, code in (
                    ("MAD-CDG 110 EUR", None),
                    ("MAD-CDG 95 EUR", "unowned_claims"),
                    ("Nice flight", "no_checkable_claims"),
                ):
                    data = await self.call(session, "verify_answer", evidence_id=key, answer=text)
                    self.assertEqual(data["error_code"], code)
                    self.assertEqual(data["ok"], code is None)

        with patch("viajante.flights.search_flights", side_effect=_page(110, 95)) as shop:
            _session_call(self.server, run)
            shop.assert_called_once()

    def test_one_page_cannot_omit_a_group_when_the_budget_runs_out(self):
        async def run(session):
            args = dict(
                BASE,
                origins=["MAD", "BCN", "BIO"],
                destinations=["CDG"],
                query_budget=2,
                incremental=True,
            )
            with patch("viajante.flights.search_flights", side_effect=_page(110, 95)):
                page = await self.call(session, "search_matrix", **args)
            refs = [page["result_id"]]
            match = await self.call(
                session, "find_meetup", result_ids=refs, max_arrival_gap_minutes=30
            )
            self.assertEqual(match["meetups"], [])
            self.assertEqual(match["coverage"]["unmatched"][0]["missing_origins"], ["BIO"])
            with patch("viajante.flights.search_flights", side_effect=_page(120)):
                final = await self.call(
                    session, "search_matrix", **args, cursor=page["next_cursor"]
                )
            match = await self.call(
                session,
                "find_meetup",
                result_ids=[*refs, final["result_id"]],
                max_arrival_gap_minutes=30,
            )
            self.assertEqual(match["meetups"][0]["total"], 325)

        _session_call(self.server, run)

    def test_round_trip_packages_can_share_one_matrix_page(self):
        report = _report_with_evidence(
            [_rt("MAD", (90, "10:00", "10:00")), _rt("BCN", (100, "10:30", "11:30"))],
            searched_at=NOW,
            locale="en",
            currency="EUR",
            fetch_backend="sweep",
            fetch_ms=1,
        )

        async def run(session):
            args = dict(BASE, destinations=["CDG"], query_budget=2, nights=[1], incremental=True)
            page = await self.call(session, "search_matrix", **args)
            match = await self.call(
                session,
                "find_meetup",
                result_ids=[page["result_id"]],
                max_arrival_gap_minutes=30,
                min_shared_hours=23.5,
            )
            self.assertEqual(match["meetups"][0]["shared_minutes"], 1410)
            self.assertEqual(match["meetups"][0]["total"], 190)

        with patch("viajante.flights.search_flights", return_value=report):
            _session_call(self.server, run)

    def test_invalid_budget_bool_and_stale_ids_never_shop(self):
        async def run(session):
            for name, args in [
                ("search_matrix", {**BASE, "query_budget": True}),
                ("search_matrix", {**BASE, "nights": [True], "query_budget": 1}),
                ("search_matrix", {**BASE, "incremental": True}),
                ("search_matrix", {**BASE, "query_budget": 1, "cursor": "invalid"}),
                ("lookup_airports", {"query": "MAD", "scheduled_only": "true"}),
                ("get_flight_details", {"evidence_id": "expired", "access_minutes": True}),
                ("verify_answer", {"evidence_id": "expired", "answer": "100 EUR"}),
            ]:
                with self.subTest(name=name, args=args):
                    reply = await session.call_tool(name, args)
                    self.assertTrue(reply.is_error)
                    self.assertEqual(_error_body(reply)["code"], "invalid_parameter")

        with patch("viajante.flights.search_flights", side_effect=AssertionError) as shop:
            _session_call(self.server, run)
            shop.assert_not_called()
