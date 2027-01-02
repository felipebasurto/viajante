"""Match explicit tokens in a draft against one stored flight, without interpreting prose."""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal
from functools import lru_cache
from typing import Any, Optional

from viajante.airports import is_known_iata
from viajante.models_common import ISO_4217_CODES

_URL = re.compile(r"""(?<!\w)https?://[^\s)\]>"'`]+""")
_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_TIMESTAMP = re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?\b")
_CLOCK = re.compile(r"(?<!\w)(?<!\d:)\d{2}:\d{2}(?!\w|:\d)")
_CLOCK_PAIR = re.compile(
    r"(?<!\w)(?<!\d:)(\d{2}:\d{2})[ \t]*(?:->|→|–|-)[ \t]*(\d{2}:\d{2})(?!\w|:\d)"
)
_FLIGHT = re.compile(r"\b(?:[A-Z][A-Z0-9]|[0-9][A-Z])[ -]?\d{1,4}[A-Z]?\b(?![.,]\d)")
_ROUTE = re.compile(r"\b[A-Z]{3}(?:[ \t]*(?:->|→|–|-|\bto\b|\ba\b)[ \t]*[A-Z]{3})+\b")
_CODE = re.compile(r"\b[A-Z]{3}\b")
_NUMBER = r"[+-]?\d+(?:[.,]\d+)*"
# ISO codes that are ordinary words in prose ("top 3", "for all 2") unless in capitals.
# ponytail: a fixed list of common English words. Upgrade: a dictionary of frequent words.
_WORD_CODES = frozenset("ALL BAM BOB COP CUP GEL KGS MAD MOP PEN PHP RON RUB SOS TOP TRY".split())


@lru_cache(maxsize=32)
def _money_patterns(currency: object) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """Money claims, and an airport code just before one. The offer's own code fits any case."""
    words = _WORD_CODES - {currency}
    codes = "|".join(sorted(ISO_4217_CODES - words))
    mark = r"(?:(?i:[A-Z]{0,2}\$|[€£¥₹₩]|euros?|" + codes + ")|" + "|".join(sorted(words)) + ")"
    money = re.compile(
        rf"(?<!\w)(?<!\d[.,])(?:(?P<pre>{mark})[ \t]*(?P<a>{_NUMBER})"
        rf"|(?P<b>{_NUMBER})[ \t]*(?P<post>{mark}))(?!\w|[.,]\d)"
    )
    return money, re.compile(rf"\b[A-Z]{{3}}(?=[ \t]+{_NUMBER}[ \t]*{mark}(?!\w))")


def _amount(raw: str) -> Optional[Decimal]:
    """Accept decimal points, decimal commas and grouped English prices."""
    if re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?", raw):
        return Decimal(raw.replace(",", ""))
    if re.fullmatch(r"[+-]?\d+(?:\.\d+|,\d{1,2})?", raw):
        return Decimal(raw.replace(",", "."))
    return None


def _facts(offer: Mapping[str, Any]) -> dict[str, set[str]]:
    """Whitelist offer fields. A query, token, or retrieval time cannot prove a segment."""
    facts: dict[str, set[str]] = {
        key: set()
        for key in (
            "url",
            "airport",
            "route",
            "date",
            "clock",
            "clock_pair",
            "flight_number",
            "timestamp",
        )
    }

    def add(kind: str, *values: object) -> None:
        for value in values:
            if isinstance(value, str) and value:
                if kind == "flight_number":
                    value = "".join(value.upper().split()).replace("-", "")
                facts[kind].add(value)

    def endpoints(first: Mapping[str, Any], last: Mapping[str, Any]) -> None:
        for key, start, end in (
            ("route", "origin", "destination"),
            ("clock_pair", "departure", "arrival"),
        ):
            if first.get(start) and last.get(end):
                add(key, f"{first[start]}-{last[end]}")

    proof = offer["evidence"]
    add("url", proof.get("offer_url"), proof.get("query_url"), offer.get("google_flights_url"))
    add("clock", offer.get("departure"), offer.get("arrival"))
    for number in offer.get("flight_numbers") or ():
        add("flight_number", number)
    for leg in offer.get("legs") or ():
        add("clock", leg.get("departure"), leg.get("arrival"))
        endpoints(leg, leg)
        segments = leg.get("segments") or ()
        for segment in segments:
            start, end = segment.get("origin"), segment.get("destination")
            add("airport", start, end)
            endpoints(segment, segment)
            for endpoint in ("departure", "arrival"):
                day, clock = segment.get(endpoint + "_date"), segment.get(endpoint)
                add("date", day)
                add("clock", clock)
                if day and clock:
                    add("timestamp", f"{day}T{clock}")
            add("flight_number", segment.get("flight_number"))
        if segments:
            endpoints(segments[0], segments[-1])
    return facts


