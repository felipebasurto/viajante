"""Client hints on the SDK-generated inputs. Handler signatures own fields and defaults."""

from __future__ import annotations

from typing import get_args

from viajante import combinations, travel_memory
from viajante.comparison import Preference
from viajante.dates import MAX_DATE_WINDOW_DAYS, MAX_FLEX_DAYS
from viajante.flight_offers import FLIGHT_SORTS
from viajante.hotels import HotelSourceName
from viajante.journeys import MODES, Objective
from viajante.mcp_handlers import MAX_HOTEL_STAYS
from viajante.models_common import MAX_STOPS_CHOICES, EvidenceLevel, FlightCabin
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
    "since_result": "Same search's result_id for JSON Patch.",
    "include_price_history": "Google page history, separate from the local log.",
    "exclude_basic_economy": "Unsupported. Report if requested.",
    "max_distance_km": "Requires near. Straight-line distance.",
    "min_rating": "Google 0–5, Booking 0–10.",
    "free_cancellation": "Disable only on explicit request.",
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
    "via": "Comma-separated connection airports.",
    "exclude_via": "Comma-separated connection airports.",
    "no_overnight": "any or comma-separated IATA codes.",
    "require_overnight": "any or comma-separated IATA codes.",
    "include_airports": "Comma-separated route endpoints.",
    "exclude_airports": "Comma-separated route endpoints.",
    "country": "Origin market (gl), ISO alpha-2.",
    "bags": "Unsupported. Report if requested.",
    "carry_on": "Cabin bags for the whole party.",
    "baggage_buffer": "Ranking allowance only.",
    "nearby": "Expand airports, not dates.",
}


def filter_help(fields: frozenset[str]) -> dict[str, str]:
    return {k: v for k, v in _FILTERS.items() if k in fields}


