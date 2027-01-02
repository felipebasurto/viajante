"""Public RSS and Atom feeds as untrusted hints: a route, sometimes a date, never a fare.

Only airport codes and dates leave this module. Feed text and feed prices do not.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from itertools import islice
from typing import Collection, Iterable, Iterator, Optional, Sequence
from urllib.parse import urlsplit
from xml.etree import ElementTree
from xml.parsers import expat

from viajante.airports import (
    _MAJOR_IATA,
    _fold,
    is_known_iata,
    metro_members,
    metro_of,
    place_label_codes,
    place_spellings,
)
from viajante.control import checkpoint
from viajante.runtime import package_version

MAX_FEEDS = 5
MAX_FEED_BYTES = 2_000_000
MAX_FEED_ITEMS = 100
FEED_TIMEOUT_SECONDS = 15.0
_PLACE_WORDS = 4
_CODE_PAIR = re.compile(r"\b([A-Z]{3})\s?(?:-|–|—|→|/)\s?([A-Z]{3})\b")
_WORD = re.compile(r"[^\W\d_][\w.'’-]*")
_TAGS = re.compile(r"<[^<>]*>")
_TO = re.compile(r"\bto\b|→", re.IGNORECASE)
_PLACE_END = re.compile(r"[,;:(|]")
_CLAUSE_END = re.compile(r"[,;:()|]")
_MONTHS = "january february march april may june july august september october november december"
_MONTH = "|".join(f"{name}|{name[:3]}" for name in _MONTHS.split())
_DATES = re.compile(
    r"\b(?:(?P<iso>\d{4}-\d{2}-\d{2})"
    rf"|(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<m1>{_MONTH})\.?,?\s+(?P<y1>\d{{4}})"
    rf"|(?P<m2>{_MONTH})\.?\s+(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<y2>\d{{4}}))\b",
    re.IGNORECASE,
)


class FeedError(Exception):
    """A feed that could not be read. The message names no query string or credential."""


@dataclass(frozen=True)
class FeedHint:
    origins: tuple[str, ...]
    destinations: tuple[str, ...]
    dates: tuple[date, ...]


def feed_label(url: str) -> str:
    """Host and path. A query string or user info can hold a private token."""
    parts = urlsplit(url)
    return f"{parts.hostname or ''}{parts.path}"


def check_feed_url(url: str) -> str:
    text = url.strip()
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("rss must be an http or https feed URL")
    return text


def fetch_feed(url: str) -> bytes:
    # Imported here: urllib.request loads ssl, email and http, which startup need not pay for.
    from urllib.request import Request, urlopen

    request = Request(url, headers={"User-Agent": f"viajante/{package_version()}"})
    give_up = time.monotonic() + FEED_TIMEOUT_SECONDS
    body = bytearray()
    checkpoint()
    try:
        with urlopen(request, timeout=FEED_TIMEOUT_SECONDS) as response:
            while chunk := response.read1(65536):
                checkpoint()
                body += chunk
                if len(body) > MAX_FEED_BYTES:
                    raise FeedError(f"the feed is over {MAX_FEED_BYTES} bytes")
                if time.monotonic() > give_up:
                    raise FeedError("the feed did not finish loading in time")
    except TimeoutError as exc:
        raise FeedError("the feed did not answer in time") from exc
    except (OSError, ValueError) as exc:
        status = getattr(exc, "code", None)
        reason = f"HTTP {status}" if status else type(exc).__name__
        raise FeedError(f"the feed could not be fetched ({reason})") from exc
    return bytes(body)


def _refuse_entity(*_args: object) -> None:
    raise FeedError("the feed declares XML entities, which are not read")


def _items(body: bytes) -> list[tuple[str, str]]:
    """(title, description) for each item or entry."""
    guard = expat.ParserCreate()
    guard.EntityDeclHandler = _refuse_entity
    try:
        guard.Parse(body, True)
        root = ElementTree.fromstring(body)
    except (expat.ExpatError, ElementTree.ParseError, ValueError, LookupError) as exc:
        raise FeedError("the response is not a readable RSS or Atom feed") from exc

    def name(node: ElementTree.Element) -> str:
        return node.tag.rpartition("}")[2].lower()

    if name(root) not in ("rss", "feed", "rdf"):
        raise FeedError("the response is not a readable RSS or Atom feed")
    rows = []
    for node in root.iter():
        if name(node) not in ("item", "entry"):
            continue
        texts = {name(child): "".join(child.itertext()) for child in node}
        detail = texts.get("description") or texts.get("summary") or texts.get("content") or ""
        rows.append((" ".join(texts.get("title", "").split()), _TAGS.sub(" ", detail)))
        if len(rows) == MAX_FEED_ITEMS:
            break
    return rows


def _codes(words: Sequence[str]) -> tuple[str, ...]:
    label = " ".join(words)
    if len(label) == 3:
        # "THE", "Goa" and "USA" are also IATA codes of other places.
        if not label.isupper() or label == "USA":
            return ()
        return metro_members(label) or ((label,) if is_known_iata(label) else ())
    if not words[0][0].isupper():
        return ()
    codes = place_label_codes(label)
    # A city's airliner airports, without the small fields the catalogue lists beside them.
    main = [code for code in codes if metro_of(code) or code in _MAJOR_IATA]
    metro = metro_members(metro_of(main[0]) or "") if main else ()
    return tuple(sorted(main, key=lambda c: metro.index(c) if c in metro else 99)) or codes


def _leading_place(text: str, start: int, end: int) -> tuple[str, ...]:
    stop = _PLACE_END.search(text, start, end)
    words = [
        word.group()
        for word in islice(_WORD.finditer(text, start, stop.start() if stop else end), _PLACE_WORDS)
    ]
    for size in range(len(words), 0, -1):
        if codes := _codes(words[:size]):
            return codes
    return ()


# (start, end, home codes) of one mention, in the order mentions are reported.
_Mention = tuple[int, int, tuple[str, ...]]


def _home_starts(homes: Collection[str]) -> frozenset[str]:
    """Folded first words of every label that can name a home airport."""
    starts = {code.casefold() for code in homes}
    for code in homes:
        if metro := metro_of(code):
            starts.add(metro.casefold())
        starts.update(spelling.partition(" ")[0] for spelling in place_spellings(code))
    return frozenset(starts)


def _home_mentions(text: str, homes: Collection[str], starts: Collection[str]) -> list[_Mention]:
    """Every mention of a home airport, in one pass: by clause, longest label first."""
    folded = _fold(text)
    if not any(start in folded for start in starts):
        return []
    found: list[_Mention] = []
    offset = 0
    for clause in _CLAUSE_END.split(text):
        words = [(m.group(), offset + m.start(), offset + m.end()) for m in _WORD.finditer(clause)]
        offset += len(clause) + 1
        rows: list[tuple[int, _Mention]] = []
        for index, (first, start, _) in enumerate(words):
            if not first[0].isupper() or _fold(first).partition(" ")[0] not in starts:
                continue
            for size in range(1, min(len(words) - index, _PLACE_WORDS) + 1):
                group = words[index : index + size]
                codes = tuple(c for c in _codes([w for w, *_ in group]) if c in homes)
                if codes:
                    rows.append((-size, (start, group[-1][2], codes)))
        found.extend(mention for _, mention in sorted(rows))
    return found


def _named(mentions: Iterable[_Mention]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(code for *_, codes in mentions for code in codes))


def _route(
    text: str, homes: Collection[str], starts: Collection[str]
) -> Optional[tuple[tuple[str, ...], tuple[str, ...]]]:
    """(home origins, destination airports) of the first route a line names from a home airport."""
    for left, right in _CODE_PAIR.findall(text):
        origins = tuple(dict.fromkeys(code for code in _codes([left]) if code in homes))
        if origins and (codes := _codes([right])):
            return origins, codes
    if text.isupper():
        # Every word would look like a code. Title case keeps the place names readable.
        text = text.title()
    arrows = _TO.finditer(text)
    arrow = next(arrows, None)
    if arrow is None or not (mentions := _home_mentions(text, homes, starts)):
        return None
    first_end = min(m[1] for m in mentions)
    # Before the first mention, only a later " from " can still lead to a home.
    last_from = text.rfind(" from ", 0, max(m[0] for m in mentions))
    tail = -1
    while arrow is not None:
        end = arrow.end()
        if tail < end:
            tail = text.find(" from ", end)
            if tail < 0:
                tail = len(text)
        if (first_end <= arrow.start() or tail <= last_from) and (
            codes := _leading_place(text, end, tail)
        ):
            origins = _named(m for m in mentions if m[1] <= arrow.start()) or _named(
                m for m in mentions if m[0] >= tail
            )
            return origins, codes
        arrow = next(arrows, None)
    return None


def _dates(text: str) -> Iterator[date]:
    for match in _DATES.finditer(text):
        found = match.groupdict()
        try:
            if found["iso"]:
                yield date.fromisoformat(found["iso"])
                continue
            day, month, year = (found[f"{key}1"] or found[f"{key}2"] for key in "dmy")
            yield datetime.strptime(f"{day} {month[:3]} {year}", "%d %b %Y").date()
        except ValueError:
            continue


def feed_hints(body: bytes, homes: Collection[str]) -> tuple[int, list[FeedHint]]:
    """How many items the feed holds, and the ones that name a route from a home airport.

    ponytail: one route per item, read from "X to Y", "to Y from X" or "AAA-BBB". An item
    phrased another way is not matched. A city name the catalogue lists only elsewhere
    resolves to that other place; the live check then prices the airport it names.
    """
    rows = _items(body)
    today = date.today()
    hints = []
    starts = _home_starts(homes)
    for title, detail in rows:
        checkpoint()
        route = _route(title, homes, starts) or _route(detail, homes, starts)
        if route is None:
            continue
        dates = tuple(_dates(f"{title} {detail}"))
        future = tuple(sorted({day for day in dates if day >= today}))
        if dates and not future:
            continue
        origins, codes = route
        metros = {metro_of(code) for code in origins} - {None}
        codes = tuple(c for c in codes if c not in origins and metro_of(c) not in metros)
        if codes:
            hints.append(FeedHint(origins, codes, future))
    return len(rows), hints
