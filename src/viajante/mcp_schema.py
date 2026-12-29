"""Client hints on the SDK-generated inputs. Handler signatures own fields and defaults."""

from __future__ import annotations

from typing import get_args

from viajante import combinations, matrix, meetup, travel_memory
from viajante.dates import MAX_DATE_WINDOW_DAYS, MAX_FLEX_DAYS
from viajante.flight_offers import FLIGHT_SEARCH_SORTS, FLIGHT_SORTS
from viajante.hotels import HotelSourceName
from viajante.mcp_handlers import MAX_HOTEL_STAYS
from viajante.models_common import MAX_STOPS_CHOICES, EvidenceLevel, FlightCabin
from viajante.profile import PROFILE_FIELDS
from viajante.skiplagged import MAX_SEARCH_ADULTS as MAX_HIDDEN_CITY_ADULTS
from viajante.skiplagged_hotels import MAX_DETAIL_ROOMS, MAX_SEARCH_ADULTS
from viajante.split import MAX_SPLIT_HUBS

# Keep simple fields terse. Explain units, non-obvious defaults and where an ID comes from.
_HINTS = {
    "routes": "ORIGIN-DEST:YYYY-MM-DD or ORIGIN-DEST:OUT:BACK with trip=rt.",
    "route": "ORIGIN-DEST without dates.",
    "nights": "Stay length. Implies rt.",
    "nearby_days": "Days either side. Keeps original offers.",
    "query_budget": "Distinct public one-ways. Omit nearby_days.",
    "adaptive_days": "Days either side. Requires query_budget.",
    "incremental": "Return result_id for later calls.",
    "compact": "Short response with IDs for the full local evidence.",
    "since_result": "Same search and compact setting's result_id for JSON Patch.",
    "outbound_after": "Round trip only. Earliest outbound departure, local HH:MM.",
    "return_by": "Round trip only. Latest arrival home, ISO date and time, local or with offset.",
    "min_stay_hours": "Round trip only. Hours between arrival and return departure.",
    "include_price_history": "Google page history, separate from the local log.",
    "exclude_basic_economy": "Unsupported. Report if requested.",
    "max_distance_km": "Requires near. Straight-line distance.",
    "min_rating": "Google 0–5, Booking 0–10.",
    "free_cancellation": "Disable only on explicit request.",
    "radius_km": "Great-circle radius around one IATA airport or LAT,LON.",
    "scheduled_only": "Keep only confirmed scheduled service in the local snapshot.",
    "evidence_id": "From offer.evidence.evidence_id in this process.",
    "cursor": "Previous next_cursor with the same axes and filters.",
    "result_ids": "From search_flights or search_matrix with incremental=true.",
    "min_shared_hours": "Time from last arrival to first return departure.",
    "selection_id": "From a returned hotel offer, not provider_id.",
    "room_rates": "True adds a separate live USD quote.",
    "hotel_id": "Skiplagged provider_id. Omit hotel_name and city.",
    "roster": "Night YYYY-MM-DD to occupant names.",
    "remember_hours": "Store this run's historical quotes locally.",
    "min_drop_percent": "0 requires a strict decrease.",
    "drop_basis": "Requires min_drop_percent when changed.",
    "params": "search_flights or search_hotels arguments. Omit proxy and replay fields.",
    "allow_substitute": "Permit a different flight if the original is missing.",
    "allow_loose_match": "Allow carrier and clock matching for missing identity.",
    "topic": "choose or an exact tool name. Omit for full guide.",
}
_DEAL_HINTS = {
    "start": "Default: first day of the second month ahead.",
    "days": "Departure days checked per route.",
    "query_budget": "Explore pricing plus live checks.",
    "rss": "Public feed URLs. Their prices are ignored.",
    "verify": "False keeps Explore's own fares.",
    "min_distance_km": "One way, great circle.",
    "max_price_per_km": "In currency, over the km of every leg.",
    "min_below_typical_pct": "Below the low end of Google's typical range.",
    "min_drop_pct": "Below the recorded prior low. Needs the local price log.",
    "seen_days": "Days a reported deal stays out.",
    "dry_run": "Do not record deals as reported.",
}
# Common flight filters live once in focused help instead of repeating in
# every tool schema sent at connection time.
_FILTERS = {
    "airlines": "Comma-separated IATA codes.",
    "exclude_airlines": "Comma-separated IATA codes.",
    "alliance": "Star Alliance, SkyTeam or oneworld.",
    "exclude_alliance": "Unsupported on Google Flights.",
    "depart_window": "Local 06:00-20:00 or 6-20.",
    "depart_after": "Local HH:MM.",
    "depart_before": "Local HH:MM.",
    "arrive_before": "Local HH:MM.",
    "arrive_after": "Local HH:MM.",
    "via": "Connections, e.g. AMS,CDG.",
    "exclude_via": "Connections, e.g. AMS,CDG.",
    "no_overnight": "any or comma-separated IATA codes.",
    "require_overnight": "any or comma-separated IATA codes.",
    "include_airports": "Endpoints, e.g. JFK,EWR.",
    "exclude_airports": "Endpoints, e.g. JFK,EWR.",
    "country": "Origin market (gl), ISO alpha-2.",
    "bags": "Unsupported. Report if requested.",
    "carry_on": "Cabin bags for the whole party.",
    "baggage_buffer": "Ranking allowance only.",
    "nearby": "Expand airports, not dates.",
}


