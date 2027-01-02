"""CLI parser and dispatch. Load providers only after parsing a search command."""

from __future__ import annotations

import argparse
import os
import sys
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Sequence, get_args

from viajante.deals_cli import add_parsers as add_deals_parsers
from viajante.deals_cli import run_deals, run_profile
from viajante.defaults import (
    DEFAULT_EXPLORE_TOP,
    DEFAULT_MIN_CONNECTION_HOURS,
    DEFAULT_SPLIT_HUBS,
    FLIGHT_SEARCH_SORTS,
    FLIGHT_SORTS,
    MAX_DATE_WINDOW_DAYS,
    MAX_EXPLORE_TOP,
    MAX_FLEX_DAYS,
    MAX_SPLIT_HUBS,
)
from viajante.history_cli import add_parsers as add_history_parsers
from viajante.history_cli import run_history, run_watch
from viajante.matrix_cli import add_matrix_flags, run_matrix
from viajante.models_common import DEFAULT_TOP, FlightCabin, format_money, normalize_trip_kind
from viajante.runtime import package_version
from viajante.storage import reports_payload, write_json_atomic

if TYPE_CHECKING:
    from viajante.models_awards import TransferPath

FLIGHTS_EXAMPLES = """\
Examples:
  viajante flights JFK-LHR:2027-03-15
  viajante flights JFK-LHR:2027-03-15 --nearby-days 1
  viajante flights BOS-LHR:2027-03-18 --nearby --fetch sweep
  viajante flights JFK-NRT:2027-04-09:2027-04-20 --currency USD
  viajante flights --trip rt LAX-NRT:2027-04-12:2027-04-26 --fetch sweep
  viajante flights SYD-AKL:2027-05-03 AKL-SYD:2027-05-10 --max-stops 0 --currency AUD
  viajante flights JFK-LHR:2027-03-15,2027-03-16 --top 5 --sort fare --save results/search.json
  viajante flights JFK-LHR:2027-03-15 --fetch sweep
  viajante flights LAX-NRT:2027-04-12 --fetch sweep --max-layover 8
  viajante flights JFK-LHR:2027-03-15 --fetch detail
  viajante flights JFK-LHR:2027-03-15 --exclude-airlines F9,NK --depart-window 7-12 --fetch sweep
  viajante flights JFK-LHR:2027-03-15 --depart-window 06:00-20:00 --sort duration
  viajante flights JFK-LHR:2027-03-15 --airlines BA,AA --sort duration
  viajante flights JFK-LHR:2027-03-15 --price-cap 200 --fetch sweep
  viajante flights JFK-LHR:2027-03-15 --carry-on --fetch sweep
  viajante flights JFK-LHR:2027-03-15 --depart-before 18:30 --arrive-after 08:00 --fetch sweep
  viajante flights JFK-LHR:2027-03-15 --less-emissions --hide-separate-tickets --fetch sweep
  viajante flights JFK-LHR:2027-03-15 --max-duration 16 --min-layover 1 --max-layover 8
  viajante flights JFK-SIN:2027-05-03 --via IST --exclude-via DXB --fetch sweep
  viajante flights JFK-NRT:2027-05-03 --split-tickets --split-via LAX,SFO
  viajante flights --trip rt JFK-NRT:2027-05-03:2027-05-17 --split-tickets
"""

DATES_EXAMPLES = """\
Examples:
  viajante dates LAX-NRT --from 2027-04-01 --to 2027-04-30
  viajante dates JFK-LHR --from 2027-03-01 --to 2027-03-14
  viajante dates BOS-LHR --from 2027-05-01 --to 2027-05-30 --nights 5
  viajante dates BOS-LHR --from 2027-03-01 --to 2027-03-14 --nearby
  viajante dates JFK-LHR --from 2027-03-01 --to 2027-03-14 --depart-window 7-12
  viajante dates JFK-LHR --from 2027-03-01 --to 2027-03-14 --max-layover 3
  viajante dates JFK-LHR --from 2027-03-01 --to 2027-03-14 --sort duration
"""

FLEX_EXAMPLES = """\
Examples:
  viajante flex BOS-LHR --around 2027-03-12 --flex 3 --nights 7
  viajante flex JFK-LHR --around 2027-03-15 --flex 3
  viajante flex BOS-LHR --around 2027-03-12 --flex 3 --nearby
  viajante flex JFK-LHR --around 2027-03-15 --flex 3 --depart-window 06:00-20:00
  viajante flex JFK-LHR --around 2027-03-15 --flex 3 --max-layover 3
"""

EXPLORE_EXAMPLES = """\
Examples:
  viajante explore JFK --from 2027-03-15 --days 7
  viajante explore JFK --from 2027-03-15 --days 7 --sort duration
  viajante explore NRT --month 2027-04
  viajante explore SIN --from 2027-03-01 --price-cap 200
  viajante explore LHR --from 2027-03-15 --nearby
  viajante explore JFK --from 2027-03-15 --depart-window 7-12
  viajante explore JFK --from 2027-03-15 --max-layover 3
  viajante explore NRT --from 2027-03-15 --days 7 --exclude-regions asia
"""

AIRPORTS_EXAMPLES = """\
Examples:
  viajante airports tokyo
  viajante airports london
  viajante airports JFK
  viajante airports EAS --radius-km 100 --scheduled-only
  viajante airports --radius-km 60 -- -33.87,151.21
  (city queries list codes; they do not pick one)
"""

BENCH_EXAMPLES = """\
Examples:
  viajante bench
"""

FEEDBACK_EXAMPLES = """\
Examples:
  viajante feedback
  viajante feedback "The Booking total differs from the card" --no-browser
"""

