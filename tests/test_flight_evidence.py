import _isolate  # noqa: F401
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from test_flights import FakeSource, card
from viajante.flights import get_flights


class FlightEvidenceTests(unittest.TestCase):
    def test_views_share_stamped_offers_without_merging_equal_fares(self):
        day = date(*_isolate.FROZEN_TODAY) + timedelta(days=30)
        cards = [card(departure="06:00", duration="3 h"), card(departure="08:00")]
        source = FakeSource({("MAD", "CDG", str(day), 1): cards})
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            row = get_flights(f"MAD-CDG:{day}", pareto=True).queries[0]

        offers = {offer.departure: offer for offer in row.offers}
        self.assertNotEqual(
            offers["06:00"].evidence.evidence_id, offers["08:00"].evidence.evidence_id
        )
        for view in (row.pareto, row.recommendation):
            self.assertTrue(view.entries)
            for entry in view.entries:
                self.assertIs(entry.offer, offers[entry.offer.departure])
