"""Local public rate sheets. Neither retail search evidence nor live availability."""

from __future__ import annotations

import csv
import hashlib
import io
import os
import re
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Mapping

from selectolax.lexbor import LexborHTMLParser

from viajante.airports import is_known_iata
from viajante.dates import parse_route_pair
from viajante.envelope import stamp_local
from viajante.storage import default_state_dir, exclusive_lock, write_bytes_atomic

CATALOGS = {
    "gsa": "https://www.gsa.gov/system/files/awards_2027.csv",
    "banff": "https://parks.canada.ca/pn-np/ab/banff/visit/tarifs-fees",
}


_Index = dict[str, list[tuple[int, int]]]


@lru_cache(maxsize=1)
def _contracts(data: bytes) -> tuple[list[str], _Index]:
    """Index one validated publication, not a filename or a particular query."""

    @lru_cache(maxsize=128)
    def contract_date(value: str) -> date:
        return datetime.strptime(value, "%m/%d/%Y").date()

    stream = io.BytesIO(data)
    if data.startswith(b"\xef\xbb\xbf"):
        stream.seek(3)
    # Decode one physical line at a time. DictReader consumes a whole logical
    # record, including quoted newlines, without reading ahead into the next.
    rows = csv.DictReader((line.decode() for line in stream), strict=True)
    if not rows.fieldnames or len(set(rows.fieldnames)) != len(rows.fieldnames):
        raise ValueError("Invalid GSA columns")
    index: _Index = {}
    offset = stream.tell()
    for row in rows:
        if None in row or None in row.values() or row["AWARD_YEAR"] != "2027":
            raise ValueError("Unexpected GSA row")
        a, b = row["ORIGIN_AIRPORT_ABBREV"], row["DESTINATION_AIRPORT_ABBREV"]
        if not re.fullmatch("[A-Z]{3}", a) or not re.fullmatch("[A-Z]{3}", b):
            raise ValueError("Invalid GSA airports")
        start = contract_date(row["EFFECTIVE_DATE"])
        end = contract_date(row["EXPIRATION_DATE"])
        if end < start or not row["AIRLINE_ABBREV"] or not row["ITEM_NUM"]:
            raise ValueError("Invalid GSA contract")
        origin, destination = row["ORIGIN_COUNTRY"], row["DESTINATION_COUNTRY"]
        if not origin.strip() or not destination.strip():
            raise ValueError("Missing GSA country")
        for code in ("YCA", "_CA"):
            amount = row[code + "_FARE"]
            if not re.fullmatch(r"[0-9]{1,8}", amount) or (code == "YCA" and not int(amount)):
                raise ValueError("Invalid GSA coach rate")
        index.setdefault(min(a, b) + max(a, b), []).append((offset, stream.tell()))
        offset = stream.tell()
    if not index:
        raise ValueError("Missing GSA data")
    return list(rows.fieldnames), index


def _gsa(data: bytes, pair: tuple[str, str], day: date) -> dict:
    rates = []
    fields, index = _contracts(data)
    spans = index.get(min(pair) + max(pair), [])
    records = io.StringIO(b"".join(data[a:b] for a, b in spans).decode(), newline="")
    for row in csv.DictReader(records, fieldnames=fields, strict=True):
        start = datetime.strptime(row["EFFECTIVE_DATE"], "%m/%d/%Y").date()
        end = datetime.strptime(row["EXPIRATION_DATE"], "%m/%d/%Y").date()
        if not start <= day <= end:
            continue
        a, b = row["ORIGIN_AIRPORT_ABBREV"], row["DESTINATION_AIRPORT_ABBREV"]
        domestic = row["ORIGIN_COUNTRY"] == row["DESTINATION_COUNTRY"] == "UNITED STATES"
        for code in ("YCA", "_CA"):
            amount = row[code + "_FARE"]
            if int(amount):
                rates.append(
                    dict(
                        item=row["ITEM_NUM"],
                        published_route=f"{a}-{b}",
                        airline=row["AIRLINE_ABBREV"],
                        effective=str(start),
                        expires=str(end),
                        fare_code=code,
                        capacity_controlled=code == "_CA",
                        amount=int(amount),
                        amount_text=amount,
                        taxes="included" if domestic else None,
                        all_fees_included=False,
                    )
                )
    return dict(
        provider="US General Services Administration",
        route="-".join(pair),
        departure_date=str(day),
        price_basis="per_person_one_way",
        currency="USD",
        access="eligible_government_travel_only",
        rates=rates,
        terms_url="https://www.gsa.gov/travel/air-travel-city-pair-program",
    )


