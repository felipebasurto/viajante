"""Local arithmetic on explicit quotes. Caller data never enters the search ledger."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal, Mapping, Sequence, get_args

from viajante.airports import is_known_iata
from viajante.envelope import stamp_local
from viajante.models_common import ISO_4217_CODES, FlightCabin

_COMMON = "id provider kind destination date currency basis".split()
_SCOPE = (
    "kind origin destination location date nights adults rooms currency basis refund cabin".split()
)
_FLIGHT = {"origin", "cabin", "minutes", "stops"}
_STAY = {"location", "rooms", "priced_rooms"}
ComparisonAxis = Literal["exact", "date", "nights"]


def compare_quotes_tool(
    quotes: list[dict[str, object]],
    *,
    reference: str,
    combine_with: str | None = None,
    vary: ComparisonAxis = "exact",
) -> Mapping[str, object]:
    return compare_quotes(quotes, reference=reference, combine_with=combine_with, vary=vary)


def _cost(q: dict) -> tuple[Decimal | None, list[str]]:
    stay = q.get("kind") == "stay"
    fields = (
        set(_COMMON)
        | (_STAY if stay else _FLIGHT)
        | {
            "nights",
            "adults",
            "priced_adults",
            "amount",
            "extra_fees",
            "taxes_included",
            "refund",
        }
    )
    if set(q) - fields or any(
        not isinstance(q.get(k), str) or not q[k].strip() or q[k] != q[k].strip()
        for k in _COMMON + (["location"] if stay else ["origin"])
    ):
        raise ValueError("Missing or unknown quote fields")
    date.fromisoformat(q["date"])
    if q["kind"] not in ("one_way", "package", "split", "stay") or q["basis"] not in (
        "group",
        "person",
    ):
        raise ValueError("Invalid kind or price basis")
    if not is_known_iata(q["destination"]) or (
        not stay and (not is_known_iata(q["origin"]) or q["origin"] == q["destination"])
    ):
        raise ValueError("Name distinct airports; stays require an explicit destination airport")
    if (
        q["currency"] not in ISO_4217_CODES
        or q["currency"] in ("XXX", "XTS")
        or q["provider"].casefold() == "skiplagged"
    ):
        raise ValueError("Use an ISO currency and keep Skiplagged separate")
    for key in ("adults", "nights", "rooms", "priced_adults", "priced_rooms", "minutes", "stops"):
        n = q.get(key)
        if n is None and key not in ("adults", "nights") and not (stay and key == "rooms"):
            continue
        if type(n) is not int or not int(key not in ("nights", "stops")) <= n <= 1_000_000:
            raise ValueError(f"Invalid {key}")
    if (q["nights"] == 0) != (q["kind"] == "one_way") and q["kind"] != "split":
        raise ValueError("Use zero nights for one-way and positive nights for packages or stays")
    for k in ("amount", "extra_fees"):
        value = q.get(k)
        if k == "extra_fees" and value is None:
            continue
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not 0 <= value <= 10**12
            or (k == "amount" and not value)
            or round(value, 6) != value
        ):
            raise ValueError(f"Invalid {k}")
    if q.get("taxes_included") is not None and type(q["taxes_included"]) is not bool:
        raise ValueError("taxes_included must be boolean or null")
    if q.get("refund") not in (None, "free", "non_refundable", "conditional"):
        raise ValueError("Invalid refund condition")
    if not stay and q.get("cabin") is not None and q["cabin"] not in get_args(FlightCabin):
        raise ValueError("Invalid cabin")
    missing = [k for k in ("adults", "rooms") if k in q and q[k] != q.get("priced_" + k)]
    if q.get("taxes_included") is not True:
        missing.append("taxes_included")
    if q.get("extra_fees") is None:
        missing.append("extra_fees")
    if missing:
        return None, missing
    return Decimal(str(q["amount"])) + Decimal(str(q["extra_fees"])), []


def compare_quotes(
    quotes: Sequence[Mapping[str, object]],
    *,
    reference: str,
    combine_with: str | None = None,
    vary: ComparisonAxis = "exact",
) -> dict:
    """Compare against a named row, optionally varying one time dimension for deltas."""
    if vary not in get_args(ComparisonAxis):
        raise ValueError("vary must be exact, date or nights")
    if not isinstance(quotes, (list, tuple)) or not 1 <= len(quotes) <= 256:
        raise ValueError("Pass 1–256 quotes")
    rows: dict[str, dict] = {}
    costs: dict[str, Decimal | None] = {}
    cells: list[dict] = []
    metrics: dict[str, tuple[Decimal, int, int]] = {}
    scopes: dict[str, tuple] = {}
    for q in quotes:
        if not isinstance(q, dict):
            raise ValueError("Expected quote objects")
        cost, missing = _cost(q)
        key = q["id"]
        if key in rows:
            raise ValueError("Quote IDs must be unique")
        rows[key], costs[key] = q, cost
        cell: dict = dict(
            quote=q,
            total=float(cost) if cost is not None else None,
            unverified=missing,
            delta=None,
            delta_pct=None,
            non_dominated=None,
        )
        if q["kind"] == "split":
            cell.update(split_ticket=True, connection_protected=False)
        cells.append(cell)
        if cost is None or q.get("refund") not in ("free", "non_refundable"):
            continue
        if q["kind"] != "stay" and not q.get("cabin"):
            continue
        scopes[key] = tuple(q.get(k) for k in _SCOPE)
        if q.get("minutes") is not None and q.get("stops") is not None:
            metrics[key] = cost, q["minutes"], q["stops"]
    if not isinstance(reference, str) or reference not in rows:
        raise ValueError("Unknown reference quote ID")
    base = costs[reference]
    for cell in cells:
        key = cell["quote"]["id"]
        amount = costs[key]
        if key not in scopes or amount is None:
            continue
        # Price deltas can show the cost of a different date or length, but
        # fewer nights never make a row dominate a longer stay.
        if (
            reference in scopes
            and base is not None
            and bool(rows[key]["nights"]) == bool(rows[reference]["nights"])
            and all(rows[key].get(k) == rows[reference].get(k) for k in _SCOPE if k != vary)
        ):
            diff = amount - base
            cell.update(delta=float(diff), delta_pct=float(round(diff * 100 / base, 4)))
        if key in metrics:
            # ponytail: pairwise frontier for at most 256 rows; sweep sorted costs beyond that.
            point = metrics[key]
            cell["non_dominated"] = not any(
                scopes[other] == scopes[key]
                and candidate != point
                and candidate[0] <= point[0]
                and candidate[1] <= point[1]
                and candidate[2] <= point[2]
                for other, candidate in metrics.items()
            )
    combined = None
    if combine_with is not None:
        if not isinstance(combine_with, str) or combine_with not in rows:
            raise ValueError("Unknown companion quote ID")
        a, b = rows[reference], rows[combine_with]
        other_cost = costs[combine_with]
        if (
            base is None
            or other_cost is None
            or {a["kind"], b["kind"]} != {"package", "stay"}
            or a["basis"] != "group"
            or b["basis"] != "group"
            or any(a[k] != b[k] for k in ("currency", "date", "nights", "adults", "destination"))
        ):
            raise ValueError("Need a tax- and fee-inclusive compatible package and stay")
        combined = dict(
            components=[reference, combine_with],
            total=float(base + other_cost),
            currency=a["currency"],
            basis="group",
            evidence="derived",
        )
    return stamp_local(
        dict(
            evidence="caller_supplied",
            reference=reference,
            vary=vary,
            cells=cells,
            combined=combined,
        )
    )