HOTELS_EXAMPLES = """\
Examples:
  viajante hotels Tokyo 2027-04-12 2027-04-16 --currency JPY
  viajante hotels "Mexico City" 2027-06-04 2027-06-10 --currency MXN --top 5
  viajante hotels Tokyo 2027-04-12 2027-04-16 --currency JPY --entire-home --min-rating 8.5
  viajante hotels Tokyo 2027-04-12 2027-04-16 --currency JPY --compare-cancellation
  viajante hotels Tokyo 2027-04-12 2027-04-16 --currency JPY --save results/hotels.json
  viajante hotels Tokyo 2027-04-12 2027-04-16 --currency JPY --source google --top 3
"""

TRIP_EXAMPLES = """\
Examples:
  viajante trip SIN-MEL:2027-05-06:2027-05-10 --hotel Melbourne --trip rt --adults 2
  viajante trip DUB-JFK:2027-04-09:2027-04-13 --hotel "New York" --fetch sweep --currency USD
  viajante trip LAX-NRT:2027-04-12:2027-04-20 --hotel Tokyo --trip rt --source google
  viajante trip SIN-MEL:2027-05-06:2027-05-10 --hotel Melbourne --trip rt --via DXB
  viajante trip BOS-LHR:2027-03-18:2027-03-22 --hotel London --trip rt --nearby
"""

HIDDEN_CITY_EXAMPLES = """\
Examples:
  viajante hidden-city JFK-LHR:2027-05-15
  viajante hidden-city NRT-SIN:2027-05-03 --return 2027-05-10
  viajante hidden-city GRU-EZE:2027-05-20 --save results/hidden.json
"""

AWARDS_EXAMPLES = """\
Examples:
  viajante awards --offer award.json --cash 1200 --currency USD
  viajante awards --offer award.json --balances balances.json --cash 1800 --currency GBP
"""

RECHECK_EXAMPLES = """\
Examples:
  viajante recheck-offer --offer offer.json
  viajante recheck-offer --offer offer.json --save results/recheck.json
  viajante recheck-offer --offer identity.json --query query.json --currency USD
"""

POINTS_EXAMPLES = """\
Examples:
  viajante points --program aeroplan --points 70000
  viajante points --program avios --points 50000 --balances balances.json
"""


def _add_nearby_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--nearby",
        action="store_true",
        default=False,
        help=(
            "Expand origin or dest to owned same-city IATA and search each as a "
            "labeled alternative (default off; named open-jaw airports stay)"
        ),
    )


def _add_max_stops_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--max-stops",
        type=int,
        default=1,
        choices=[0, 1, 2],
        help="Maximum stops (default 1). 2 means two-or-fewer.",
    )


def _add_cabin_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--cabin",
        default="economy",
        choices=get_args(FlightCabin),
        help="Cabin class (default economy)",
    )


def _add_trip_flag(parser: argparse.ArgumentParser, *, metavar: str, help_text: str) -> None:
    parser.add_argument(
        "--trip",
        default="one-way",
        type=normalize_trip_kind,
        metavar=metavar,
        help=help_text,
    )


def _add_nights_flag(parser: argparse.ArgumentParser, *, help_text: str) -> None:
    parser.add_argument(
        "--nights",
        type=int,
        metavar="N",
        help=help_text,
    )


def _add_save_flag(
    parser: argparse.ArgumentParser, help_text: str = "Write JSON report atomically to FILE"
) -> None:
    parser.add_argument("--save", metavar="FILE", help=help_text)


def _add_hotel_filter_flags(parser: argparse.ArgumentParser, *, standalone: bool = False) -> None:
    parser.add_argument("--rooms", type=int, default=1, help="Hotel rooms (default 1)")
    parser.add_argument(
        "--min-rating",
        type=float,
        metavar="SCORE",
        help="Minimum hotel review score (Booking 0-10; Google Hotels 0-5)",
    )
    parser.add_argument(
        "--entire-home",
        action="store_true",
        help="Require entire homes/apartments (cards with unknown property type may remain)",
    )
    parser.add_argument(
        "--allow-non-refundable",
        action="store_true",
        help="Include non-refundable stays (default filters to free cancellation)",
    )
    parser.add_argument(
        "--source",
        default=None if standalone else "booking",
        choices=["booking", "google", "skiplagged"],
        help=(
            (
                "Google by default. Cancellation comparisons and ratings above 5 use Booking. "
                if standalone
                else "Booking by default. Google uses HTTP. "
            )
            + "Skiplagged is the opt-in "
            "Skiplagged MCP: USD only, up to 10 adults, no entire-home filter."
        ),
    )


def _add_split_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--split-tickets",
        action="store_true",
        default=False,
        help=(
            "Opt in to separately ticketed itineraries built from real one-way quotes: a "
            "self-transfer via a hub for one one-way route, or mixed one-ways for --trip rt. "
            "Not protected: a missed connection between tickets is not rebooked. Costs extra "
            "searches (capped)."
        ),
    )
    parser.add_argument(
        "--split-via",
        metavar="CODES",
        help="Comma-separated hub IATA codes (default: layover airports in the packaged results)",
    )
    parser.add_argument(
        "--split-max-hubs",
        type=int,
        metavar="N",
        help=(
            f"Hubs to try (default {DEFAULT_SPLIT_HUBS}, or all named with --split-via; "
            f"at most {MAX_SPLIT_HUBS})"
        ),
    )
    parser.add_argument(
        "--split-min-connection",
        type=float,
        metavar="HOURS",
        help=(
            f"Minimum hub connection between tickets (default {DEFAULT_MIN_CONNECTION_HOURS:g}; "
            "a planning default, not provider evidence)"
        ),
    )
    parser.add_argument(
        "--split-overnight",
        action="store_true",
        default=False,
        help="Also search the second ticket on the next day (one more search per hub)",
    )
    parser.add_argument(
        "--split-leg-stops",
        type=int,
        choices=[0, 1, 2],
        help="Maximum stops on each hub ticket (default 0)",
    )


