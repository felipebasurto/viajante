"""Budgeted research over the same durable, paced cells as search_batch."""

from __future__ import annotations

import json
import sqlite3
import time
from decimal import Decimal
from typing import Mapping

from viajante.batch import _Grid, _wave
from viajante.control import controlled
from viajante.mcp_handlers import _with_search_lock


class _Schedule:
    def __init__(self, grid: _Grid, cap: int):
        self.grid = grid
        self.remaining = cap
        self.params: list[dict] = []
        self.indices: list[int] = []
        self.prices: dict[int, list[dict]] = {}
        self.revalidation: dict | None = None

    def restore(self, db: sqlite3.Connection, start: int) -> None:
        db.execute(
            "CREATE TABLE IF NOT EXISTS agenda(id INTEGER PRIMARY KEY, idx INTEGER UNIQUE, attempts INTEGER)"
        )
        for i, idx, attempts, expires, data in db.execute(
            "SELECT id,idx,attempts,expires,data FROM agenda JOIN cells USING(id) ORDER BY id"
        ):
            if i != len(self.params) or not 0 <= idx < self.grid.valid:
                raise RuntimeError("Invalid research checkpoint")
            self.remaining -= attempts
            self.indices.append(idx)
            self.params.append(self.grid.cell(idx))
            if expires and data:
                self.observe(i, json.loads(data), expires)
        if start != len(self.params) or self.remaining < 0:
            raise RuntimeError("Incomplete research checkpoint")

    def fresh(self) -> list[dict]:
        now = time.time()
        return sorted(
            (p for offers in self.prices.values() for p in offers if p["expires"] > now),
            key=lambda p: p["price"],
        )

    def pick(self, i: int) -> dict:
        if i < len(self.params):
            return self.params[i]
        width = self.grid.width
        routes = self.grid.ends[-1]
        seen = set(self.indices)
        # Seed every route, then interleave breadth with price-led adjacent dates.
        if i >= routes and (i - routes) % 3 != 2:
            ranked = dict.fromkeys(self.indices[p["cell"]] for p in self.fresh())
            for idx in ranked:
                for neighbor in (idx + 1, idx - 1):
                    if neighbor // width == idx // width and neighbor not in seen:
                        self.next_index = neighbor
                        return self.grid.cell(neighbor)
        for n in range(self.grid.valid):
            idx = (n % routes) * width + n // routes
            if idx not in seen:
                self.next_index = idx
                return self.grid.cell(idx)
        raise RuntimeError("Research grid exhausted")

    def reserve(self, db: sqlite3.Connection, i: int, params: dict, *, sent: bool) -> None:
        if i == len(self.params):
            db.execute("INSERT INTO agenda VALUES(?,?,?)", (i, self.next_index, int(sent)))
            self.indices.append(self.next_index)
            self.params.append(params)
        else:
            db.execute("UPDATE agenda SET attempts=attempts+1 WHERE id=?", (i,))
            self.revalidation = dict(cell=i, matched=[])
        self.remaining -= int(sent)

    def observe(self, i: int, result: dict, expires: float | None) -> None:
        previous = self.prices.pop(i, [])
        currency = self.params[i]["currency"]
        if not expires or result.get("currency") != currency or result["status"] != "ok":
            return
        query = result["queries"][0]
        # A return is always scope-bound. Keep its owned package, not failed pages.
        if result["completeness"] != "complete" and not (
            self.params[i]["trip"] == "rt"
            and query.get("scope_bound")
            and not query.get("page_errors")
            and not result.get("error_code")
        ):
            return
        current = []
        for j, offer in enumerate(query["offers"]):
            price = offer.get("price")
            if type(price) not in (int, float) or not 0 < price < float("inf"):
                continue
            identity = (offer.get("evidence") or {}).get("journey_id")
            current.append(
                dict(
                    cell=i,
                    offer=j,
                    price=price,
                    currency=currency,
                    journey_id=identity,
                    expires=expires,
                    route=self.params[i]["routes"][0],
                )
            )
            if identity and self.revalidation is not None:
                for p in previous:
                    if p["journey_id"] == identity:
                        self.revalidation["matched"].append(
                            dict(
                                journey_id=identity,
                                previous=p["price"],
                                price=price,
                                currency=currency,
                                delta=float(Decimal(str(price)) - Decimal(str(p["price"]))),
                            )
                        )
        self.prices[i] = current

    def finish(self, page: dict, limit: int) -> None:
        page.update(
            remaining_budget=self.remaining,
            finalists=self.fresh()[:limit],
            revalidation=self.revalidation,
        )
        for cell in page["cells"]:
            cell["grid_index"] = self.indices[cell["index"]]


@controlled
def research_optimizer(
    research: Mapping[str, object],
    *,
    batch_id: str | None = None,
    budget: int = 0,
    cursor: int = 0,
    limit: int = 5,
    full: bool = False,
    recheck: int | None = None,
    deadline_seconds: float | None = None,
) -> dict:
    """Plan, read or advance a flight grid. Rechecking a cell also spends one query."""
    if not isinstance(research, dict):
        raise ValueError("research must be an object")
    spec = dict(research)
    cap = spec.pop("max_queries", 100)
    if (
        type(cap) is not int
        or not 1 <= cap <= 100
        or type(budget) is not int
        or not 0 <= budget <= 100
    ):
        raise ValueError("Use max_queries 1–100 and budget 0–100")
    if (
        type(cursor) is not int
        or cursor < 0
        or type(limit) is not int
        or not 1 <= limit <= 31
        or type(full) is not bool
    ):
        raise ValueError("Use a nonnegative cursor, limit 1–31 and boolean full")
    if recheck is not None and (type(recheck) is not int or recheck < 0 or budget != 1):
        raise ValueError("Recheck a single cell with budget=1")
    grid = _Grid(spec, saved=batch_id is not None)
    if grid.hotel or len(grid.origins) != 1 or len(grid.parties) != 1 or len(grid.nights) != 1:
        raise ValueError("Use one flight origin, party and trip length")
    grid.schedule = _Schedule(grid, cap)
    plan = grid.plan({"optimizer_v1": research})
    plan.update(max_queries=cap, remaining_budget=cap, priced_only=False)
    plan["requests"] = dict(unit="search_pages", min=0, max=cap * (18 if grid.nights[0] else 2))
    if batch_id is None and not (budget or cursor or full):
        return plan
    if batch_id != plan["batch_id"]:
        raise ValueError("Pass the batch_id for this exact plan")
    return _with_search_lock(lambda: _wave(grid, plan, budget, cursor, limit, full, recheck))
