"""Search bounds and options shared by the parsers and their implementations."""

from typing import Literal, get_args

MAX_DATE_WINDOW_DAYS = 31
MAX_FLEX_DAYS = 15
DEFAULT_EXPLORE_TOP = 12
MAX_EXPLORE_TOP = 30
MAX_STAYS = 31
MAX_NIGHTS = 365
MAX_PAGE = MAX_DATE_WINDOW_DAYS
MAX_OFFERS = 10

# Self-transfer planning allowance. The cap bounds extra searches to 3 per hub.
DEFAULT_MIN_CONNECTION_HOURS = 3.0
DEFAULT_SPLIT_HUBS = 3
MAX_SPLIT_HUBS = 5

DEFAULT_SEEN_DAYS = 7
DEFAULT_QUERY_BUDGET = 20
ENV_RECORD = "VIAJANTE_PRICE_HISTORY"
HISTORY_FILE = "price-history.jsonl"
MAX_ENTRIES = 2000

FlightSort = Literal["ranked", "fare", "price", "duration", "departure", "arrival"]
FlightSearchSort = Literal[FlightSort, "stay"]
FLIGHT_SORTS: tuple[str, ...] = get_args(FlightSort)
FLIGHT_SEARCH_SORTS: tuple[str, ...] = get_args(FlightSearchSort)