def _add_flight_query_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--adults", type=int, default=1, help="Number of adults (default 1)")
    parser.add_argument(
        "--children",
        type=int,
        default=0,
        help="Children aged 2-11 (default 0)",
    )
    parser.add_argument(
        "--infants-in-seat",
        type=int,
        default=0,
        help="Infants in their own seat (default 0)",
    )
    parser.add_argument(
        "--infants-on-lap",
        type=int,
        default=0,
        help="Infants on lap (default 0)",
    )
    _add_cabin_flag(parser)
    _add_currency_country_flags(parser)
    _add_proxy_flag(parser)


def _add_proxy_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--proxy",
        metavar="URL",
        help=(
            "HTTP(S) proxy for sweep fetch (curl_cffi Chrome TLS). Detail/Playwright is unchanged."
        ),
    )


def _add_currency_country_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--currency",
        metavar="CODE",
        help=(
            "ISO 4217 for Google curr. Unnamed infers from the named origin airport's "
            "country (JFK USD, LHR GBP, NRT JPY, GRU BRL). Required when that mapping "
            "is unproven. A city with several airports, Europe, unnamed origin, or two "
            "possible currencies does not pick: ask or error. Do not invent IATA, gl, "
            "or ISO 4217 from vibe. Viajante does not convert; the caller may convert "
            "for the user."
        ),
    )
    parser.add_argument(
        "--country",
        metavar="CC",
        help="ISO country for Google gl. Omitted when unset. Do not invent gl from vibe.",
    )


def _add_baggage_buffer_flag(parser: argparse.ArgumentParser, extra: str = "") -> None:
    help_text = (
        "Ranking add-on in the quote currency. Unnamed is 0. Named value is used "
        "as-is. Viajante does not invent a bag fee."
    )
    if extra:
        help_text = f"{help_text} {extra}"
    parser.add_argument(
        "--baggage-buffer",
        type=int,
        metavar="N",
        help=help_text,
    )


def _add_flight_only_filters(parser: argparse.ArgumentParser) -> None:
    """Filters only the one-way `flights` search takes; the other commands do not send them."""
    parser.add_argument(
        "--depart-before",
        metavar="HH:MM",
        help=(
            "Keep local departures at or before HH:MM. Sent to the public page as the "
            "latest departure hour, then checked on each offer's clock"
        ),
    )
    parser.add_argument(
        "--arrive-after",
        metavar="HH:MM",
        help=(
            "Keep local arrivals at or after HH:MM. Sent to the public page as the "
            "earliest arrival hour, then checked on each offer's clock"
        ),
    )
    parser.add_argument(
        "--less-emissions",
        action="store_true",
        help="Ask the public page for less-emissions flights only (one-way, fetch auto or sweep)",
    )
    parser.add_argument(
        "--hide-separate-tickets",
        action="store_true",
        help=(
            "Ask the public page to hide separate and self-transfer tickets "
            "(one-way, fetch auto or sweep)"
        ),
    )
    parser.add_argument(
        "--exclude-basic-economy",
        action="store_true",
        help=(
            "Refused: the public page shows no echo of the basic-economy exclusion, "
            "so viajante cannot prove it applied"
        ),
    )


def _add_owned_shop_filters(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--bags",
        type=int,
        metavar="N",
        help="Checked bags requested; unverifiable on public-page transport (omit to leave unset)",
    )
    parser.add_argument(
        "--carry-on",
        nargs="?",
        const=1,
        type=int,
        metavar="N",
        help="Cabin bags for the whole party. Bare --carry-on means 1. Checked --bags is refused",
    )
    parser.add_argument(
        "--price-cap",
        type=int,
        metavar="AMOUNT",
        help="Drop owned fares above this amount in the quote currency (omit to leave unset)",
    )
    parser.add_argument(
        "--airlines",
        metavar="CODES",
        help="Airline IATA codes on the shopping request (comma-separated, e.g. BA,KL)",
    )
    parser.add_argument(
        "--exclude-airlines",
        metavar="CODES",
        help="Airline IATA codes to exclude from shopping (comma-separated, e.g. DL)",
    )
    parser.add_argument(
        "--alliance",
        metavar="NAMES",
        help="Restrict the shopping request to these alliances (oneworld, skyteam, star)",
    )
    parser.add_argument(
        "--exclude-alliance",
        metavar="NAMES",
        help="Exclude these alliances from the shopping request (oneworld, skyteam, star)",
    )
    parser.add_argument(
        "--via",
        metavar="CODES",
        help=(
            "Keep connecting offers whose parsed layover matches these IATA codes "
            "(comma-separated). Post-filter only; unknown layover cannot prove a via"
        ),
    )
    parser.add_argument(
        "--exclude-via",
        metavar="CODES",
        help=(
            "Drop connecting offers whose parsed layover matches these IATA codes "
            "(comma-separated). Unknown layover stays"
        ),
    )
    parser.add_argument(
        "--no-overnight",
        metavar="CODES",
        help=(
            "Drop offers whose owned layover city+clock is overnight at these IATA codes "
            "(or any). Unknown city/clock cannot prove exclude"
        ),
    )
    parser.add_argument(
        "--require-overnight",
        metavar="CODES",
        help=(
            "Keep only offers with an owned overnight layover at these IATA codes "
            "(or any). Unknown city/clock cannot prove include"
        ),
    )
    parser.add_argument(
        "--exclude-airports",
        metavar="CODES",
        help=(
            "Drop named origin/dest IATA in this list (comma-separated). "
            "Explore catalog dests with those codes are dropped. Nearby cannot "
            "sneak an excluded same-city code back. Unnamed stays unset"
        ),
    )
    parser.add_argument(
        "--include-airports",
        metavar="CODES",
        help=(
            "Keep only dests whose IATA is in this list (comma-separated). "
            "Explore catalog dests not in the list are dropped before shop. "
            "Dates/flex/flights keep only when dest is in the list (or nearby "
            "already produced an owned same-city code in the list). Exclude "
            "wins on overlap. Unnamed stays unset (full catalog)"
        ),
    )
    parser.add_argument(
        "--depart-window",
        metavar="START-END",
        help="Keep local departures in START-END inclusive (hours 6-20 or clocks 06:00-20:00)",
    )
    parser.add_argument(
        "--arrive-before",
        metavar="HH:MM",
        help=(
            "Keep local arrivals at or before HH:MM. Post-filter on owned offer clocks; "
            "unknown arrival cannot prove the bound"
        ),
    )
    parser.add_argument(
        "--depart-after",
        metavar="HH:MM",
        help=(
            "Keep local departures at or after HH:MM. Post-filter on owned offer clocks; "
            "unknown departure cannot prove the bound"
        ),
    )
    parser.add_argument(
        "--max-layover",
        type=float,
        metavar="HOURS",
        help="Drop 1-stop offers whose layover exceeds HOURS (shop cards only)",
    )
    parser.add_argument(
        "--min-layover",
        type=float,
        metavar="HOURS",
        help="Drop 1-stop offers whose layover is shorter than HOURS (shop cards only)",
    )
    parser.add_argument(
        "--max-duration",
        type=float,
        metavar="HOURS",
        help="Drop offers whose elapsed time exceeds HOURS (shop cards only)",
    )


