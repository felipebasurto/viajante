"""Plan or price one page of a flight matrix from the terminal."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from viajante.defaults import MAX_NIGHTS, MAX_OFFERS, MAX_PAGE, MAX_STAYS
from viajante.storage import write_json_atomic


def _numbers(value: str) -> list[int]:
    parts = [part.strip() for part in value.split(",")]
    if not all(part.isdecimal() for part in parts):
        raise argparse.ArgumentTypeError("expected comma-separated integers")
    return [int(part) for part in parts]


def _nights(value: str) -> list[int]:
    if "-" not in value:
        return _numbers(value)
    first, _, last = value.partition("-")
    if first.isdecimal() and last.isdecimal():
        lo, hi = int(first), int(last)
        if 1 <= lo <= hi <= MAX_NIGHTS and hi - lo < MAX_STAYS:
            return list(range(lo, hi + 1))
    raise argparse.ArgumentTypeError(
        f"expected a list or ascending range of up to {MAX_STAYS} stays within 1-{MAX_NIGHTS}"
    )


def add_matrix_flags(parser: argparse.ArgumentParser) -> None:
    for name in ("origins", "destinations"):
        parser.add_argument(
            f"--{name}", required=True, metavar="IATA[,IATA...]", help="Individual airport codes"
        )
    parser.add_argument("--start", required=True, metavar="YYYY-MM-DD", help="First departure")
    parser.add_argument("--end", required=True, metavar="YYYY-MM-DD", help="Last departure")
    parser.add_argument(
        "--nights",
        type=_nights,
        metavar="N[,N...]",
        help="Round-trip stays, e.g. 2,4 or 2-4 inclusive (default one-way)",
    )
    for name in ("depart", "return"):
        parser.add_argument(
            f"--{name}-weekdays",
            type=_numbers,
            metavar="N[,N...]",
            help="ISO weekdays, Monday 1 through Sunday 7"
            + (" (requires --nights)" if name == "return" else ""),
        )
    parser.add_argument("--adults", type=int, default=1, help="Number of adults (default 1)")
    parser.add_argument("--price-cap", type=int, help="Maximum fare in the quote currency")
    parser.add_argument(
        "--top", type=int, default=1, help=f"Offers retained per cell, 1-{MAX_OFFERS} (default 1)"
    )
    parser.add_argument(
        "--query-budget",
        type=int,
        default=0,
        help=f"Trips to shop on this page, 0-{MAX_PAGE} (default 0, offline preview)",
    )
    parser.add_argument("--cursor", help="Resume with the same axes, filters and offer limit")
    parser.add_argument("--deadline-seconds", type=float, help="Time limit for the page")


def _print_matrix(result: dict) -> int:
    plan = result["matrix"]
    preview = result["mode"] == "plan"
    currency = plan["axes"]["currency"]
    print(
        f"{'Preview' if preview else 'Page'}  {currency}  "
        f"{plan['requested']} requested  {plan['valid']} valid  "
        f"{plan['allocated']} allocated  {result['remaining']} remaining"
    )
    if not preview:
        print(f"  {result['status']}  {result['completeness']}")
    cells = result["preview"] if preview else result["cells"]
    if cells:
        columns = "       #  Route    Depart      Return      Nights"
        print(columns if preview else columns + "        Fare    Δ page low")
    failures = 0
    for i, cell in enumerate(cells):
        line = (
            f"{cell['index']:8}  {cell['origin']}-{cell['destination']}  {cell['departure_date']}  "
            f"{cell['return_date'] or '—':10}  {cell['nights'] or '—':>6}"
        )
        if not preview:
            row = result["queries"][i]
            if cell["price"] is None:
                line += f"  {cell['empty_reason'] or 'not_loaded'}"
            else:
                line += (
                    f"  {cell['price']!s:>10}  {cell['price_delta']:+12}  "
                    f"{cell['price_delta_pct']:+.2f}%"
                )
            if row.get("error"):
                failures += 1
                line += f"  {row['error']['code']}  {row['error']['message']}"
            for error in row.get("page_errors", ()):
                line += f"  {error['code']}  {error['message']}"
        print(line)
    if result["next_cursor"]:
        print(f"--cursor {result['next_cursor']}")
    if not failures:
        return 0
    return 2 if failures == len(cells) else 3


def run_matrix(args: argparse.Namespace) -> int:
    from viajante.matrix import search_matrix

    try:
        result = search_matrix(
            args.origins.split(","),
            args.destinations.split(","),
            args.start,
            args.end,
            nights=args.nights,
            depart_weekdays=args.depart_weekdays,
            return_weekdays=args.return_weekdays,
            currency=args.currency,
            country=args.country,
            max_stops=args.max_stops,
            adults=args.adults,
            cabin=args.cabin,
            price_cap=args.price_cap,
            top=args.top,
            query_budget=args.query_budget,
            cursor=args.cursor,
            deadline_seconds=args.deadline_seconds,
            proxy=args.proxy,
            progress=lambda line: print(line, file=sys.stderr),
        )
        code = _print_matrix(result)
        if args.save:
            destination = Path(args.save)
            write_json_atomic(result, destination)
            print(f"\nSaved {destination}")
        return code
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
