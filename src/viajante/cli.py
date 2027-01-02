"""Validation, search execution and JSON saves for the CLI."""

from __future__ import annotations

import argparse
import sys
from datetime import date
from typing import Any, Optional, Sequence, Tuple

from viajante.airports import is_known_iata, metro_members, parse_exclude_regions
from viajante.carriers import parse_airline_codes, parse_alliances
from viajante.cli_main import main as main
from viajante.cli_main import save_report
from viajante.cli_report import (
    _as_report_tuple,
    _combine_exit_codes,
    _dates_exit_code,
    _exit_code,
    _flex_exit_code,
    _print_dates_report,
    _print_explore_report,
    _print_flex_report,
    _print_hidden_city_report,
    _print_hotel_report,
    _print_hotel_rooms_report,
    _print_report,
    _print_split_report,
    _print_trip_total,
)
from viajante.dates import (
    calendar_trip,
    flex_window,
    parse_route_pair,
    resolve_date_trip,
    search_dates,
    search_flex,
    validate_date_window,
)
from viajante.explore import (
    month_window,
    search_explore,
    validate_explore_window,
)
from viajante.flight_filters import (
    OfferFilters,
    parse_depart_window,
    parse_named_clock,
    parse_overnight_airports,
    parse_via_airports,
    validate_layover_hours,
    validate_via_pair,
)
from viajante.flight_routes import (
    _overlay_carrier_filters,
    as_trips,
    expand_nearby_trips,
    nearby_notes,
    nearby_origin_notes,
    parse_flight_plan,
)
from viajante.flights import search_flights
from viajante.hotels import (
    resolve_hotel_currency,
    search_hotels,
    validate_hotel_search_args,
    validate_hotel_sort,
    validate_max_distance,
    validate_near,
)
from viajante.models import (
    FlightQuery,
    HotelQuery,
    RoundTrip,
    Trip,
    normalize_country,
    normalize_currency,
)
from viajante.quote import (
    resolve_baggage_buffer,
    resolve_quote_currency,
    resolve_trips_currency,
)
from viajante.recheck import run_recheck_cli
from viajante.skiplagged import search_hidden_city
from viajante.skiplagged_hotels import search_hotel_rooms
from viajante.split import (
    DEFAULT_MIN_CONNECTION_HOURS,
    search_split_tickets,
    validate_split_request,
)
from viajante.split_filters import SplitFilters
from viajante.trip import (
    search_trip,
    stay_window_from_trips,
    trip_date_span,
)


def _parse_and_validate(args: argparse.Namespace) -> tuple[Tuple[Trip, ...], dict[str, Any]]:
    occupancy = _occupancy_from_args(args)
    shop = _owned_shop_filters_from_args(args)
    plan = parse_flight_plan(
        args.routes,
        trip=args.trip,
        max_stops=args.max_stops,
        cabin=args.cabin,
        bags=args.bags,
        carry_on=shop["carry_on"],
        price_cap=args.price_cap,
        **occupancy,
    )
    today = date.today()
    trips = as_trips(plan)
    for trip in trips:
        departure, _ = trip_date_span(trip)
        if departure < today:
            raise ValueError(f"departure date is in the past: {departure.isoformat()}")
    trips = expand_nearby_trips(trips, nearby=args.nearby)
    _resolve_quote_from_args(args, trips=trips)
    return trips, shop