def save_report(
    args: argparse.Namespace, result: object, *, extra: Optional[dict[str, object]] = None
) -> None:
    if args.save:
        destination = Path(args.save)
        write_json_atomic({**reports_payload(result), **(extra or {})}, destination)
        print(f"\nSaved {destination}")


def _run_points(args: argparse.Namespace) -> int:
    from viajante.points import compare_award, load_award_offer, load_balances, transfer_paths

    try:
        award = load_award_offer(Path(args.offer)) if args.cmd == "awards" else None
        balances = load_balances(Path(args.balances)) if args.balances else ()
        if award is None:
            paths = transfer_paths(args.program, args.points, balances)
            if not paths:
                print(f"No local transfer partner is recorded for {args.program}.")
            _print_transfers(paths)
            return 0
        if args.cash is not None and args.cash <= 0:
            raise ValueError("--cash must be positive")
        report = compare_award(
            award, cash_price=args.cash, currency=args.currency, balances=balances
        )
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"\n=== {report.award.origin} -> {report.award.destination}  "
        f"{report.award.departure_date.isoformat()} ({report.award.program}) ==="
    )
    print(
        f"points {report.award.points}  evidence {report.award.evidence}  "
        f"cabin {report.award.cabin}"
    )
    if report.cpp_cents is not None and report.currency:
        print(
            f"cpp {report.cpp_cents:.2f} cents  "
            f"cash {format_money(report.cash_price or 0, report.currency)}"
        )
    _print_transfers(report.transfer_paths, indent="  ")
    for step in report.playbook:
        print(f"{step.kind}: {step.title}")
        print(f"  {step.body}")
    save_report(args, report)
    return 0


def _print_transfers(paths: Sequence[TransferPath], *, indent: str = "") -> None:
    for path in paths:
        cover = "covers" if path.covers else "short"
        print(
            f"{indent}{path.currency} -> {path.program}  {path.effective_points} "
            f"({cover}, table {path.last_verified.isoformat()})"
        )


