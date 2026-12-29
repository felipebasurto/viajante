"""Offline matrix planning and replay. Run with uv run --locked python scripts/bench_matrix.py."""

import argparse
import gc
import hashlib
import json
import platform
import statistics
import sys
import time
import tracemalloc
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

import _isolate  # noqa: E402, F401

from test_matrix_scale import SCALES, plan_axes, replay_pages  # noqa: E402
from viajante import matrix  # noqa: E402
from viajante.runtime import package_version  # noqa: E402


def measure(origins, destinations, repeat):
    axes = plan_axes(origins, destinations)
    reference = origins * destinations * 31 * 3
    with patch(
        "viajante.flights.search_flights", side_effect=AssertionError("unexpected shop")
    ) as shop:
        warm = matrix.search_matrix(**axes)
        plan = warm["matrix"]
        if plan["valid"] != reference or plan["allocated"] or len(warm["preview"]) != 5:
            raise AssertionError("Unexpected product or preview size")
        samples = []
        for _ in range(repeat):
            start = time.perf_counter_ns()
            matrix.search_matrix(**axes)
            samples.append(time.perf_counter_ns() - start)
        # Tracing allocation changes elapsed time, so use a separate invocation.
        gc.collect()
        tracemalloc.start()
        try:
            matrix.search_matrix(**axes)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    return dict(
        shape=[origins, destinations, 31, 3],
        plan_id=plan["plan_id"],
        matrix_version=plan["version"],
        reference=reference,
        valid=plan["valid"],
        preview=len(warm["preview"]),
        allocated=plan["allocated"],
        search_calls=shop.call_count,
        warm_median_ms=round(statistics.median(samples) / 1e6, 3),
        peak_traced_bytes=peak,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=7, help="timed runs per plan (default 7)")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    report = dict(
        viajante_version=package_version(),
        python=platform.python_version(),
        platform=platform.system(),
        machine=platform.machine(),
        matrix_sha256=hashlib.sha256(Path(matrix.__file__).read_bytes()).hexdigest(),
        repeat=args.repeat,
        plans=[measure(n, m, args.repeat) for n, m in SCALES],
        simulated_replay=replay_pages(),
    )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
