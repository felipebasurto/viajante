import _isolate  # noqa: F401
import ast
import hashlib
import runpy
import tempfile
import unittest
from datetime import date
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

from viajante import _airport_service, airports
from viajante.airports import airport_geo, great_circle_km, lookup_airports


class AirportRadiusTests(unittest.TestCase):
    def test_radius_preserves_center_and_crosses_borders(self):
        before = lookup_airports("EAS")
        rows = lookup_airports("eas", radius_km=100, scheduled_only=True)
        self.assertIsNot(rows[0], before[0])
        self.assertEqual((rows[0].iata, rows[0].distance_km), ("EAS", 0.0))
        self.assertEqual([a.iata for a in rows[:2]], ["EAS", "BIQ"])
        self.assertEqual(rows[1].timezone, "Europe/Paris")
        self.assertEqual(rows[1].country, "FR")
        self.assertAlmostEqual(rows[1].distance_km, 24.9, delta=0.5)
        self.assertIn("BIO", [a.iata for a in rows])
        self.assertTrue(all(a.scheduled_service is True for a in rows))
        data = rows[0].to_dict()
        self.assertEqual(data["service_source"], "OurAirports")
        self.assertEqual(data["service_as_of"], _airport_service.AS_OF)
        self.assertEqual(data["distance_km"], 0)
        self.assertEqual(set(before[0].to_dict()), {"iata", "name", "city", "country"})
        self.assertEqual(lookup_airports("EAS"), before)

    def test_coordinates_and_zero_radius(self):
        _, lat, lng = airport_geo("MAD")
        point = f"{lat}, {lng}"
        self.assertEqual(lookup_airports(point, radius_km=0), lookup_airports("MAD", radius_km=0))
        self.assertEqual(lookup_airports(point, radius_km=0)[0].iata, "MAD")

    def test_radius_matches_full_scan_at_poles_and_band_edges(self):
        for center in ((90, 0), (-90, 180), (-1, 179.99), (40, -3)):
            with self.subTest(center=center):
                distances = sorted(
                    (great_circle_km(center, point[1:]), code)
                    for code, point in airports._airport_geo_index().items()
                    if code in airports._by_code()
                )
                radius = distances[9][0]
                expected = [code for distance, code in distances if distance <= radius]
                rows = lookup_airports(
                    f"{center[0]},{center[1]}", radius_km=radius, limit=len(distances)
                )
                self.assertEqual([row.iata for row in rows], expected)

    def test_brussels_point_and_unchanged_madrid(self):
        self.assertEqual(airport_geo("BRU"), ("Europe/Brussels", 50.901402, 4.48444))
        self.assertEqual(airport_geo("MAD"), ("Europe/Madrid", 40.4936, -3.56676))
        nearby = lookup_airports("50.9014,4.4844", radius_km=0.1, scheduled_only=True)
        self.assertEqual([row.iata for row in nearby], ["BRU"])
        self.assertNotIn("MADLEMDES", _airport_service.COORDINATE_CORRECTIONS)
        keys = set(_airport_service.SCHEDULED.split() + _airport_service.UNSCHEDULED.split())
        for key, (old, new) in _airport_service.COORDINATE_CORRECTIONS.items():
            with self.subTest(key=key):
                self.assertGreater(great_circle_km(old, new), 5)
                self.assertIn(key, keys)

    def test_future_catalogue_changes_and_duplicate_iata_preserve_original_points(self):
        header = "iata,icao,country,lat,lon,tz\n"
        original = "BRU,EBBR,BE,50.5405,4.2904,Europe/Brussels\n"
        cases = [
            (original, (50.901402, 4.48444)),
            (original.replace("50.5405", "50.91"), (50.91, 4.2904)),
            (original.replace("4.2904", "4.48"), (50.5405, 4.48)),
            (original.replace("EBBR", "EBLG"), (50.5405, 4.2904)),
            (original.replace(",BE,", ",FR,"), (50.5405, 4.2904)),
            (original * 2, (50.5405, 4.2904)),
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "airports.csv"
            for rows, point in cases:
                path.write_text(header + rows, encoding="utf-8")
                with (
                    self.subTest(rows=rows),
                    patch.object(airports, "_read_geography", airports._read_geography.__wrapped__),
                    patch.object(airports, "_package_file", return_value=path),
                ):
                    self.assertEqual(airport_geo("BRU"), ("Europe/Brussels", *point))

    def test_filter_before_limit_in_radius_and_text_modes(self):
        area = lookup_airports("LHR", radius_km=55)
        by_code = {row.iata: row for row in area}
        self.assertIs(by_code["BQH"].scheduled_service, False)
        self.assertEqual(by_code["LHR"].to_dict()["metro"], "LON")
        limited = lookup_airports("LHR", limit=3, radius_km=55, scheduled_only=True)
        self.assertEqual([r.iata for r in limited], ["LHR", "LCY", "LGW"])
        with patch.object(airports, "_service_index", return_value={"STN": True}):
            self.assertEqual(lookup_airports("London", scheduled_only=True, limit=1)[0].iata, "STN")
            self.assertEqual(lookup_airports("LHR", scheduled_only=True), ())
            unknown = lookup_airports("LHR", radius_km=0)[0].to_dict()
            self.assertIsNone(unknown["scheduled_service"])

    def test_exact_distance_precedes_rounding_limit_and_tie_break(self):
        geo = {
            "MAD": ("Europe/Madrid", 0.0, -0.01),
            "BCN": ("Europe/Madrid", 0.0, 0.01),
            "EAS": ("Europe/Madrid", 0.0, 0.0099),
        }
        with (
            patch.object(airports, "_airport_geo_index", return_value=geo),
            patch.object(airports, "_latitude_bands", airports._latitude_bands.__wrapped__),
        ):
            threshold = great_circle_km((0, 0), (0, 0.01))
            rows = lookup_airports("0,0", radius_km=threshold)
            self.assertEqual([r.iata for r in rows], ["EAS", "BCN", "MAD"])
            self.assertEqual([r.distance_km for r in rows], [1.1, 1.1, 1.1])
            self.assertEqual(lookup_airports("0,0", radius_km=1.105), rows[:1])
            self.assertEqual(lookup_airports("0,0", radius_km=threshold, limit=2), rows[:2])

    def test_antimeridian(self):
        with (
            patch.object(
                airports,
                "_airport_geo_index",
                return_value={"AKL": ("Pacific/Auckland", 0, -179.9)},
            ),
            patch.object(airports, "_latitude_bands", airports._latitude_bands.__wrapped__),
        ):
            result = lookup_airports("0,179.9", radius_km=23)
            self.assertEqual(result[0].distance_km, 22.2)
            self.assertFalse(lookup_airports("0,179.9", radius_km=22))

    def test_refuse_ambiguous_centers_invalid_radius_or_limit(self):
        for value in ("LON", "Paris", "XXX", "91,0", "0,-181", "0,", "1,2,3", "nan,0", "0,inf"):
            with self.subTest(center=value), self.assertRaises(ValueError):
                lookup_airports(value, radius_km=50)
        for value in (-1, float("nan"), float("inf"), True, "4", 10**400):
            with self.subTest(radius=value), self.assertRaisesRegex(ValueError, "radius_km"):
                lookup_airports("MAD", radius_km=value)
        for value in (-1, 0, False, 1.5):
            with self.subTest(limit=value), self.assertRaisesRegex(ValueError, "limit"):
                lookup_airports("MAD", radius_km=10, limit=value)
        with self.assertRaisesRegex(ValueError, "scheduled_only"):
            lookup_airports("MAD", scheduled_only=1)


class AirportServiceTests(unittest.TestCase):
    def test_installed_icao_and_country_must_match_unique_iata(self):
        data = """iata,icao,country,lat,lon,tz
LHR,EGLL,GB
BQH,EGKB,GB
MAD,LEBL,ES
EAS,LESO,FR
BIO,LEBB,ES
BIO,LEBB,ES
"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "airports.csv"
            path.write_text(data, encoding="utf-8")
            airports._by_code()  # Load the actual catalogue before patching its CSV.
            with (
                patch.object(airports, "_package_file", return_value=path),
                patch.object(airports, "_read_geography", airports._read_geography.__wrapped__),
            ):
                self.assertEqual(airports._service_index.__wrapped__(), {"LHR": True, "BQH": False})

    def test_offline_regeneration_records_digest_and_discards_ambiguous_or_unowned_flags(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "build_airport_service.py"
        render = runpy.run_path(str(script))["render"]
        day = date(*_isolate.FROZEN_TODAY)
        data = """iata_code,icao_code,iso_country,scheduled_service,type,latitude_deg,longitude_deg
MAD,LEMD,ES,yes,large_airport,40.5,-3.56
BQH,EGKB,GB,no,small_airport,nan,4.48
BRU,EBBR,BE,yes,large_airport,50.901402,4.48444
STN,EGLL,GB,yes,large_airport,45,10
LGW,EGKK,FR,yes,large_airport,45,10
EAS,LESO,ES,yes,medium_airport,45,10
EAS,,ES,no,small_airport,45,10
BIO,LEBB,ES,,medium_airport,45,10
LHR,EGLL,GB,yes,closed_airport,45,10
"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "airports.csv"
            path.write_text(data, encoding="utf-8")
            first = render(path, day)
            self.assertEqual(render(path, day), first)
            self.assertIn(day.isoformat(), first)
            self.assertIn(hashlib.sha256(path.read_bytes()).hexdigest(), first)
            self.assertIn(version("airportsdata"), first)
            changes = ast.literal_eval(first.split("COORDINATE_CORRECTIONS = ")[1])
            self.assertEqual(changes, {"BRUEBBRBE": ((50.5405, 4.2904), (50.901402, 4.48444))})
            self.assertIn("MADLEMDES", first)
            self.assertIn("BQHEGKBGB", first)
            for missing in ("EAS", "BIO", "LHR"):
                self.assertNotIn(missing, first)
            path.write_text("invalid", encoding="utf-8")
            with self.assertRaises(ValueError):
                render(path, day)
