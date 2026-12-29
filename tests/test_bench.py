from __future__ import annotations

import _isolate  # noqa: F401
import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

from viajante.bench import (
    LIVE_ENV,
    MIN_PARSED_CARDS,
    REQUIRED_FIXTURE_NAMES,
    REQUIRED_FLIGHT_TOP,
    REQUIRED_UNNAMED_BAGGAGE_BUFFER,
    BenchIntegrityError,
    BenchReport,
    check_product_defaults,
    format_report,
    maybe_live_sweep,
    parse_corpus,
    repo_root,
    run_bench,
    validate_corpus,
)
from viajante.cli import main
from viajante.flights import DEFAULT_TOP
from viajante.models import FlightQuery, QueryFailure, QuerySuccess, SearchError, SearchErrorCode
from viajante.quote import resolve_baggage_buffer


def _copy_corpus(tmp: Path) -> Path:
    root = repo_root()
    dest = tmp / "checkout"
    (dest / "tests").mkdir(parents=True)
    shutil.copytree(root / "tests" / "bench", dest / "tests" / "bench")
    (dest / "pyproject.toml").write_text(
        (root / "pyproject.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return dest


class BenchCorpusTests(unittest.TestCase):
    def test_parse_corpus_uses_checked_in_owned_fixtures(self) -> None:
        stats = parse_corpus()
        self.assertGreaterEqual(stats.files, len(REQUIRED_FIXTURE_NAMES))
        self.assertGreaterEqual(stats.cards, MIN_PARSED_CARDS)
        self.assertGreater(stats.bytes_read, 0)
        names = {path.name for path in (repo_root() / "tests" / "bench").iterdir()}
        self.assertTrue(REQUIRED_FIXTURE_NAMES.issubset(names))

    def test_manifest_lists_only_required_owned_files(self) -> None:
        fixtures = validate_corpus()
        listed = {row["name"] for row in fixtures}
        self.assertEqual(listed, REQUIRED_FIXTURE_NAMES)
        for row in fixtures:
            self.assertGreater(row["bytes"], 0)

    def test_empty_fixture_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checkout = _copy_corpus(Path(tmp))
            target = checkout / "tests" / "bench" / "shopping-one-stop.wrb"
            target.write_text("", encoding="utf-8")
            with self.assertRaises(BenchIntegrityError) as ctx:
                validate_corpus(checkout)
            self.assertIn("empty fixture", str(ctx.exception))

    def test_dropped_manifest_name_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checkout = _copy_corpus(Path(tmp))
            path = checkout / "tests" / "bench" / "manifest.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            data["fixtures"] = [row for row in data["fixtures"] if row["name"] != "cards-best.html"]
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(BenchIntegrityError) as ctx:
                validate_corpus(checkout)
            self.assertIn("dropped required fixtures", str(ctx.exception))

    def test_product_defaults_stay_pinned(self) -> None:
        check_product_defaults()
        self.assertEqual(DEFAULT_TOP, REQUIRED_FLIGHT_TOP)
        self.assertEqual(resolve_baggage_buffer(None, "EUR"), REQUIRED_UNNAMED_BAGGAGE_BUFFER)

    def test_committed_baseline_has_a_real_score(self) -> None:
        path = repo_root() / "bench-baseline.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertIsInstance(data["git_sha"], str)
        self.assertGreaterEqual(len(data["git_sha"]), 7)
        self.assertIsInstance(data["tests_ms"], int)
        self.assertIsInstance(data["parse_ms"], int)
        self.assertIsInstance(data["score_ms"], int)
        self.assertGreater(data["tests_ms"], 0)
        self.assertGreaterEqual(data["parse_ms"], 0)
        self.assertEqual(data["score_ms"], data["tests_ms"] + data["parse_ms"])


class BenchReportTests(unittest.TestCase):
    def test_ok_block_is_machine_readable(self) -> None:
        text = format_report(BenchReport(gate="ok", tests_ms=531, parse_ms=12, score_ms=543))
        self.assertEqual(
            text,
            "gate: ok\ntests_ms: 531\nparse_ms: 12\nscore_ms: 543\n",
        )
        self.assertNotIn("sweep_ms", text)

    def test_ok_block_can_include_optional_sweep(self) -> None:
        text = format_report(
            BenchReport(
                gate="ok",
                tests_ms=531,
                parse_ms=12,
                score_ms=543,
                sweep_ms=1800,
            )
        )
        self.assertIn("sweep_ms: 1800\n", text)
        self.assertTrue(text.startswith("gate: ok\n"))

    def test_refused_sweep_is_named_by_status_not_timed(self) -> None:
        text = format_report(
            BenchReport(
                gate="ok",
                tests_ms=531,
                parse_ms=12,
                score_ms=543,
                sweep_status="rate_limited",
            )
        )
        self.assertIn("sweep_status: rate_limited\n", text)
        self.assertNotIn("sweep_ms", text)

    def test_fail_block_has_no_score(self) -> None:
        text = format_report(BenchReport(gate="fail", detail="ruff check failed"))
        self.assertEqual(text, "gate: fail\n")
        self.assertNotIn("score_ms", text)
        self.assertNotIn("tests_ms", text)


class BenchCliTests(unittest.TestCase):
    def test_cli_wires_to_run_bench(self) -> None:
        with patch("viajante.bench.run_bench", return_value=0) as bench:
            code = main(["bench"])
        self.assertEqual(code, 0)
        bench.assert_called_once_with()

    def test_gate_fail_exits_nonzero_without_a_score(self) -> None:
        with patch(
            "viajante.bench.run_gate",
            return_value=(False, "ruff check failed (exit 1)\nbogus", 12),
        ):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = run_bench()
        self.assertEqual(code, 1)
        self.assertEqual(stdout.getvalue(), "gate: fail\n")
        self.assertNotIn("score_ms", stdout.getvalue())
        self.assertIn("ruff check failed", stderr.getvalue())

    def test_integrity_fail_exits_nonzero_without_a_score(self) -> None:
        with patch(
            "viajante.bench.check_product_defaults",
            side_effect=BenchIntegrityError("DEFAULT_TOP must stay 8"),
        ):
            stdout = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                code = run_bench()
        self.assertEqual(code, 1)
        self.assertEqual(stdout.getvalue(), "gate: fail\n")
        self.assertNotIn("score_ms", stdout.getvalue())

    def test_live_env_is_off_by_default(self) -> None:
        with (
            patch("viajante.bench.run_gate", return_value=(True, "", 10)),
            patch("viajante.bench.parse_corpus"),
            patch("viajante.bench.time.perf_counter", return_value=1.0),
            patch("viajante.bench.maybe_live_sweep") as live,
            patch.dict("os.environ", {LIVE_ENV: ""}),
        ):
            stdout = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                code = run_bench()
        self.assertEqual(code, 0)
        live.assert_not_called()
        self.assertIn("score_ms: 10\n", stdout.getvalue())
        self.assertNotIn("sweep_ms", stdout.getvalue())

    def test_maybe_live_sweep_does_not_touch_the_network_when_off(self) -> None:
        with (
            patch.dict("os.environ", {LIVE_ENV: ""}),
            patch("viajante.bench.search_flights") as search,
        ):
            self.assertIsNone(maybe_live_sweep())
            search.assert_not_called()

    def test_live_sweep_reports_a_refused_sweep_as_its_status(self) -> None:
        refused = QueryFailure(
            query=FlightQuery("JFK", "LHR", date(2030, 1, 1)),
            error=SearchError(code=SearchErrorCode.BLOCKED, message="Not sent.", rate_limited=True),
        )
        with (
            patch.dict("os.environ", {LIVE_ENV: "1"}),
            patch("viajante.bench.search_flights", return_value=MagicMock(queries=(refused,))),
        ):
            self.assertEqual(maybe_live_sweep(), (None, "rate_limited"))

    def test_live_sweep_times_a_sweep_google_answered(self) -> None:
        answered = QuerySuccess(
            query=FlightQuery("JFK", "LHR", date(2030, 1, 1)),
            raw_count=0,
            eligible_count=0,
            offers=(),
        )
        with (
            patch.dict("os.environ", {LIVE_ENV: "1"}),
            patch("viajante.bench.search_flights", return_value=MagicMock(queries=(answered,))),
            patch("viajante.bench.time.perf_counter", side_effect=[1.0, 1.25]),
        ):
            self.assertEqual(maybe_live_sweep(), (250, "ok"))

    def test_bench_help_lists_the_command(self) -> None:
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            code = main(["bench", "--help"])
        self.assertEqual(code, 0)
        help_text = buffer.getvalue()
        self.assertIn("viajante bench", help_text)
        self.assertNotIn("--skip", help_text)
        self.assertNotIn("--top", help_text)


if __name__ == "__main__":
    unittest.main()