def verify_flight_claims(
    answer: str, offer: Mapping[str, Any], glyphs: Mapping[str, str]
) -> dict[str, object]:
    """Compare literal claims. Preserve the old checker's unowned row shape."""
    proof = offer["evidence"]
    price, currency = offer["price"], proof.get("currency")
    amount = Decimal(str(price)) if type(price) in (int, float) and price > 0 else None
    facts = _facts(offer)
    checked = 0
    kinds: set[str] = set()
    unowned: dict[tuple[str, str], dict[str, str]] = {}

    def check(kind: str, text: str, valid: bool) -> None:
        nonlocal checked
        checked += 1
        kinds.add(kind)
        if not valid:
            unowned[kind, text] = {"kind": kind, "text": text}

    # Consume whole tokens first. A URL may contain a date; a clock may touch a currency.
    rest = answer
    for kind, pattern in (
        ("url", _URL),
        ("timestamp", _TIMESTAMP),
        ("date", _DATE),
        ("clock", _CLOCK),
        ("flight_number", _FLIGHT),
    ):
        if kind == "clock":
            for clocks in _CLOCK_PAIR.finditer(rest):
                value = "-".join(clocks.groups())
                check("clock_pair", clocks.group(), value in facts["clock_pair"])
        for match in pattern.finditer(rest):
            token = match.group().rstrip(".,;:!?")
            value = token.replace(" ", "").replace("-", "") if kind == "flight_number" else token
            check(kind, token, value in facts[kind])
        rest = pattern.sub("|", rest)

    for match in _ROUTE.finditer(rest):
        codes = _CODE.findall(match.group())
        for airport in codes:
            check("airport", airport, airport in facts["airport"])
        for left, right in zip(codes, codes[1:], strict=False):
            pair = f"{left}-{right}"
            check("route", pair, pair in facts["route"])
    rest = _ROUTE.sub("|", rest)

    # MAD can name an airport or the Moroccan dirham. With an explicit trailing
    # currency, preserve an adjacent airport as its own claim ("MAD 90 EUR").
    money, before_fare = _money_patterns(currency)
    rest = before_fare.sub(
        lambda m: m.group() + "|" if m.group() in facts["airport"] else m.group(),
        rest,
    )
    for match in money.finditer(rest):
        mark = (match.group("pre") or match.group("post")).upper()
        if mark in ("EURO", "EUROS"):
            mark = "EUR"
        code = glyphs.get(mark, mark)
        quoted = _amount(match.group("a") or match.group("b"))
        check("currency", match.group(), code == currency)
        check("amount", match.group(), quoted is not None and quoted == amount and code == currency)
    rest = money.sub("|", rest)

    for code in _CODE.findall(rest):
        if code == currency:
            check("currency", code, True)
        elif code in facts["airport"] or is_known_iata(code):
            check("airport", code, code in facts["airport"])
        elif code in ISO_4217_CODES:
            check("currency", code, code == currency)

    return {
        "ok": checked > 0 and not unowned,
        "scope": "flight_offer",
        "evidence_id": proof["evidence_id"],
        "searches": 1,
        "checked": checked,
        "checked_kinds": sorted(kinds),
        "unowned": list(unowned.values()),
        "note": "Only explicit tokens are checked against this stored offer. Prose and current "
        "availability are outside the check.",
    }
