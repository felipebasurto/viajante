import _isolate  # noqa: F401
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import patch

from test_history import _State
from test_split import NOW, _offer, _ok, _segment
from viajante import airports
from viajante.cli import main
from viajante.flight_evidence import _report_with_evidence
from viajante.models import QueryFailure, SearchError, SearchErrorCode

DAY = date(*_isolate.FROZEN_TODAY) + timedelta(days=30)
BASE = ["matrix", "--origins", "MAD,BCN", "--destinations", "CDG,LHR", "--start", str(DAY)]


def _cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


def _page(*fares):
    def shop(trips, **kwargs):
        rows = []
        for trip, price in zip(trips, fares, strict=True):
            if price is None:
                rows.append(replace(_ok(trip, []), empty_reason="filtered_out"))
            elif price == "deadline":
                rows.append(QueryFailure(trip, SearchError(SearchErrorCode.DEADLINE, "Time limit")))
            else:
                segment = _segment(
                    trip.origin, trip.destination, "06:00", "10:00", on=trip.departure_date
                )
                rows.append(_ok(trip, [_offer(price, [segment])]))
        return _report_with_evidence(
            rows,
            searched_at=NOW,
            locale="en",
            currency=kwargs["currency"],
            fetch_backend="sweep",
            fetch_ms=1,
        )

    return shop


class MatrixCliTests(_State):
    def test_preview_uses_weekdays_and_filters_with_no_search(self):
        plan = self.state / "plan.json"
        args = [
            *BASE,
            "--end",
            str(DAY + timedelta(days=6)),
            "--depart-weekdays",
            "5,6",
            "--return-weekdays",
            "7",
            "--currency",
            "EUR",
            "--adults",
            "2",
            "--max-stops",
            "0",
            "--price-cap",
            "200",
            "--cabin",
            "business",
            "--top",
            "2",
        ]
        with patch("viajante.flights.search_flights", side_effect=AssertionError):
            code, out, err = _cli(*args, "--nights", "2-4", "--save", str(plan))
            self.assertEqual((code, err), (0, ""))
            self.assertIn("Preview  EUR  84 requested  4 valid  0 allocated  4 remaining", out)
            result = json.loads(plan.read_text())
            self.assertEqual(result["mode"], "plan")
            self.assertIn("--cursor " + result["next_cursor"], out)
            self.assertEqual([cell["nights"] for cell in result["preview"]], [2] * 4)
            self.assertEqual(result["matrix"]["axes"]["adults"], 2)
            self.assertEqual(result["matrix"]["axes"]["max_stops"], 0)
            self.assertEqual(result["matrix"]["axes"]["price_cap"], 200)
            self.assertEqual(result["matrix"]["axes"]["cabin"], "business")
            self.assertEqual(
                _cli(*args, "--nights", "2,3,4", "--query-budget", "0")[1], out.split("\nSaved")[0]
            )

    def test_price_delta_and_resume_keep_evidence_and_no_proxy(self):
        page = self.state / "page.json"
        args = [
            *BASE,
            "--end",
            str(DAY),
            "--top",
            "3",
            "--country",
            "ES",
            "--deadline-seconds",
            "2.5",
        ]
        with patch("viajante.flights.search_flights", side_effect=_page(110.5, 100, None)) as shop:
            code, out, err = _cli(
                *args,
                "--query-budget",
                "3",
                "--save",
                str(page),
                "--proxy",
                "https://proxy.invalid",
            )
        self.assertEqual((code, err), (0, ""))
        self.assertIn("3 allocated  1 remaining", out)
        self.assertIn("110.5", out)
        self.assertIn("+10.5", out)
        self.assertIn("+10.50%", out)
        self.assertIn("filtered_out", out)
        self.assertNotIn("proxy.invalid", page.read_text() + out)
        result = json.loads(page.read_text())
        self.assertEqual(result["cells"][0]["reference_index"], 1)
        self.assertTrue(result["cells"][0]["evidence_id"].startswith("gf_"))
        kw = shop.call_args.kwargs
        self.assertEqual(
            (kw["country"], kw["deadline_seconds"], kw["top"], kw["proxy"]),
            ("ES", 2.5, 3, "https://proxy.invalid"),
        )
        cursor = result["next_cursor"]
        self.assertIn("--cursor " + cursor, out)
        with patch("viajante.flights.search_flights", side_effect=_page(200)):
            code, out, err = _cli(*args, "--cursor", cursor, "--query-budget", "1")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("BCN-LHR", out)
        self.assertIn("0 remaining", out)
        self.assertNotIn("--cursor", out)

    def test_errors_distinguish_mixed_and_failed_pages_and_keep_cursor(self):
        for fares, expected in [((100, "deadline"), 3), (("deadline",), 2)]:
            with patch("viajante.flights.search_flights", side_effect=_page(*fares)):
                code, out, _ = _cli(*BASE, "--end", str(DAY), "--query-budget", str(len(fares)))
            self.assertEqual(code, expected)
            self.assertIn("not_loaded", out)
            self.assertIn("deadline", out)
            self.assertIn("--cursor", out)
            self.assertNotIn("provider_empty", out)

    def test_invalid_inputs_fail_without_provider_work(self):
        with patch("viajante.flights.search_flights", side_effect=AssertionError):
            for flag, value in (
                ("--nights", "4-2"),
                ("--nights", "1-999999999"),
                ("--nights", "2,,3"),
                ("--return-weekdays", "7"),
                ("--depart-weekdays", "0"),
                ("--origins", "MAD,,BCN"),
                ("--cursor", "made-up"),
                ("--query-budget", "-1"),
            ):
                with self.subTest(flag=flag, value=value):
                    code, _, err = _cli(
                        *BASE, "--end", str(DAY), "--query-budget", "1", flag, value
                    )
                    self.assertEqual(code, 1)
                    self.assertIn("error:", err)
                    self.assertNotIn("unexpected error", err)