def filter_help(fields: frozenset[str]) -> dict[str, str]:
    return {k: v for k, v in _FILTERS.items() if k in fields}


_OPTIONS = {
    "max_stops": MAX_STOPS_CHOICES,
    "leg_max_stops": MAX_STOPS_CHOICES,
    "cabin": get_args(FlightCabin),
    "source": get_args(HotelSourceName),
    "sort": FLIGHT_SORTS,
    "fetch": ("auto", "sweep", "detail"),
    "kind": ("flight", "hotel"),
    "drop_basis": ("previous", "prior_low"),
}
_LIMITS = {
    "flex": (1, MAX_FLEX_DAYS),
    "nearby_days": (0, MAX_FLEX_DAYS),
    "adaptive_days": (0, MAX_FLEX_DAYS),
    "query_budget": (1, MAX_DATE_WINDOW_DAYS),
    "max_hubs": (1, MAX_SPLIT_HUBS),
    "remember_hours": (1, travel_memory.MAX_HOURS),
    "min_drop_percent": (0, 100),
}


def _value(prop: dict) -> dict:
    """Constrain the value branch without excluding an explicit null."""
    return next((v for v in prop.get("anyOf", ()) if v.get("type") != "null"), prop)


def _fields(**groups: str) -> dict:
    return {key: {"type": kind} for kind, keys in groups.items() for key in keys.split()}


def _object(props: dict, required: str = "") -> dict:
    schema = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        schema["required"] = required.split()
    return schema


def _nested(name: str, props: dict) -> None:
    if "balances" in props:
        _value(props["balances"])["items"] = _object(
            _fields(string="program", integer="balance"), "program balance"
        )
    if name == "search_matrix":
        props["query_budget"].update(
            minimum=0,
            maximum=matrix.MAX_PAGE,
            description="0 plans offline. Positive values budget logical trips, not HTTP requests.",
        )
        props["top"]["maximum"] = matrix.MAX_OFFERS
        _value(props["price_cap"])["minimum"] = 1
        for key in ("origins", "destinations"):
            props[key].update(minItems=1, maxItems=matrix.MAX_AIRPORTS)
        for key in ("depart_weekdays", "return_weekdays", "nights"):
            is_stay = key == "nights"
            value = _value(props[key])
            value.update(minItems=1, maxItems=matrix.MAX_STAYS if is_stay else 7)
            value["items"].update(minimum=1, maximum=matrix.MAX_NIGHTS if is_stay else 7)
            props[key]["description"] = (
                "Round-trip stay lengths. Omit for one way."
                if is_stay
                else "ISO weekdays, Monday 1 through Sunday 7."
            )
    elif name == "find_meetup":
        props["result_ids"].update(minItems=1, maxItems=meetup.MAX_RESULTS)
        props["top"]["maximum"] = combinations.MAX_TOP
    elif name == "lookup_airports":
        props["limit"]["minimum"] = 1
    elif name == "combine_flights":
        props["pareto"]["description"] = "Keep total fare vs elapsed time trade-offs before top."
        item = _object(_fields(string="result_id", integer="query_index"), "result_id")
        item["properties"]["query_index"].update(minimum=0, description="Required for batches.")
        props["legs"].update(minItems=2, maxItems=combinations.MAX_LEGS, items=item)
        props["top"]["maximum"] = combinations.MAX_TOP
    elif name == "search_flights":
        props["pareto"]["description"] = (
            "Compare fare and stops with shorter travel or, for sort=stay, longer stays before top."
        )
    elif name == "search_hotels":
        place = _fields(string="location check_in check_out", integer="adults rooms")
        _value(props["stays"]).update(
            minItems=1,
            maxItems=MAX_HOTEL_STAYS,
            items=_object(place, "location check_in check_out"),
        )
        coords = _fields(number="lat lng")
        coords["lat"].update(minimum=-90, maximum=90)
        coords["lng"].update(minimum=-180, maximum=180)
        _value(props["near"]).update(_object(coords, "lat lng"))
    elif name == "split_stay_costs":
        item = _fields(string="name check_in check_out")
        item["total"] = {"type": ["number", "string"], "minimum": 0}
        props["stays"].update(minItems=1, items=_object(item, "name check_in check_out total"))
    elif name == "validate_itinerary":
        props["legs"]["description"] = "One {evidence_id} per selected flight in travel order."
        props["legs"]["items"]["anyOf"] = [
            _object(_fields(string="evidence_id"), "evidence_id"),
            {"required": ["status"]},
        ]
        rules = _fields(
            boolean="chronological no_airport_changes no_consecutive_same_operator "
            "no_overnight require_reproducible",
            integer="bags carry_on max_segments max_stay_days min_stay_days max_stops "
            "required_leg_count",
            number="min_layover max_layover min_stay_hours claimed_fare_total minimum_savings",
            string="arrival_deadline arrive_before depart_after travel_start travel_end",
        )
        rules["relaxations"] = {"type": "array", "items": {"type": "object"}}
        rules["min_layover"]["description"] = rules["max_layover"]["description"] = "Hours."
        rules["min_stay_hours"].update(minimum=0, description="Elapsed hours at each destination.")
        props["constraints"] = _object(rules)
    elif name == "recheck_offer":
        props["offer"]["anyOf"] = [
            _object(_fields(string="evidence_id"), "evidence_id"),
            {"required": ["legs"]},
            {"required": ["offer"]},
        ]
        props["offer"]["description"] = "{evidence_id} from a recent flight, or the full offer."
        props["query"]["description"] = "For full offers only. Defaults to evidence.query."
    elif name == "compare_awards":
        award = _fields(
            string="origin destination departure_date program return_date currency airline "
            "booking_url source cabin evidence",
            integer="points remaining_seats",
            number="taxes",
        )
        for key in (
            "return_date",
            "currency",
            "airline",
            "booking_url",
            "source",
            "remaining_seats",
            "taxes",
        ):
            award[key]["type"] = [award[key]["type"], "null"]
        award["cabin"]["enum"] = list(get_args(FlightCabin))
        award["evidence"].update(enum=list(get_args(EvidenceLevel)), default="user_supplied")
        props["offer"].update(
            properties=award, required="origin destination departure_date program points".split()
        )