def _run_airports(args: argparse.Namespace) -> int:
    from viajante.airports import lookup_airports

    try:
        rows = lookup_airports(
            args.query,
            limit=args.limit,
            radius_km=args.radius_km,
            scheduled_only=args.scheduled_only,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not rows:
        print("  (no airports)")
        return 0
    if rows[0].service_as_of:
        source = rows[0].to_dict()["service_source"]
        print(f"  Scheduled service  {source}  {rows[0].service_as_of}")
    for row in rows:
        city = row.city or "?"
        country = row.country or "?"
        metro = row.to_dict().get("metro")
        fields = [row.iata]
        if row.distance_km is not None:
            fields.append(f"{row.distance_km:.1f} km")
        fields.extend((row.name, city, country))
        if metro:
            fields.append(f"metro {metro}")
        if row.service_as_of:
            service = {True: "yes", False: "no", None: "unknown"}[row.scheduled_service]
            fields.extend((row.timezone or "?", f"scheduled {service}"))
        print("  " + "  ".join(fields))
    return 0


_PARSER: Optional[argparse.ArgumentParser] = None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Local Google Flights and hotel search. Any IATA pair. Currency is "
            "--currency or inferred from a named origin's country; if unknown, ask. "
            "Viajante does not convert. A city with several airports, Europe, unnamed "
            "origin, or two possible currencies does not pick: ask or error. "
            "One-way, packaged round-trip, or multi-city; Booking or Google Hotels."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=FLIGHTS_EXAMPLES,
    )
    parser.add_argument("--version", action="version", version=f"viajante {package_version()}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    flights = sub.add_parser(
        "flights",
        help="Google Flights search (one-way, packaged RT, or multi-city)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=FLIGHTS_EXAMPLES,
    )
    flights.add_argument(
        "routes",
        nargs="+",
        help="ORIGIN-DESTINATION:DATE[,DATE...] or ORIGIN-DESTINATION:OUT:BACK (IATA codes)",
    )
    _add_max_stops_flag(flights)
    _add_trip_flag(
        flights,
        metavar="{one-way,rt,multi}",
        help_text=(
            "Trip kind (default one-way). rt/round-trip and multi POST one package. "
            "Sugar without --trip stays two one-ways. "
            "Open-jaw --trip rt is two ORIGIN-DEST:DATE routes (one package). "
            "Aliases: oneway, one_way, round-trip, round_trip."
        ),
    )
    _add_flight_query_flags(flights)
    _add_nearby_flag(flights)
    flights.add_argument(
        "--nearby-days",
        type=int,
        default=0,
        metavar="N",
        help=(
            "Cheapest fare ±N days around each requested date (default 0, off). "
            "Round trips shift outbound and return together and keep the trip length. "
            "Multi-city is omitted. Same public date calendar as dates and flex."
        ),
    )
    flights.add_argument(
        "--top",
        type=int,
        default=DEFAULT_TOP,
        help=f"Offers per query (default {DEFAULT_TOP})",
    )
    _add_baggage_buffer_flag(flights)
    flights.add_argument(
        "--outbound-after",
        metavar="HH:MM",
        help="Earliest local departure on the outbound journey only (--trip rt)",
    )
    flights.add_argument(
        "--return-by",
        metavar="ISO_DATETIME",
        help="Latest arrival home, e.g. 2027-04-18T23:00, local or with UTC offset (--trip rt)",
    )
    flights.add_argument(
        "--min-stay-hours",
        type=float,
        metavar="HOURS",
        help="Minimum elapsed hours from arrival to return departure (--trip rt)",
    )
    flights.add_argument(
        "--pareto",
        action="store_true",
        help="Compare fares and stops with shorter travel or longer stays (--sort stay)",
    )
    flights.add_argument(
        "--sort",
        default="ranked",
        choices=FLIGHT_SEARCH_SORTS,
        help=(
            "Order and select --top by ranked total (default), fare/price, duration, "
            "departure, arrival, or longest stay (--trip rt)"
        ),
    )
    flights.add_argument(
        "--fetch",
        default="auto",
        choices=["auto", "sweep", "detail"],
        help=(
            "sweep reads the public results page over a Chrome-TLS HTTP/2 session; "
            "detail is the Playwright scrape (required for --trip multi; "
            "refuses bag and carrier filters). "
            "auto uses public-page sweep; detail is an explicit browser mode (default auto)"
        ),
    )
    _add_owned_shop_filters(flights)
    _add_flight_only_filters(flights)
    flights.add_argument(
        "--price-history",
        action="store_true",
        help=(
            "Include the price history already on Google's results page. "
            "No extra request. Off by default"
        ),
    )
    _add_split_flags(flights)
    _add_save_flag(flights)

    hotels = sub.add_parser(
        "hotels",
        help=(
            "Hotel search (total-stay). Currency required (no origin airport). "
            "Google Hotels by default."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=HOTELS_EXAMPLES,
    )
    hotels.add_argument("location", help="City or area name")
    hotels.add_argument("check_in", help="Check-in date (YYYY-MM-DD)")
    hotels.add_argument("check_out", help="Check-out date (YYYY-MM-DD)")
    hotels.add_argument(
        "--currency",
        metavar="CODE",
        help=(
            "ISO 4217 for hotel quotes. Required (hotels have no origin airport). "
            "Do not invent ISO 4217 from vibe. Viajante does not convert; the caller "
            "may convert for the user."
        ),
    )
    hotels.add_argument(
        "--adults",
        type=int,
        default=2,
        help="Number of adults (default 2)",
    )
    hotels.add_argument(
        "--top",
        type=int,
        default=DEFAULT_TOP,
        help=f"Stays to show (default {DEFAULT_TOP})",
    )
    _add_hotel_filter_flags(hotels, standalone=True)
    hotels.add_argument("--sort", choices=("price", "distance"), default="price")
    hotels.add_argument(
        "--near",
        metavar="LAT,LNG",
        help="A point you name; each stay with coordinates shows its straight-line distance to it",
    )
    hotels.add_argument(
        "--max-distance-km",
        type=float,
        help="Maximum straight-line distance; requires --near and excludes unknown coordinates",
    )
    hotels.add_argument(
        "--compare-cancellation",
        action="store_true",
        help=(
            "Run two sequential searches (free cancellation, then rates without that chip) "
            "and print a joined price table"
        ),
    )
    _add_save_flag(hotels)

    rooms = sub.add_parser(
        "hotel-rooms",
        help=(
            "Room rates for one Skiplagged hotel (USD): occupancy and refund flags. "
            "Name it with --hotel-id (provider_id from `hotels --source skiplagged`) "
            "or --name plus --city."
        ),
    )
    rooms.add_argument("check_in", help="Check-in date (YYYY-MM-DD)")
    rooms.add_argument("check_out", help="Check-out date (YYYY-MM-DD)")
    rooms.add_argument("--hotel-id", type=int, help="Skiplagged hotel id")
    rooms.add_argument("--name", help="Exact hotel name (normalized match); needs --city")
    rooms.add_argument(
        "--city",
        help=(
            "City, or City, qualifier: an ISO country (UK is GB) or an English "
            "country or region (Paris, FR; Paris, France; Paris, Texas)"
        ),
    )
    rooms.add_argument("--adults", type=int, default=2, help="Number of adults (default 2)")
    rooms.add_argument("--rooms", type=int, default=1, help="Rooms, 1 to 5 (default 1)")
    _add_save_flag(rooms)

    trip = sub.add_parser(
        "trip",
        help=(
            "Flights plus hotel: print owned fare + hotel total stay + sum "
            "when dates overlap and both searches succeed"
        ),
        description=(
            "Search flights then a hotel. Print owned fare + hotel total stay + sum "
            "when dates overlap and both searches succeed. Omit the sum if either side missed."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=TRIP_EXAMPLES,
    )
    trip.add_argument(
        "routes",
        nargs="+",
        help="ORIGIN-DESTINATION:DATE[,DATE...] or ORIGIN-DESTINATION:OUT:BACK (IATA codes)",
    )
    trip.add_argument(
        "--hotel",
        required=True,
        help="Hotel city or area (same occupancy adults as the flights)",
    )
    trip.add_argument(
        "--check-in",
        help="Hotel check-in (YYYY-MM-DD). Default: earliest flight date when a return exists",
    )
    trip.add_argument(
        "--check-out",
        help="Hotel check-out (YYYY-MM-DD). Default: latest flight date when a return exists",
    )
    _add_trip_flag(
        trip,
        metavar="{one-way,rt,multi}",
        help_text=(
            "Trip kind (default one-way). rt/round-trip POSTs one package. "
            "Sugar without --trip stays two one-ways."
        ),
    )
    _add_max_stops_flag(trip)
    trip.add_argument(
        "--adults",
        type=int,
        default=1,
        help="Adults for both flights and the hotel (default 1)",
    )
    _add_cabin_flag(trip)
    _add_currency_country_flags(trip)
    trip.add_argument(
        "--top",
        type=int,
        default=DEFAULT_TOP,
        help=f"Offers per query (default {DEFAULT_TOP})",
    )
    _add_baggage_buffer_flag(trip, extra="Trip total uses the owned cabin fare, not this buffer.")
    trip.add_argument(
        "--sort",
        default="ranked",
        choices=FLIGHT_SORTS,
        help="Flight offer order (default ranked). Trip total still uses owned fare.",
    )
    trip.add_argument(
        "--fetch",
        default="auto",
        choices=["auto", "sweep", "detail"],
        help=(
            "sweep is a fast HTTP shortlist; detail is the Playwright scrape. "
            "auto uses public-page sweep; detail is an explicit browser mode (default auto)"
        ),
    )
    _add_hotel_filter_flags(trip)
    _add_owned_shop_filters(trip)
    _add_nearby_flag(trip)
    _add_save_flag(trip, "Write JSON (flights, hotels, optional trip_total) atomically to FILE")

    dates = sub.add_parser(
        "dates",
        help="Cheapest fare per day for one route (public results page per day)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=DATES_EXAMPLES,
    )
    dates.add_argument("route", help="ORIGIN-DESTINATION (IATA codes)")
    dates.add_argument(
        "--from",
        dest="start",
        required=True,
        help="First departure date (YYYY-MM-DD)",
    )
    dates.add_argument(
        "--to",
        dest="end",
        required=True,
        help=f"Last departure date (YYYY-MM-DD); window cap is {MAX_DATE_WINDOW_DAYS} days",
    )
    _add_trip_flag(
        dates,
        metavar="{one-way,rt}",
        help_text=(
            "Trip kind (default one-way). rt/round-trip is one packaged stay per "
            "departure day and needs --nights. --nights without --trip is rt. "
            "multi is not supported."
        ),
    )
    _add_nights_flag(
        dates,
        help_text="Stay length in nights for a round-trip calendar. Implies --trip rt.",
    )
    _add_max_stops_flag(dates)
    _add_flight_query_flags(dates)
    _add_owned_shop_filters(dates)
    _add_nearby_flag(dates)
    _add_baggage_buffer_flag(dates)
    dates.add_argument(
        "--sort",
        choices=FLIGHT_SORTS,
        help=(
            "Order day rows. Unnamed stays date order. Named duration/departure/arrival "
            "re-order shopped sweep-fallback rows that already own that key. "
            "fare/price/ranked may re-order priced rows by owned fare (ranked is fare+buffer). "
            "A compact cell missing the key is not given a made-up duration or clock. "
            "Sort is order, not a cut"
        ),
    )
    dates.add_argument(
        "--fetch",
        default="sweep",
        choices=["auto", "sweep", "detail"],
        help="Days are shopped on the public results page (sweep). detail is accepted and ignored.",
    )
    _add_save_flag(dates)

    matrix = sub.add_parser(
        "matrix",
        help="Plan or price a page of airport, date and stay combinations",
        description="Preview locally by default. A positive query budget shops one page.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  viajante matrix --origins MAD,BCN --destinations CDG,LHR "
            "--start 2027-04-01 --end 2027-04-14 --nights 2-4\n"
            "  viajante matrix --origins MAD,BCN --destinations CDG,LHR "
            "--start 2027-04-01 --end 2027-04-14 --depart-weekdays 5,6 --query-budget 4"
        ),
    )
    add_matrix_flags(matrix)
    _add_max_stops_flag(matrix)
    _add_cabin_flag(matrix)
    _add_currency_country_flags(matrix)
    _add_proxy_flag(matrix)
    _add_save_flag(matrix)

    flex = sub.add_parser(
        "flex",
        help="Cheapest day in a ±N window, then one shopping search",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=FLEX_EXAMPLES,
    )
    flex.add_argument("route", help="ORIGIN-DESTINATION (IATA codes)")
    flex.add_argument(
        "--around",
        required=True,
        help="Anchor departure date (YYYY-MM-DD)",
    )
    flex.add_argument(
        "--flex",
        dest="flex_days",
        type=int,
        required=True,
        metavar="N",
        help=f"Days either side of --around (1–{MAX_FLEX_DAYS}; window cap {MAX_DATE_WINDOW_DAYS})",
    )
    _add_trip_flag(
        flex,
        metavar="{one-way,rt}",
        help_text=(
            "Trip kind (default one-way). rt/round-trip needs --nights. "
            "--nights without --trip is rt. multi is not supported."
        ),
    )
    _add_nights_flag(
        flex,
        help_text="Stay length in nights for a packaged round-trip. Implies --trip rt.",
    )
    _add_max_stops_flag(flex)
    _add_flight_query_flags(flex)
    flex.add_argument(
        "--top",
        type=int,
        default=DEFAULT_TOP,
        help=f"Offers to show from the chosen day (default {DEFAULT_TOP})",
    )
    _add_baggage_buffer_flag(flex)
    flex.add_argument(
        "--sort",
        default="ranked",
        choices=FLIGHT_SORTS,
        help="Offer order for the chosen day (default ranked)",
    )
    _add_owned_shop_filters(flex)
    _add_nearby_flag(flex)
    flex.add_argument(
        "--fetch",
        default="sweep",
        choices=["auto", "sweep", "detail"],
        help=(
            "Shops each day on the public results page and ranks the chosen day from "
            "those cards (calendar_then_sweep). detail is accepted and ignored."
        ),
    )
    _add_save_flag(flex)

    explore = sub.add_parser(
        "explore",
        help="Cheap destinations from one origin",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=EXPLORE_EXAMPLES,
    )
    explore.add_argument("origin", help="Origin IATA code, or a metro code such as NYC or MIL")
    explore.add_argument(
        "--from",
        dest="start",
        help="Outbound date (YYYY-MM-DD)",
    )
    explore.add_argument(
        "--days",
        type=int,
        default=7,
        help=(
            "Stay length in days (default 7). Stored on the report; "
            "catalog and dest shops use --from only"
        ),
    )
    explore.add_argument(
        "--month",
        help="Use the first day of YYYY-MM and that month's length as --days",
    )
    explore.add_argument(
        "--top",
        type=int,
        default=DEFAULT_EXPLORE_TOP,
        help=(
            f"Destinations to price (default {DEFAULT_EXPLORE_TOP}, "
            f"at most {MAX_EXPLORE_TOP}; a larger value is clamped and named in warnings)"
        ),
    )
    explore.add_argument(
        "--max-stops",
        type=int,
        default=1,
        choices=[0, 1],
        help="Maximum stops when pricing a destination (default 1)",
    )
    _add_flight_query_flags(explore)
    _add_owned_shop_filters(explore)
    explore.add_argument(
        "--exclude-regions",
        metavar="REGIONS",
        help=(
            "Drop catalog dests whose owned IANA timezone sits in these regions "
            "(comma-separated, e.g. asia,europe). Unknown tz cannot prove keep. "
            "Unnamed stays unset (full catalog)"
        ),
    )
    _add_nearby_flag(explore)
    explore.add_argument(
        "--sort",
        default="price",
        choices=FLIGHT_SORTS,
        help=(
            "Order priced dests by cheapest fare (default), ranked total (fare+buffer), "
            "duration of that cheapest offer, or its owned departure/arrival clock. "
            "Unnamed stays price. Buffer ranking only applies when sort is ranked. "
            "A dest missing the sort key is not given a made-up duration, clock, or buffer"
        ),
    )
    _add_baggage_buffer_flag(explore)
    _add_save_flag(explore)

    hidden = sub.add_parser(
        "hidden-city",
        help="Skiplagged search (opt-in; not Google Flights)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=HIDDEN_CITY_EXAMPLES,
    )
    hidden.add_argument(
        "route",
        help="ORIGIN-DESTINATION:DATE or ORIGIN-DESTINATION:OUT:BACK (IATA codes)",
    )
    hidden.add_argument(
        "--return",
        dest="return_date",
        metavar="DATE",
        help="Return date YYYY-MM-DD",
    )
    hidden.add_argument(
        "--adults",
        type=int,
        default=1,
        help="Number of adults (default 1)",
    )
    hidden.add_argument(
        "--top",
        type=int,
        default=DEFAULT_TOP,
        help=f"Cheapest priced offers to keep (fare order, default {DEFAULT_TOP})",
    )
    hidden.add_argument(
        "--currency",
        help=(
            "ISO 4217 keep of owned card currency. Skiplagged cards are USD; "
            "omit or pass USD. Other codes are currency_mismatch (no FX)"
        ),
    )
    _add_save_flag(hidden)

    awards = sub.add_parser(
        "awards",
        help="Compare a named award offer to cash (local; no live seats)",
        description="Compare a named award offer to cash. Local math; no live seats.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=AWARDS_EXAMPLES,
    )
    awards.add_argument(
        "--offer",
        required=True,
        metavar="FILE",
        help="JSON award offer (origin, destination, departure_date, program, points, evidence)",
    )
    awards.add_argument(
        "--cash",
        type=float,
        help="Owned cash fare in the quote currency (omits CPP when unnamed)",
    )
    awards.add_argument(
        "--currency",
        help="ISO 4217 code for cash (or inferred from the offer origin)",
    )
    awards.add_argument(
        "--balances",
        metavar="FILE",
        help="JSON {balances:[{program,balance},...]} of named card currencies",
    )
    _add_save_flag(awards)

    points = sub.add_parser(
        "points",
        help="Local card-to-program transfer table (not live award seats)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=POINTS_EXAMPLES,
    )
    points.add_argument(
        "--program",
        required=True,
        help="Loyalty program code for the local transfer table (e.g. aeroplan)",
    )
    points.add_argument("--points", type=int, required=True, help="Award points needed")
    points.add_argument(
        "--balances",
        metavar="FILE",
        help="JSON {balances:[{program,balance},...]} of named card currencies",
    )

    recheck = sub.add_parser(
        "recheck-offer",
        help="Re-check an earlier flight offer with one fresh Google Flights search",
        description=(
            "Re-check an earlier offer. Runs one fresh search (no cache) and matches by "
            "flight numbers plus departure times. Outcome: same_price, price_changed, "
            "not_found, multiple_matches, incomplete_identity, check_failed, or substituted "
            "(only with --allow-substitute). Not a booking guarantee: confirm the price on "
            "the provider's own page. Exit 0 check ran to an answer, 1 bad input, 2 check "
            "not completed (check_failed, or incomplete_identity: no search was sent)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=RECHECK_EXAMPLES,
    )
    recheck.add_argument(
        "--offer",
        required=True,
        metavar="FILE",
        help="JSON offer (or {query, offer} row) from an earlier result; - reads stdin",
    )
    recheck.add_argument(
        "--query",
        metavar="FILE",
        help="JSON query when the offer carries no evidence query",
    )
    recheck.add_argument(
        "--currency",
        metavar="CODE",
        help="The offer's own ISO 4217 currency; required if it has none, refused if it differs",
    )
    recheck.add_argument(
        "--country", metavar="CC", help="ISO country for Google gl (omit when unset)"
    )
    recheck.add_argument(
        "--fetch",
        choices=["auto", "sweep", "detail"],
        help="Fetch mode; defaults to the offer's own backend",
    )
    recheck.add_argument(
        "--allow-loose-match",
        action="store_true",
        help="When flight numbers are absent, match by carrier and departure times (weaker)",
    )
    recheck.add_argument(
        "--allow-substitute",
        action="store_true",
        help="Report a close same-carrier alternative as substituted",
    )
    _add_proxy_flag(recheck)
    _add_save_flag(recheck)

    airports = sub.add_parser(
        "airports",
        help="Offline IATA airport lookup",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=AIRPORTS_EXAMPLES,
    )
    airports.add_argument("query", help="IATA code, city/name fragment or LAT,LON with --radius-km")
    airports.add_argument("--limit", type=int, default=20, help="Maximum airports (default 20)")
    airports.add_argument(
        "--radius-km", type=float, help="Great-circle radius around one IATA airport or LAT,LON"
    )
    airports.add_argument(
        "--scheduled-only", action="store_true", help="Require scheduled service in OurAirports"
    )

    sub.add_parser(
        "bench",
        help="Offline keep-or-revert bench (unittest + owned parse corpus)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=BENCH_EXAMPLES,
    )
    feedback = sub.add_parser(
        "feedback",
        help="Open a prefilled GitHub issue (viajante sends nothing itself)",
        description=(
            "Opens a new GitHub issue with this viajante version, Python, and platform "
            "filled in. The issue exists only once you submit it on GitHub."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=FEEDBACK_EXAMPLES,
    )
    feedback.add_argument(
        "message",
        nargs="?",
        default="",
        help="Optional text for the issue body (max 1000 characters)",
    )
    feedback.add_argument(
        "--no-browser", action="store_true", help="Print the link without opening a browser"
    )
    add_history_parsers(sub)
    add_deals_parsers(sub)
    return parser


def _cli_parser() -> argparse.ArgumentParser:
    global _PARSER
    if _PARSER is None:
        _PARSER = _build_parser()
    return _PARSER


def _debug_requested(argv: Sequence[str]) -> bool:
    flag = os.environ.get("VIAJANTE_DEBUG", "").strip().lower()
    return flag in {"1", "true", "yes"} or "--debug" in argv


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    debug = _debug_requested(raw)
    raw = [item for item in raw if item != "--debug"]
    parser = _cli_parser()
    # argparse reads a southern latitude such as -33.87,151.21 as an option.
    for index in range(len(raw) - 1, 0, -1):
        if raw[index - 1] == "--near" and raw[index][:1] == "-" and "," in raw[index]:
            raw[index - 1 : index + 1] = [f"--near={raw[index]}"]
    try:
        args = parser.parse_args(raw)
    except SystemExit as exc:
        code = exc.code
        return 0 if code == 0 else 1

    try:
        if args.cmd == "bench":
            from viajante.bench import run_bench

            return run_bench()
        if args.cmd == "feedback":
            from viajante.feedback import run_feedback

            return run_feedback(args.message, open_browser=not args.no_browser)
        local = {
            "airports": _run_airports,
            "awards": _run_points,
            "points": _run_points,
            "matrix": run_matrix,
            "history": run_history,
            "watch": run_watch,
            "deals": run_deals,
            "profile": run_profile,
        }.get(args.cmd)
        if local:
            return local(args)

        if args.cmd in {"flights", "hotels", "trip", "hidden-city"} and args.top <= 0:
            print("error: --top must be a positive integer", file=sys.stderr)
            return 1

        from viajante.cli import run_search

        return run_search(args)
    except Exception as exc:
        if not debug and type(exc) is ValueError:
            # A check only the library makes. Subclasses are decode and parse failures.
            print(f"error: {exc}", file=sys.stderr)
        elif debug:
            traceback.print_exc(file=sys.stderr)
        else:
            print(
                "viajante hit an unexpected error. Retry this one command. "
                "Run it again with --debug to see details.",
                file=sys.stderr,
            )
        return 1
