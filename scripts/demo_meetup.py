"""Match arrivals at Heathrow over MCP. Runs two live, one-way flight searches.

From the checkout run `uv run --locked python scripts/demo_meetup.py`.
Optionally pass a departure date as YYYY-MM-DD. The default is eight weeks out.
"""

import argparse
import asyncio
import os
import sys
from datetime import date, timedelta
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def demo(session: ClientSession, day: date) -> None:
    async def call(tool: str, **args) -> dict:
        reply = await session.call_tool(tool, args)
        if reply.is_error or not reply.structured_content:
            raise RuntimeError(f"{tool} failed. Check the installed Viajante version.")
        data = reply.structured_content
        if data["status"] != "ok" or data["completeness"] != "complete" or data["empty_reason"]:
            fields = ("status", "completeness", "empty_reason", "error_code", "retry_after_seconds")
            state = "  ".join(f"{key}={data[key]}" for key in fields if data.get(key) is not None)
            raise RuntimeError(f"{tool}  {state}")
        return data

    runtime = await call("get_runtime_info")
    print(f"Viajante {runtime['viajante_version']}  {day}  Nonstop to LHR")
    tools = {tool.name for tool in (await session.list_tools()).tools}
    if not {"search_flights", "find_meetup", "get_flight_details", "verify_answer"} <= tools:
        raise RuntimeError("The demo requires Viajante 1.10.0 or later.")

    # Keep one stdio session open. Result IDs and evidence IDs belong to this process.
    ids = []
    for origin in ("MAD", "BCN"):
        result = await call(
            "search_flights",
            routes=[f"{origin}-LHR:{day}"],
            max_stops=0,
            currency="EUR",
            top=10,
            compact=True,
            incremental=True,
        )
        ids.append(result["result_id"])
        print(f"{origin}-LHR  {len(result['queries'][0]['offers'])} offers")

    # From here on, only the saved offers are used.
    for limit in (180, 60, 30, 15):
        joined = await call("find_meetup", result_ids=ids, max_arrival_gap_minutes=limit)
        if not joined["meetups"]:
            print(f"No pair within {limit} minutes among the returned offers.")
            break
        pair = joined["meetups"][0]
        currency = joined["currency"]
        print(
            f"\nLimit {limit} min  Arrival gap {pair['arrival_gap_minutes']} min  "
            f"Total {pair['total']:.2f} {currency}"
        )
        for part in pair["parts"]:
            key = part["evidence_id"]
            details = await call("get_flight_details", evidence_id=key)
            leg = details["timeline"][0]
            route = f"{leg['origin']}-{leg['destination']}"
            claim = f"{route} {part['price']:.2f} {currency}"
            check = await call("verify_answer", evidence_id=key, answer=claim)
            if not check["ok"] or not {"route", "amount", "currency"} <= set(
                check["checked_kinds"]
            ):
                raise RuntimeError("The saved offer did not verify every claim.")
            print(f"  {leg['departure_utc']} to {leg['arrival_utc']}  Checked  {claim}")


async def main(day: date) -> int:
    # Preserve the caller's cooldown and pacing settings. Never opt into price history.
    keys = ("VIAJANTE_STATE_DIR", "XDG_STATE_HOME", "VIAJANTE_SWEEP_MODE")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env["VIAJANTE_PRICE_HISTORY"] = "0"
    server = Path(sys.executable).with_name(
        "viajante-mcp.exe" if os.name == "nt" else "viajante-mcp"
    )
    async with stdio_client(StdioServerParameters(command=str(server), env=env)) as streams:
        async with ClientSession(*streams) as session:
            await session.initialize()
            try:
                await demo(session, day)
            except RuntimeError as exc:
                print(exc, file=sys.stderr)
                return 1
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "date", nargs="?", type=date.fromisoformat, default=date.today() + timedelta(weeks=8)
    )
    args = parser.parse_args()
    if args.date <= date.today():
        parser.error("Choose a future departure date.")
    raise SystemExit(asyncio.run(main(args.date)))
