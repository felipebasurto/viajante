"""Offline grid equality and restart check. No provider or benchmark fixtures."""

import os
import sys
import tempfile
from datetime import timedelta
from itertools import product
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from test_batch import GRID, START, response  # noqa: E402
from viajante.batch import _Grid, search_batch  # noqa: E402


def reference(spec):
    for a, b, offset, length in product(
        GRID["origins"], GRID["destinations"], range(31), spec["nights"]
    ):
        day = START + timedelta(offset)
        yield dict(
            routes=[f"{a}-{b}:{day}:{day + timedelta(length)}"],
            trip="rt",
            adults=1,
            currency="USD",
            fetch="sweep",
            max_stops=1,
        )


def enumerate_grid(spec):
    grid = _Grid(spec)
    start = perf_counter()
    for i, params in zip(range(grid.valid), reference(spec), strict=True):
        assert grid.cell(i) == params
    return grid.valid / (perf_counter() - start)


def restart():
    spec = dict(GRID, origins=GRID["origins"] * 2, windows=GRID["windows"] * 2)
    plan = search_batch(spec)
    assert plan["valid"] == 18600 and plan["duplicates"] == 55800
    sent = 0
    expected = reference(spec)

    def fixture(params):
        nonlocal sent
        assert params == next(expected)
        sent += 1
        return response("no_results")

    with (
        tempfile.TemporaryDirectory() as directory,
        patch.dict(os.environ, VIAJANTE_STATE_DIR=directory),
        patch("viajante.batch._shop", fixture),
    ):
        for stop in (6882, 18600):
            while sent < stop:
                size = min(31, stop - sent)
                page = search_batch(
                    spec, batch_id=plan["batch_id"], budget=size, cursor=sent, limit=size, full=True
                )
                assert page["used"] == len(page["cells"]) == size
                for i, cell in enumerate(page["cells"], sent - size):
                    assert cell["index"] == i and cell["result"] == response("no_results")
            assert page["progress"]["provider_empty"] == stop
            print("checkpoint", stop, page["progress"], flush=True)
        assert next(expected, None) is None
        assert search_batch(spec, batch_id=plan["batch_id"], budget=1)["used"] == 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--rate"]:
        print(enumerate_grid(GRID))
    else:
        restart()
        print(
            "1,860,000 cells verified against product; cells/s:",
            enumerate_grid(dict(GRID, nights=list(range(1, 301)))),
        )
