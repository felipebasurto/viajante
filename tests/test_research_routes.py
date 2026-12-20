import _isolate  # noqa: F401
import unittest
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import test_google_flights_public as public
from test_google_flights_public import (
    OUT,
    _card,
    _ds1_error_frame,
    _itinerary_row,
    _results_page,
)
from test_split import FakeSearch, _offer, _segment
from viajante.flight_evidence import _stamp_google_flights_urls, _stamp_offer_evidence
from viajante.google_flights import (
    GoogleFlightsBlocked,
    GoogleFlightsMarkupError,
    SweepHttpResponse,
)
from viajante.google_flights_public import PublicGoogleFlightsHttpSource
from viajante.models import (
    FlightQuery,
    QueryFailure,
    QuerySuccess,
    RoundTrip,
    SearchError,
    SearchErrorCode,
)
from viajante.split import search_split_tickets
from viajante.tfs import encode_tfs_selected_outbound

DAY = date(*_isolate.FROZEN_TODAY) + timedelta(days=70)
BACK = DAY + timedelta(days=7)


class ResearchRoutes(unittest.TestCase):
    def test_repeated_flight_page_states_do_not_prove_absence(self):
        query = FlightQuery("MAD", "BCN", OUT)
        html = _results_page([_itinerary_row("MAD", "BCN", 9)]).replace("USD", "EUR")
        for body, url, issue, attempts in (
            ("", "https://www.google.com/sgsync", "sync page", 2),
            ("", "https://consent.google.com/m", "block", 1),
            (_ds1_error_frame(), "", "block", 1),
            (html.replace("Currency EUR", ""), "", "currency", 1),
            (html, "", None, 1),
            (html, "", None, 1),
        ):
            client = public.SweepPolicyPinTests._Pages(
                lambda u, body=body, url=url: SweepHttpResponse(200, body, url or u)
            )
            source = PublicGoogleFlightsHttpSource(
                currency="EUR", client=client, sleep=lambda _: None
            )
            with self.subTest(issue=issue):
                if issue == "block":
                    with self.assertRaises(GoogleFlightsBlocked):
                        source.fetch(query)
                elif issue:
                    with self.assertRaisesRegex(GoogleFlightsMarkupError, issue):
                        source.fetch(query)
                else:
                    self.assertEqual(len(source.fetch(query)), 1)
                self.assertEqual(client.gets, attempts)

    def test_return_selection_is_exact_not_a_substring_or_home_page(self):
        trip = RoundTrip("MAD", "TLS", DAY, BACK)
        out = _card("MAD", "TLS", DAY, "13:00", "TA101", "€100")
        ret = _card("TLS", "MAD", BACK, "09:00", "TA202", "€340")
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=object())
        selection = out.legs[0]
        header = "<body>MAD–TLS 1:00 PM–3:00 PM Choose return round trip</body>"
        self.assertTrue(source._selected_echo(header, selection))
        self.assertFalse(source._selected_echo(header.replace("1:00", "11:00"), selection))
        arrival_only = header.replace("1:00 PM–3:00 PM", "11:00 AM–1:00 PM")
        self.assertFalse(source._selected_echo(arrival_only, selection))
        self.assertFalse(source._selected_echo("<body>Flights</body>", selection))
        with patch.object(source, "_read_page", side_effect=[(out,), (ret,)]) as read:
            [package] = source.fetch(trip)
        self.assertEqual(read.call_args.args[1], selection)
        self.assertEqual(package.price, ret.price)
        self.assertEqual(package.legs, (selection, ret.legs[0]))
        offer = replace(_offer(340, selection.segments, currency="EUR"), legs=package.legs)
        row = _stamp_google_flights_urls(
            QuerySuccess(trip, 1, 1, (offer,)), html_lang="en", currency="EUR", country=None
        )
        result = _stamp_offer_evidence(
            row, retrieved_at=offer.evidence.retrieved_at, fetch_backend="sweep", currency="EUR"
        )
        evidence = result.offers[0].evidence.to_dict()
        self.assertEqual(evidence["link_precision"], "outbound_selected")
        self.assertEqual(
            parse_qs(urlsplit(evidence["offer_url"]).query)["tfs"],
            [encode_tfs_selected_outbound(trip, selection)],
        )

    def test_explicit_split_keeps_failed_leg_and_unprotected_gatwick_margin(self):
        for dest in ("ZAZ", "GNB"):
            trip = RoundTrip("MAD", dest, DAY, BACK)
            error = QueryFailure(
                FlightQuery(dest, "MAD", BACK), SearchError(SearchErrorCode.MARKUP_DRIFT, "test")
            )
            fake = FakeSearch(
                {
                    ("MAD", dest, DAY): [
                        _offer(100, [_segment("MAD", dest, "08:00", "10:00", on=DAY)])
                    ],
                    (dest, "MAD", BACK): error,
                },
                "EUR",
            )
            result = search_split_tickets(trip, currency="EUR", search=fake)
            self.assertEqual(result.legs[1]["error"]["code"], "markup_drift")
            self.assertFalse(result.itineraries)
        fake = FakeSearch(
            {
                ("MAD", "LGW", DAY): [
                    _offer(100, [_segment("MAD", "LGW", "08:00", "10:00", on=DAY)])
                ],
                ("LGW", "GNB", DAY): [
                    _offer(80, [_segment("LGW", "GNB", "14:00", "17:00", on=DAY)])
                ],
            },
            "EUR",
        )
        result = search_split_tickets(
            FlightQuery("MAD", "GNB", DAY),
            currency="EUR",
            search=fake,
            via=["LGW"],
            min_connection_hours=3,
        )
        [route] = result.to_dict()["itineraries"]
        self.assertEqual(route["connection_minutes"], 240)
        self.assertTrue(route["split_ticket"])
        self.assertFalse(route["connection_protected"])
