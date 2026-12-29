"""Stdio MCP smoke: starts viajante-mcp, checks the result envelope end to end.

Run it in an environment that has viajante and an `mcp` SDK installed. CI runs it
on the minimum supported SDK. Give a command after the script name to smoke another
launcher: `mcp-smoke.py docker run -i --rm viajante`. Offline. Calls only local tools.
Exits 1 with the failed check on stderr.
"""

import asyncio
import json
import shutil
import sys
from importlib.metadata import version
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

EXPECTED = {
    "combine_flights",
    "compare_awards",
    "find_meetup",
    "get_flight_details",
    "get_guide",
    "get_hotel_details",
    "get_runtime_info",
    "get_travel_memory",
    "lookup_airports",
    "lookup_transfers",
    "manage_profile",
    "plan_stay_blocks",
    "price_history",
    "recheck_offer",
    "search_dates",
    "search_deals",
    "search_explore",
    "search_flex",
    "search_flights",
    "search_hidden_city",
    "search_hotel_rooms",
    "search_hotels",
    "search_matrix",
    "search_split_tickets",
    "search_trip",
    "split_stay_costs",
    "validate_itinerary",
    "verify_answer",
    "watch_price",
}

ENVELOPE = {
    "status",
    "completeness",
    "empty_reason",
    "empty_note",
    "completeness_note",
    "error_code",
    "retry_after",
    "retry_after_seconds",
    "observed_at",
    "observed_at_basis",
}


def server_command() -> str:
    beside = Path(sys.executable).with_name("viajante-mcp")
    return str(beside) if beside.exists() else shutil.which("viajante-mcp") or str(beside)


def server_parameters() -> StdioServerParameters:
    """The installed viajante-mcp, or the command given on the line (a container, say)."""
    if sys.argv[1:]:
        return StdioServerParameters(command=sys.argv[1], args=sys.argv[2:])
    return StdioServerParameters(command=server_command())


def check(condition: bool, message: str) -> None:
    if not condition:
        print(f"mcp smoke failed: {message}", file=sys.stderr)
        raise SystemExit(1)


async def main() -> None:
    async with stdio_client(server_parameters()) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            names = {t.name for t in tools}
            check(names == EXPECTED and len(tools) == len(EXPECTED), f"tool list: {sorted(names)}")
            for tool in tools:
                name, hints = tool.name, tool.annotations
                check(tool.title and hints, f"{name} lacks title or annotations")
                writes = name in {"watch_price", "search_deals", "manage_profile"}
                check(hints.read_only_hint is not writes, f"{name} read-only hint")
                check(hints.idempotent_hint is not writes, f"{name} idempotent hint")
                check(hints.destructive_hint is False, f"{name} destructive hint")
                network = name.startswith("search_") or name in {
                    "recheck_offer",
                    "watch_price",
                    "get_hotel_details",
                }
                check(hints.open_world_hint == network, f"{name} open-world hint")
            resource = await session.read_resource("viajante://guide")
            check("Rate limits" in resource.contents[0].text, "guide missing rate limits")
            hotel = next(t for t in tools if t.name == "search_hotels")
            check("max_distance_km" in hotel.input_schema["properties"], "no hotel radius")
            bare = {tool.name for tool in tools if tool.output_schema is None}
            check(bare == {"lookup_airports"}, f"tools without an output schema: {sorted(bare)}")
            for tool in tools:
                if tool.output_schema is not None:
                    missing = ENVELOPE - set(tool.output_schema["properties"])
                    check(not missing, f"{tool.name} schema lacks {sorted(missing)}")
            result = await session.call_tool("get_runtime_info", {})
            check(not result.is_error, f"get_runtime_info errored: {result}")
            structured = result.structured_content
            check(bool(structured), "get_runtime_info returned no structuredContent")
            runtime = json.loads(result.content[0].text)
            if not sys.argv[1:]:
                check(runtime["viajante_version"] == version("viajante"), "wrong server version")
            check(runtime["hotel_schema_version"] == 2, "wrong hotel schema")
            missing = ENVELOPE - set(structured)
            check(not missing, f"structuredContent lacks {sorted(missing)}")
            check(structured["status"] == "ok", f"status {structured['status']!r}")
            check(structured["completeness"] == "complete", f"completeness {structured!r}")
            guide_schema = next(t.output_schema for t in tools if t.name == "get_guide")
            check(
                guide_schema["properties"].get("guide", {}).get("type") == "string",
                "get_guide schema does not declare the guide string",
            )
            check("guide" in guide_schema["required"], "get_guide schema does not require guide")
            guide = await session.call_tool("get_guide", {})
            check(not guide.is_error, f"get_guide errored: {guide}")
            structured = guide.structured_content or {}
            check("guide" in structured, "get_guide returned no guide")
            check(not ENVELOPE - set(structured), "get_guide lacks the envelope")
            choices = await session.call_tool("get_guide", {"topic": "choose"})
            index = (choices.structured_content or {}).get("guide", "")
            check(all(f"- {t.name} — " in index for t in tools), "missing tool in the index")
            help_page = await session.call_tool("get_guide", {"topic": "search_dates"})
            page = help_page.structured_content or {}
            check(
                set(page.get("argument_template", {})) == {"route", "start", "end"},
                "bad calendar template",
            )
            check(
                "search_flex" in page.get("alternatives", {}), "missing flexible date alternative"
            )
            bad = await session.call_tool("get_runtime_info", {"verbos": True})
            check(bad.is_error, "an undeclared argument was accepted")
            text = bad.content[0].text
            prefix = "Error executing tool get_runtime_info: "
            check(text.startswith(prefix + "{"), f"unexpected error text {text!r}")
            body = json.loads(text[len(prefix) :])["error"]
            check(body["code"] == "invalid_parameter", f"error body {body!r}")
            check(body["field"] == "verbos", f"error field {body!r}")
    print("mcp smoke ok")


asyncio.run(main())