def _banff(text: str) -> dict:
    doc = LexborHTMLParser(text)
    title = doc.css_first("title")
    if not title or title.text(strip=True) != "Fees - Banff National Park":
        raise ValueError("Wrong park")
    source = doc.css_first('meta[property="og:url"]')
    if source and source.attributes.get("content") != CATALOGS["banff"]:
        raise ValueError("Conflicting park source")
    modified = doc.css_first('meta[name="dcterms.modified"]')
    updated = modified.attributes.get("content") if modified else None
    rates: list[dict] = []
    fees: list[dict] = []
    for table in doc.css("h4 + table"):
        heading = table.prev
        while heading and heading.tag == "-text":
            heading = heading.prev
        overnight = heading and heading.text(strip=True) == "oTENTik – One Night"
        for tr in table.css("tr"):
            fields = [td.text(strip=True) for td in tr.css("td")]
            if len(fields) != 3:
                if overnight:
                    raise ValueError("Missing unit rate")
                continue
            _, name, amount = fields
            if not overnight and name not in (
                "Online Reservation, Modification or Cancellation",
                "Reservation, Modification or Cancellation by phone",
            ):
                continue
            match = re.fullmatch(r"\$\s*(\d{1,5}\.\d{2})", amount)
            if not match or not float(match[1]) or (overnight and not name.endswith("oTENTik")):
                raise ValueError("Unexpected rate")
            (rates if overnight else fees).append(
                dict(title=name, amount_text=amount, amount=float(match[1]))
            )
    if not rates:
        raise ValueError("Missing oTENTik rates")
    return dict(
        provider="Parks Canada",
        publication=title.text(strip=True),
        publication_modified=date.fromisoformat(updated).isoformat() if updated else None,
        price_basis="per_unit_one_night",
        currency="CAD",
        taxes="included",
        taxes_basis="reservation_policy",
        reservation_fee_basis="per_accommodation_per_stay",
        reservation_fee_refundable=False,
        service_fees=fees or None,
        rates=rates,
        free_cancellation=None,
        terms_url="https://parks.canada.ca/termes-terms/reservation",
    )


def lookup_tariffs(
    catalog: str,
    *,
    route: str | None = None,
    departure_date: str | None = None,
    import_file: Path | None = None,
) -> dict:
    """Read a validated local file; only an explicit import installs a new copy."""
    if catalog not in CATALOGS:
        raise ValueError("catalog must be gsa or banff")
    if catalog == "gsa":
        if not route or not departure_date:
            raise ValueError("GSA requires route and departure_date")
        pair = parse_route_pair(route.upper())
        if pair[0] == pair[1] or not all(is_known_iata(x) for x in pair):
            raise ValueError("route requires two different airports")
        day = date.fromisoformat(departure_date)
    elif route is not None or departure_date is not None:
        raise ValueError("Banff publishes undated lodging rates; omit route and departure_date")
    target = default_state_dir() / "tariffs" / catalog
    report: dict = dict(
        catalog=catalog,
        source_url=CATALOGS[catalog],
        evidence="local_import",
        availability=None,
        priced_adults=None,
        rates=[],
    )
    try:
        with (import_file or target).open("rb") as stream:
            data = stream.read(8_000_001)
            imported = os.fstat(stream.fileno()).st_mtime
        if len(data) > 8_000_000:
            raise ValueError("Rate sheet too large")
        parsed = _gsa(data, pair, day) if catalog == "gsa" else _banff(data.decode("utf-8-sig"))
        if import_file is not None:
            with exclusive_lock(target):
                write_bytes_atomic(data, target)
                imported = target.stat().st_mtime
    except (OSError, csv.Error, KeyError, ValueError) as exc:
        code = "catalog_missing" if isinstance(exc, FileNotFoundError) else "catalog_unreadable"
        return stamp_local(
            report,
            status="failed",
            completeness="blocked",
            empty_reason="not_loaded",
            error_code=code,
        )
    report.update(
        parsed,
        sha256=hashlib.sha256(data).hexdigest(),
        imported_at=datetime.fromtimestamp(imported, timezone.utc).isoformat(),
    )
    if not parsed["rates"]:
        return stamp_local(report, status="no_results", empty_reason="filtered_out")
    return stamp_local(report)


def lookup_tariffs_tool(
    catalog: str, *, route: str | None = None, departure_date: str | None = None
) -> Mapping[str, object]:
    return lookup_tariffs(catalog, route=route, departure_date=departure_date)