class AirportsCliTests(_State):
    def test_plain_lookup_unchanged_and_text_limit(self):
        row = airports.lookup_airports("JFK")[0]
        self.assertEqual(
            _cli("airports", "JFK"),
            (0, f"  JFK  {row.name}  {row.city}  {row.country}  metro NYC\n", ""),
        )
        code, out, err = _cli("airports", "london", "--limit", "2")
        self.assertEqual((code, err, len(out.splitlines())), (0, "", 2))
        self.assertNotIn("scheduled", out)

    def test_radius_on_airport_and_negative_coordinates(self):
        code, out, err = _cli(
            "airports", "EAS", "--radius-km", "100", "--limit", "2", "--scheduled-only"
        )
        self.assertEqual((code, err), (0, ""))
        self.assertIn("OurAirports", out)
        self.assertIn("EAS  0.0 km", out)
        self.assertIn("Europe/Madrid", out)
        self.assertIn("BIQ", out)
        self.assertEqual(out.count("scheduled yes"), 2)
        code, out, err = _cli("airports", "--radius-km", "20", "--", "-33.87,151.21")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("SYD", out)
        self.assertIn("Australia/Sydney", out)

    def test_unknown_service_stays_unknown_and_cannot_pass_filter(self):
        with patch.object(airports, "_service_index", return_value={}):
            self.assertIn("scheduled unknown", _cli("airports", "MAD", "--radius-km", "0")[1])
            self.assertEqual(
                _cli("airports", "MAD", "--scheduled-only"), (0, "  (no airports)\n", "")
            )
        for args in (
            ("MAD", "--limit", "0"),
            ("LON", "--radius-km", "40"),
            ("MAD", "--radius-km", "nan"),
        ):
            code, _, err = _cli("airports", *args)
            self.assertEqual(code, 1)
            self.assertIn("error:", err)