def describe_input(name: str, schema: dict) -> dict:
    """Enrich a detached schema. No per-request schema lookup or change to SDK coercion."""
    props = schema["properties"]
    schema["additionalProperties"] = False
    for field, prop in props.items():
        value = _value(prop)
        if field in _HINTS:
            prop["description"] = _HINTS[field]
        if field == "route":
            pair = r"^\s*[A-Za-z]{3}\s*-\s*[A-Za-z]{3}\s*"
            value["pattern"] = pair + (":.+" if name == "search_split_tickets" else "$")
        if name == "search_hotels" and field == "sort":
            value["enum"] = ["price", "distance"]
            prop["description"] = "Distance requires near. Unknown distances sort last."
        elif name == "search_flights" and field == "sort":
            value["enum"] = list(FLIGHT_SEARCH_SORTS)
            prop["description"] = "stay orders round trips by longest elapsed stay, unknown last."
        elif field in _OPTIONS:
            value["enum"] = list(_OPTIONS[field])
        if field in _LIMITS:
            value["minimum"], value["maximum"] = _LIMITS[field]
        if field in {
            "start",
            "end",
            "around",
            "check_in",
            "check_out",
            "departure",
            "return_date",
            "date",
        }:
            value["format"] = "date"
        if field in {"top", "rooms", "adults", "nights", "days", "carry_on", "hotel_id"}:
            if value.get("type") != "array":
                value["minimum"] = 1
        if field in {
            "min_shared_hours",
            "max_arrival_gap_minutes",
            "radius_km",
            "access_minutes",
            "egress_minutes",
            "min_connection_hours",
            "min_connection_minutes",
            "max_connection_minutes",
            "min_stay_hours",
        }:
            value["minimum"] = 0
        if field in {"max_duration", "min_layover", "max_layover"}:
            prop["description"] = "Hours."
            value["minimum"] = 0
        if field == "trip":
            prop["description"] = "one-way or rt" + (
                ", multi requires detail." if "routes" in props else "."
            )
        if field == "deadline_seconds":
            prop["exclusiveMinimum"] = 0
    if name == "search_split_tickets":
        props["route"]["description"] = "ORIGIN-DEST:YYYY-MM-DD or ORIGIN-DEST:OUT:BACK for rt."
    elif name == "watch_price":
        props["name"]["description"] = (
            "Runs a fresh search and records prices. Omit to list watches."
        )
    elif name == "get_travel_memory":
        props["name"]["description"] = "Reads a past quote locally. Omit to list saved snapshots."
    elif name == "search_explore":
        _value(props["month"])["description"] = "YYYY-MM. Omit start."
        for key in ("children", "infants_in_seat", "infants_on_lap"):
            props[key]["enum"] = [0]
        props["adults"]["maximum"] = 1
        props["cabin"]["enum"] = ["economy"]
    elif name in {"search_deals", "manage_profile"}:
        for field, text in _DEAL_HINTS.items():
            if field in props:
                props[field]["description"] = text
        if name == "manage_profile":
            _value(props["clear"])["items"]["enum"] = [*PROFILE_FIELDS, "all"]
    elif name == "search_hidden_city":
        props["adults"]["maximum"] = MAX_HIDDEN_CITY_ADULTS
    elif name == "search_hotel_rooms":
        props["rooms"]["maximum"] = MAX_DETAIL_ROOMS
        props["adults"]["maximum"] = MAX_SEARCH_ADULTS
    _nested(name, props)
    return schema