_OPTIONS = {
    "objective": get_args(Objective),
    "preference": get_args(Preference),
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
    if name == "lookup_tariffs":
        props["catalog"]["enum"] = ["gsa", "banff"]
        _value(props["departure_date"])["format"] = "date"
    elif name == "door_to_door":
        fields = _fields(string="origin destination currency", integer="adults")
        leg = dict(
            fields,
            **_fields(
                string="id mode provider depart_at arrive_at basis",
                integer="priced_adults",
                number="amount extra_fees",
                boolean="taxes_included",
            ),
        )
        leg["mode"]["enum"] = list(MODES)
        leg["depart_at"]["format"] = leg["arrive_at"]["format"] = "date-time"
        fields["legs"] = dict(
            type="array",
            minItems=1,
            maxItems=256,
            items=_object(
                leg,
                "id mode provider origin destination currency adults basis "
                "depart_at arrive_at amount",
            ),
        )
        props["journey"].update(_object(fields, "origin destination currency adults legs"))
    elif name in ("compare_quotes", "search_tradeoffs", "meet_in_the_middle"):
        required = "id provider kind destination date basis currency nights adults amount"
        fields = _fields(
            string="id provider kind destination date basis currency origin location refund cabin",
            integer="nights adults rooms priced_adults priced_rooms minutes stops",
            number="amount extra_fees",
            boolean="taxes_included",
        )
        fields["date"]["format"] = "date"
        fields["kind"]["enum"] = ["one_way", "package", "stay", "split"]
        fields["basis"]["enum"] = ["group", "person"]
        fields["cabin"]["enum"] = list(get_args(FlightCabin))
        fields["refund"]["enum"] = ["free", "non_refundable", "conditional"]
        optional = "priced_adults priced_rooms minutes stops extra_fees taxes_included refund cabin"
        for field in optional.split():
            fields[field] = {"anyOf": [fields[field], {"type": "null"}]}
        if name == "meet_in_the_middle":
            visit = dict(fields, **_fields(string="group arrive_at leave_at"))
            visit["arrive_at"]["format"] = visit["leave_at"]["format"] = "date-time"
            meeting = _fields(string="currency", integer="minor_digits")
            meeting["minor_digits"].update(minimum=0, maximum=4)
            meeting["groups"] = dict(
                type="object",
                minProperties=2,
                maxProperties=12,
                additionalProperties=dict(type="array", items=dict(type="string")),
            )
            meeting["packages"] = dict(
                type="array",
                minItems=1,
                maxItems=256,
                items=_object(visit, required + " origin group arrive_at leave_at"),
            )
            meeting["stays"] = dict(
                type="array",
                minItems=1,
                maxItems=256,
                items=_object(fields, required + " rooms location"),
            )
            props["meeting"].update(_object(meeting, "groups packages stays currency minor_digits"))
            return
        if name == "search_tradeoffs":
            fields.update(_fields(string="point", number="distance_km"))
        else:
            props["combine_with"]["description"] = "Matching package or stay ID to add."
        props["quotes" if name == "compare_quotes" else "alternatives"].update(
            items=_object(fields, required), minItems=1, maxItems=256
        )
        props["reference"]["description"] = "Quote ID for price differences."
    elif name in ("search_batch", "research_optimizer", "search_anywhere"):
        fields = _fields(string="currency", object="filters")
        fields["landmarks"] = {
            "type": "object",
            "description": "Location to named points. filters.near may name one at every location.",
            "additionalProperties": {
                "type": "object",
                "minProperties": 1,
                "maxProperties": 16,
                "additionalProperties": _object(_fields(number="lat lng"), "lat lng"),
            },
        }
        for key in ("origins", "destinations", "locations", "providers"):
            fields[key] = {"type": "array", "items": {"type": "string"}, "minItems": 1}
        fields["providers"]["items"]["enum"] = list(get_args(HotelSourceName))
        fields["windows"] = {
            "type": "array",
            "items": {
                "type": "array",
                "minItems": 2,
                "maxItems": 2,
                "items": {"type": "string", "format": "date"},
            },
        }
        fields["nights"] = {
            "type": "array",
            "items": {"type": "integer", "minimum": 0, "maximum": 365},
        }
        fields["parties"] = {
            "type": "array",
            "items": _object(_fields(integer="adults rooms"), "adults"),
        }
        props["limit"].update(minimum=1, maximum=31)
        props["cursor"]["minimum"] = 0
        if name != "search_batch":
            fields.pop("locations")
            fields.pop("landmarks")
            fields["max_queries"] = dict(type="integer", minimum=1, maximum=100)
            fields["providers"]["items"]["enum"] = ["google"]
            fields["parties"]["items"] = _object(_fields(integer="adults"), "adults")
            for key in ("origins", "nights", "parties"):
                fields[key].update(minItems=1, maxItems=1)
            props["budget"].update(minimum=0, maximum=100)
            if name == "search_anywhere":
                fields.update(_fields(number="total_cap", integer="rooms", object="hotel_filters"))
                fields["nights"]["items"]["minimum"] = 1
                fields["countries"] = dict(
                    type="array",
                    items=dict(type="string"),
                    minItems=1,
                    maxItems=32,
                    description="Country codes or ['*'] for worldwide catalogue pages.",
                )
                fields["airport_cursor"] = dict(type="integer", minimum=0)
                props["anywhere"].update(
                    _object(fields, "origins windows nights total_cap currency"),
                    oneOf=[{"required": ["destinations"]}, {"required": ["countries"]}],
                    dependentRequired={"airport_cursor": ["countries"]},
                )
            else:
                props["research"].update(_object(fields, "origins destinations windows nights"))
            return
        props["spec"].update(
            _object(fields, "windows nights"),
            oneOf=[
                {"required": ["origins", "destinations"]},
                {"required": ["locations", "currency"]},
            ],
        )
        props["budget"].update(minimum=0, maximum=31)
        props["retry_cell"]["description"] = "Retry one failed, expired or uncertain cell."
    elif name == "combine_flights":
        item = _object(_fields(string="result_id", integer="query_index"), "result_id")
        item["properties"]["query_index"].update(minimum=0, description="Required for batches.")
        props["legs"].update(minItems=2, maxItems=combinations.MAX_LEGS, items=item)
        props["top"]["maximum"] = combinations.MAX_TOP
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
            number="min_layover max_layover claimed_fare_total minimum_savings",
            string="arrival_deadline arrive_before depart_after travel_start travel_end",
        )
        rules["relaxations"] = {"type": "array", "items": {"type": "object"}}
        rules["min_layover"]["description"] = rules["max_layover"]["description"] = "Hours."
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
            value["minimum"] = 1
        if field in {"min_connection_hours", "min_connection_minutes", "max_connection_minutes"}:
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
    elif name == "search_hidden_city":
        props["adults"]["maximum"] = MAX_HIDDEN_CITY_ADULTS
    elif name == "search_hotel_rooms":
        props["rooms"]["maximum"] = MAX_DETAIL_ROOMS
        props["adults"]["maximum"] = MAX_SEARCH_ADULTS
    _nested(name, props)
    return schema