def _parse_iso_date(value: str, label: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{label} must be an ISO date (YYYY-MM-DD)") from exc


def _build_hotel_queries(args: argparse.Namespace) -> Tuple[HotelQuery, ...]:
    check_in = _parse_iso_date(args.check_in, "check-in")
    check_out = _parse_iso_date(args.check_out, "check-out")
    if check_in < date.today():
        raise ValueError(f"check-in date is in the past: {check_in.isoformat()}")
    if args.compare_cancellation and args.allow_non_refundable:
        raise ValueError("--compare-cancellation cannot be combined with --allow-non-refundable")
    if args.source != "booking" and args.compare_cancellation:
        raise ValueError(f"--compare-cancellation cannot be combined with --source {args.source}")
    if args.source == "google" and args.min_rating is not None and args.min_rating > 5:
        raise ValueError("--min-rating must be at most 5 with --source google")
    shared = {
        "location": args.location,
        "check_in": check_in,
        "check_out": check_out,
        "adults": args.adults,
        "rooms": args.rooms,
        "min_rating": args.min_rating,
        "entire_home": args.entire_home,
    }
    if args.compare_cancellation:
        return (
            HotelQuery(**shared, free_cancellation=True),
            HotelQuery(**shared, free_cancellation=False),
        )
    return (HotelQuery(**shared, free_cancellation=not args.allow_non_refundable),)


def _parse_near(raw: Optional[str]) -> Optional[Tuple[float, float]]:
    if raw is None:
        return None
    try:
        lat, lng = raw.split(",")
        return float(lat), float(lng)
    except ValueError:
        raise ValueError(f"--near {raw!r} must be LAT,LNG, e.g. 50.0875,14.4213") from None


def _validate_hotel_args(args: argparse.Namespace) -> Tuple[HotelQuery, ...]:
    if args.source is None:
        # Keep Booking-specific comparisons and its 10-point rating scale usable.
        booking_only = args.compare_cancellation or (args.min_rating or 0) > 5
        args.source = "booking" if booking_only else "google"
    queries = _build_hotel_queries(args)
    validate_hotel_search_args(queries, top=args.top, source=args.source)
    args.near = validate_near(_parse_near(args.near))
    validate_hotel_sort(args.sort, args.near)
    args.max_distance_km = validate_max_distance(args.max_distance_km, args.near)
    args.currency = resolve_hotel_currency(args.source, args.currency)
    return queries


def _split_via(args: argparse.Namespace) -> Optional[list[str]]:
    return args.split_via.split(",") if args.split_via else None


def _split_min_connection(args: argparse.Namespace) -> float:
    named = args.split_min_connection
    return DEFAULT_MIN_CONNECTION_HOURS if named is None else named


def _split_query_from_args(
    args: argparse.Namespace, queries: Tuple[Trip, ...], shop: dict[str, Any]
) -> Optional[FlightQuery | RoundTrip]:
    """The one query a split search applies to, validated before any search runs."""
    named = (
        args.split_via,
        args.split_max_hubs,
        args.split_min_connection,
        args.split_overnight,
        args.split_leg_stops,
    )
    if not args.split_tickets:
        if any(value not in (None, False) for value in named):
            raise ValueError("--split-via and the other --split-* options need --split-tickets")
        return None
    if len(queries) != 1 or not isinstance(queries[0], (FlightQuery, RoundTrip)):
        raise ValueError(
            "--split-tickets takes exactly one one-way route or one --trip rt route "
            "(not --nearby, multi-city, or several routes)"
        )
    (query,) = _overlay_carrier_filters(
        (queries[0],),
        airlines=shop["airlines"],
        exclude_airlines=shop["exclude_airlines"],
        alliances=shop["alliances"],
        exclude_alliances=shop["exclude_alliances"],
    )
    validate_split_request(
        query,
        via=_split_via(args),
        max_hubs=args.split_max_hubs,
        min_connection_hours=_split_min_connection(args),
        leg_max_stops=args.split_leg_stops or 0,
        top=args.top,
    )
    return query


def _split_filters_from_shop(shop: dict[str, Any]) -> SplitFilters:
    """The same named filters the one-way search applies, carried into split itineraries."""
    offer = OfferFilters(
        max_layover_hours=shop["max_layover_hours"],
        min_layover_hours=shop["min_layover_hours"],
        max_duration_hours=shop["max_duration_hours"],
        depart_window=shop["depart_window"],
        arrive_before=shop["arrive_before"],
        depart_after=shop["depart_after"],
        depart_before=shop["depart_before"],
        arrive_after=shop["arrive_after"],
        via=shop["via"],
        exclude_via=shop["exclude_via"],
        no_overnight=shop["no_overnight"],
        require_overnight=shop["require_overnight"],
    )
    return SplitFilters(
        offer=offer,
        exclude_airports=shop["exclude_airports"] or (),
        include_airports=shop["include_airports"] or (),
    )


def _run_flights(args: argparse.Namespace) -> int:
    try:
        queries, shop = _parse_and_validate(args)
        split_query = _split_query_from_args(args, queries, shop)
        if split_query is not None and (
            args.sort == "stay"
            or any(
                v is not None for v in (args.outbound_after, args.return_by, args.min_stay_hours)
            )
        ):
            raise ValueError("round-trip time filters cannot be combined with --split-tickets")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for note in nearby_notes(queries, exclude_airports=shop["exclude_airports"]):
        print(note, file=sys.stderr)

    try:
        report = search_flights(
            queries,
            top=args.top,
            baggage_buffer=args.baggage_buffer,
            progress=lambda line: print(line, file=sys.stderr),
            sort=args.sort,
            fetch=args.fetch,
            currency=args.currency,
            country=args.country,
            proxy=args.proxy or None,
            nearby_days=args.nearby_days,
            include_price_history=args.price_history,
            pareto=args.pareto,
            outbound_after=parse_named_clock(args.outbound_after, role="outbound-after"),
            return_by=args.return_by,
            min_stay_hours=args.min_stay_hours,
            **{key: value for key, value in shop.items() if key not in _TRIP_SHOP_FIELDS},
            **_flight_only_filters_from_args(args),
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _print_report(report, sort=args.sort)

    split = None
    if split_query is not None:
        try:
            split = search_split_tickets(
                split_query,
                packaged=report,
                top=args.top,
                filters=_split_filters_from_shop({**shop, **_flight_only_filters_from_args(args)}),
                baggage_buffer=args.baggage_buffer or 0,
                via=_split_via(args),
                max_hubs=args.split_max_hubs,
                min_connection_hours=_split_min_connection(args),
                allow_overnight=args.split_overnight,
                leg_max_stops=args.split_leg_stops or 0,
                fetch="sweep" if args.fetch == "auto" else args.fetch,
                currency=args.currency,
                country=args.country,
                proxy=args.proxy or None,
                progress=lambda line: print(line, file=sys.stderr),
                less_emissions=args.less_emissions,
                hide_separate_tickets=args.hide_separate_tickets,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        _print_split_report(split)

    save_report(args, report, extra={"split_tickets": split.to_dict()} if split else None)

    code = _exit_code(report)
    if split is not None and split.error is not None and split.error.rate_limited:
        return code or 3
    return code


def _run_hotels(args: argparse.Namespace) -> int:
    try:
        queries = _validate_hotel_args(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    report = search_hotels(
        queries,
        top=args.top,
        progress=lambda line: print(line, file=sys.stderr),
        source=args.source,
        currency=args.currency,
        near=args.near,
        sort=args.sort,
        max_distance_km=args.max_distance_km,
    )
    _print_hotel_report(report)

    save_report(args, report)

    return _exit_code(report)


def _trip_hotel_query(args: argparse.Namespace, trips: Tuple[Trip, ...]) -> HotelQuery:
    if args.check_in and args.check_out:
        check_in = _parse_iso_date(args.check_in, "check-in")
        check_out = _parse_iso_date(args.check_out, "check-out")
    else:
        window = stay_window_from_trips(trips)
        if window is None:
            raise ValueError(
                "hotel stay needs --check-in and --check-out (or a two-date flight route)"
            )
        check_in, check_out = window
        if args.check_in:
            check_in = _parse_iso_date(args.check_in, "check-in")
        if args.check_out:
            check_out = _parse_iso_date(args.check_out, "check-out")
    today = date.today()
    if check_in < today:
        raise ValueError(f"check-in date is in the past: {check_in.isoformat()}")
    if args.source == "google" and args.min_rating is not None and args.min_rating > 5:
        raise ValueError("--min-rating must be at most 5 with --source google")
    return HotelQuery(
        args.hotel,
        check_in,
        check_out,
        adults=args.adults,
        rooms=args.rooms,
        min_rating=args.min_rating,
        entire_home=args.entire_home,
        free_cancellation=not args.allow_non_refundable,
    )


def _run_trip(args: argparse.Namespace) -> int:
    try:
        trips, shop = _parse_and_validate(args)
        hotel_query = _trip_hotel_query(args, trips)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for note in nearby_notes(
        trips,
        exclude_airports=shop.get("exclude_airports"),
    ):
        print(note, file=sys.stderr)

    try:
        report = search_trip(
            trips,
            hotel_query,
            top=args.top,
            baggage_buffer=args.baggage_buffer,
            progress=lambda line: print(line, file=sys.stderr),
            sort=args.sort,
            fetch=args.fetch,
            currency=args.currency,
            country=args.country,
            hotel_source=args.source,
            **shop,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _print_report(report.flights, sort=args.sort)
    _print_hotel_report(report.hotels)
    _print_trip_total(report)

    save_report(args, report)

    return _combine_exit_codes((_exit_code(report.flights), _exit_code(report.hotels)))


def _occupancy_from_args(args: argparse.Namespace) -> dict[str, int]:
    children = int(getattr(args, "children", 0) or 0)
    infants_in_seat = int(getattr(args, "infants_in_seat", 0) or 0)
    infants_on_lap = int(getattr(args, "infants_on_lap", 0) or 0)
    if args.adults < 1:
        raise ValueError("--adults must be at least 1")
    if children < 0:
        raise ValueError("--children must not be negative")
    if infants_in_seat < 0:
        raise ValueError("--infants-in-seat must not be negative")
    if infants_on_lap < 0:
        raise ValueError("--infants-on-lap must not be negative")
    if infants_on_lap > args.adults:
        raise ValueError("--infants-on-lap cannot exceed --adults")
    return {
        "adults": args.adults,
        "children": children,
        "infants_in_seat": infants_in_seat,
        "infants_on_lap": infants_on_lap,
    }


def _resolve_quote_from_args(
    args: argparse.Namespace,
    origin: Optional[str] = None,
    trips: Optional[Sequence[object]] = None,
) -> None:
    if args.baggage_buffer is not None and args.baggage_buffer < 0:
        raise ValueError("--baggage-buffer must not be negative")
    args.country = normalize_country(args.country)
    explicit = args.currency
    if trips is not None:
        args.currency = resolve_trips_currency(explicit, trips)
    else:
        args.currency = resolve_quote_currency(explicit, origin)
    args.baggage_buffer = resolve_baggage_buffer(args.baggage_buffer, args.currency)


def _market_from_args(args: argparse.Namespace, origin: Optional[str] = None) -> dict[str, Any]:
    _resolve_quote_from_args(args, origin)
    return {
        "currency": args.currency,
        "country": args.country,
        "proxy": args.proxy or None,
    }


def _flight_only_filters_from_args(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "depart_before": parse_named_clock(args.depart_before, role="depart-before"),
        "arrive_after": parse_named_clock(args.arrive_after, role="arrive-after"),
        "less_emissions": args.less_emissions,
        "hide_separate_tickets": args.hide_separate_tickets,
        "exclude_basic_economy": args.exclude_basic_economy,
    }


_TRIP_SHOP_FIELDS = frozenset({"bags", "carry_on", "price_cap"})


def _owned_shop_filters_from_args(args: argparse.Namespace) -> dict[str, Any]:
    carry_on = args.carry_on
    if args.bags is not None and args.bags < 0:
        raise ValueError("--bags must not be negative")
    if carry_on is not None and carry_on < 0:
        raise ValueError("--carry-on must not be negative")
    if args.price_cap is not None and args.price_cap <= 0:
        raise ValueError("--price-cap must be a positive amount in the quote currency")
    via = parse_via_airports(args.via)
    exclude_via = parse_via_airports(args.exclude_via, role="exclude-via")
    validate_via_pair(via, exclude_via, cli=True)
    no_overnight = parse_overnight_airports(args.no_overnight, role="no-overnight")
    require_overnight = parse_overnight_airports(args.require_overnight, role="require-overnight")
    validate_layover_hours(
        max_layover_hours=args.max_layover,
        min_layover_hours=args.min_layover,
        max_duration_hours=args.max_duration,
        cli=True,
    )
    return {
        "bags": args.bags,
        "carry_on": carry_on,
        "price_cap": args.price_cap,
        "airlines": parse_airline_codes(args.airlines),
        "exclude_airlines": parse_airline_codes(args.exclude_airlines),
        "alliances": parse_alliances(args.alliance),
        "exclude_alliances": parse_alliances(args.exclude_alliance),
        "via": via,
        "exclude_via": exclude_via,
        "no_overnight": no_overnight,
        "require_overnight": require_overnight,
        "exclude_airports": parse_via_airports(args.exclude_airports, role="exclude-airports"),
        "include_airports": parse_via_airports(args.include_airports, role="include-airports"),
        "depart_window": parse_depart_window(args.depart_window),
        "arrive_before": parse_named_clock(args.arrive_before, role="arrive-before"),
        "depart_after": parse_named_clock(args.depart_after, role="depart-after"),
        "max_layover_hours": args.max_layover,
        "min_layover_hours": args.min_layover,
        "max_duration_hours": args.max_duration,
    }


def _run_calendar(args: argparse.Namespace) -> int:
    try:
        origin, destination = parse_route_pair(args.route)
        if args.cmd == "dates":
            start = _parse_iso_date(args.start, "--from")
            end = _parse_iso_date(args.end, "--to")
            occupancy = _occupancy_from_args(args)
            validate_date_window(start, end)
        else:
            around = _parse_iso_date(args.around, "--around")
            if args.flex_days < 1:
                raise ValueError(f"--flex must be at least 1, got {args.flex_days}")
            occupancy = _occupancy_from_args(args)
            if args.top <= 0:
                raise ValueError("--top must be a positive integer")
            start, _ = flex_window(around, args.flex_days)
        trip, nights = resolve_date_trip(args.trip, args.nights)
        shop = _owned_shop_filters_from_args(args)
        seed = calendar_trip(
            origin,
            destination,
            start,
            max_stops=args.max_stops,
            cabin=args.cabin,
            nights=nights,
            bags=shop["bags"],
            carry_on=shop["carry_on"],
            price_cap=shop["price_cap"],
            airlines=shop["airlines"],
            exclude_airlines=shop["exclude_airlines"],
            alliances=shop["alliances"],
            exclude_alliances=shop["exclude_alliances"],
            **occupancy,
        )
        market = _market_from_args(args, origin)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    nearby = args.nearby
    if nearby:
        for note in nearby_notes(
            expand_nearby_trips((seed,), nearby=True),
            exclude_airports=shop["exclude_airports"],
        ):
            print(note, file=sys.stderr)

    options = dict(
        cabin=args.cabin,
        max_stops=args.max_stops,
        trip=trip,
        nights=nights,
        nearby=nearby,
        baggage_buffer=args.baggage_buffer,
        sort=args.sort,
        progress=lambda line: print(line, file=sys.stderr),
        **shop,
        **occupancy,
        **market,
    )
    if args.cmd == "dates":
        reports = _as_report_tuple(search_dates(origin, destination, start, end, **options))
        for report in reports:
            _print_dates_report(report)
        codes = (_dates_exit_code(report) for report in reports)
    else:
        reports = _as_report_tuple(
            search_flex(origin, destination, around, args.flex_days, top=args.top, **options)
        )
        for report in reports:
            _print_flex_report(report)
        codes = (_flex_exit_code(report) for report in reports)
    save_report(args, reports)
    return _combine_exit_codes(codes)


def _run_explore(args: argparse.Namespace) -> int:
    try:
        origin = args.origin.strip().upper()
        members = metro_members(origin)
        if not members and not is_known_iata(origin):
            raise ValueError(f"unknown origin IATA code: {origin!r}")
        if args.month and (args.start or args.days != 7):
            raise ValueError("use either --month or --from/--days, not both")
        if args.month:
            start, days = month_window(args.month, flag="--month")
        else:
            if not args.start:
                raise ValueError("--from or --month is required")
            start = _parse_iso_date(args.start, "--from")
            days = args.days
        if args.top <= 0:
            raise ValueError("--top must be a positive integer")
        occupancy = _occupancy_from_args(args)
        shop = _owned_shop_filters_from_args(args)
        market = _market_from_args(args, members[0] if members else origin)
        validate_explore_window(start, days)
        exclude_regions = parse_exclude_regions(args.exclude_regions)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    nearby = args.nearby
    if nearby:
        for note in nearby_origin_notes(origin, exclude_airports=shop.get("exclude_airports")):
            print(note, file=sys.stderr)

    result = search_explore(
        origin,
        start,
        days=days,
        top=args.top,
        cabin=args.cabin,
        max_stops=args.max_stops,
        nearby=nearby,
        sort=args.sort,
        baggage_buffer=args.baggage_buffer,
        exclude_regions=exclude_regions,
        progress=lambda line: print(line, file=sys.stderr),
        **shop,
        **occupancy,
        **market,
    )
    reports = _as_report_tuple(result)
    codes = []
    for report in reports:
        _print_explore_report(report)
        failures = report.coverage.failed
        codes.append(0 if not failures else 2 if failures == report.coverage.attempted else 3)
    save_report(args, reports)
    return _combine_exit_codes(codes)


def _hidden_city_route(
    args: argparse.Namespace,
) -> tuple[str, str, date, Optional[date]]:
    spec = args.route
    try:
        _pair, dates_part = spec.split(":", 1)
    except ValueError as exc:
        raise ValueError(
            f"invalid route: {spec!r}. Expected ORIGIN-DESTINATION:DATE or "
            "ORIGIN-DESTINATION:OUT:BACK"
        ) from exc
    if "," in dates_part:
        raise ValueError("hidden-city takes one DATE or ORIGIN-DESTINATION:OUT:BACK")
    kind = "rt" if ":" in dates_part else "one-way"
    plan = parse_flight_plan([spec], trip=kind, max_stops=1, adults=args.adults)
    if isinstance(plan, RoundTrip):
        origin, destination, departure, back = (
            plan.origin,
            plan.destination,
            plan.departure_date,
            plan.return_date,
        )
    else:
        trips = as_trips(plan)
        query = trips[0] if len(trips) == 1 else None
        if not isinstance(query, FlightQuery):
            raise ValueError(
                "hidden-city takes one airport pair (no metro codes) and one DATE or "
                "ORIGIN-DESTINATION:OUT:BACK"
            )
        origin, destination, departure, back = (
            query.origin,
            query.destination,
            query.departure_date,
            None,
        )
    if args.return_date:
        named_back = _parse_iso_date(args.return_date, "--return")
        if back is not None and back != named_back:
            raise ValueError("return date in the route and --return must match")
        back = named_back
    return origin, destination, departure, back


def _run_hidden_city(args: argparse.Namespace) -> int:
    try:
        if args.adults < 1:
            raise ValueError("--adults must be at least 1")
        origin, dest, departure, back = _hidden_city_route(args)
        if args.currency is not None:
            args.currency = normalize_currency(args.currency)
        today = date.today()
        if departure < today:
            raise ValueError(f"departure date is in the past: {departure.isoformat()}")
        if back is not None and back < departure:
            raise ValueError(
                f"return date {back.isoformat()} must not be before "
                f"departure {departure.isoformat()}"
            )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    report = search_hidden_city(
        origin,
        dest,
        departure,
        return_date=back,
        adults=args.adults,
        top=args.top,
        currency=args.currency,
    )
    _print_hidden_city_report(report)
    save_report(args, report)
    if report.error is not None and not report.offers:
        return 2
    return 0


def _run_hotel_rooms(args: argparse.Namespace) -> int:
    try:
        check_in = _parse_iso_date(args.check_in, "check-in")
        check_out = _parse_iso_date(args.check_out, "check-out")
        if check_in < date.today():
            raise ValueError(f"check-in date is in the past: {check_in.isoformat()}")
        report = search_hotel_rooms(
            args.hotel_id,
            check_in,
            check_out,
            hotel_name=args.name,
            city=args.city,
            adults=args.adults,
            rooms=args.rooms,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _print_hotel_rooms_report(report)
    save_report(args, report)
    return 2 if report.error is not None else 0


def run_search(args: argparse.Namespace) -> int:
    run = {
        "flights": _run_flights,
        "hotels": _run_hotels,
        "trip": _run_trip,
        "dates": _run_calendar,
        "flex": _run_calendar,
        "explore": _run_explore,
        "hotel-rooms": _run_hotel_rooms,
        "hidden-city": _run_hidden_city,
        "recheck-offer": run_recheck_cli,
    }[args.cmd]
    try:
        return run(args)
    except ValueError as exc:
        # A check only the library makes is still bad input, as it is over MCP.
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
