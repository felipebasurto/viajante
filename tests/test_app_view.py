"""The results MCP App: search_flights and search_hotels point at the view, the view is
served, and the view page keeps the evidence rules. Offline.

The SDK is imported in a subprocess so this module never leaves `mcp` loaded for the other
tests, which check that the SDK stays unimported until they need it.
"""

from __future__ import annotations

import _isolate  # noqa: F401
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "src" / "viajante" / "app.html"
VIEW_TOOLS = ("search_flights", "search_hotels")

_PROBE = """
import asyncio, json
from viajante.mcp_server import APP_MIME_TYPE, APP_URI, build_server
server = build_server()
tools = asyncio.run(server.list_tools())
resources = asyncio.run(server.list_resources())
read = list(asyncio.run(server.read_resource(APP_URI)))
print(json.dumps({
    "resource_meta": read[0].meta,
    "uri": APP_URI,
    "mime": APP_MIME_TYPE,
    "tools": {t.name: (t.meta or {}) for t in tools},
    "resources": [{"uri": str(r.uri), "mime": r.mime_type} for r in resources],
}))
"""


def _probe() -> dict:
    done = subprocess.run(
        [sys.executable, "-c", _PROBE],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout.strip().splitlines()[-1])


class AppViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.probe = _probe()
        cls.html = HTML_PATH.read_text(encoding="utf-8")

    def test_flights_and_hotels_point_at_the_view(self) -> None:
        for name in VIEW_TOOLS:
            meta = self.probe["tools"][name]
            self.assertEqual(meta.get("ui", {}).get("resourceUri"), self.probe["uri"], name)
            # Claude defers MCP tools behind tool search, and a deferred tool renders no view.
            self.assertIs(meta.get("anthropic/alwaysLoad"), True, name)

    def test_other_tools_do_not_claim_the_view(self) -> None:
        for name, meta in self.probe["tools"].items():
            if name not in VIEW_TOOLS:
                self.assertNotIn("ui", meta, name)
                self.assertNotIn("anthropic/alwaysLoad", meta, name)

    def test_hotel_cards_state_only_owned_evidence(self) -> None:
        html = self.html
        # Hotel rows are recognised by their total-stay price basis, never by a guess.
        self.assertIn('price_basis === "total_stay"', html)
        # Free cancellation only from the card's own evidence; a silent card is not confirmed.
        self.assertIn('cancellation_evidence === "free"', html)
        self.assertIn('"Check cancellation"', html)
        # Ratings keep the provider's scale: Google 0-5, Booking 0-10.
        self.assertIn('"google-hotels": { name: "Google Hotels", scale: 5 }', html)
        self.assertIn('"booking.com": { name: "Booking.com", scale: 10 }', html)
        self.assertNotIn("per night", html.casefold())

    def test_the_view_is_served_as_an_mcp_app(self) -> None:
        match = [r for r in self.probe["resources"] if r["uri"] == self.probe["uri"]]
        self.assertEqual(len(match), 1)
        self.assertEqual(match[0]["mime"], "text/html;profile=mcp-app")
        self.assertTrue(self.probe["uri"].startswith("ui://"))

    def test_the_view_loads_only_airline_logos_and_hotel_photos(self) -> None:
        html = self.html
        self.assertNotIn("<link", html)
        self.assertNotIn("<iframe", html)
        self.assertIsNone(re.search(r'(?:src|href)="https?://', html))
        self.assertNotIn("fetch(", html)
        self.assertNotIn("XMLHttpRequest", html)
        images = ["https://www.gstatic.com", "https://lh3.googleusercontent.com"]
        self.assertEqual(set(re.findall(r"https://[a-z0-9.-]+", html)), set(images))
        self.assertIn("https://www.gstatic.com/flights/airline_logos/", html)
        # A photo URL from any other host is dropped before it becomes an <img>.
        self.assertIn("indexOf(PHOTO_BASE) === 0", html)
        csp = self.probe["resource_meta"]["ui"]["csp"]
        self.assertEqual(csp, {"resourceDomains": images})

    def test_the_view_speaks_the_mcp_apps_handshake(self) -> None:
        html = self.html
        self.assertIn('method: "ui/initialize"', html)
        self.assertIn('"ui/notifications/initialized"', html)
        self.assertIn('"ui/notifications/tool-result"', html)
        self.assertIn("event.source !== window.parent", html)
        # Without size-changed the host keeps the iframe at its small default height.
        self.assertIn('"ui/notifications/size-changed"', html)
        self.assertIn('"ui/open-link"', html)

    @unittest.skipUnless(shutil.which("node"), "Node is not installed")
    def test_comparison_resolves_offers_and_shows_signed_differences(self) -> None:
        # Deliver an MCP result to the shipped script without a browser or external resources.
        harness = r"""
const assert = require("node:assert/strict");
class Element {
  constructor(tag) {
    this.tag = tag; this.children = []; this.style = {setProperty(){}}; this.dataset = {};
  }
  appendChild(child) { this.children.push(child); return child; }
  get firstChild() { return this.children[0]; }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, fn) { this[name] = fn; }
  createTHead() { return this.appendChild(new Element("thead")); }
  createTBody() { return this.appendChild(new Element("tbody")); }
  insertRow() { return this.appendChild(new Element("tr")); }
  insertCell() { return this.appendChild(new Element("td")); }
  all() { return [this, ...this.children.flatMap(n => n.all())]; }
}
const queries = new Element("section");
const document = {createElement: tag => new Element(tag),
  getElementById: id => id === "queries" ? queries : new Element(id)};
const window = {parent: {postMessage(){}}, addEventListener: Element.prototype.addEventListener};
class ResizeObserver { observe(){} }
"""
        probe = r"""
const row = {query: {trip: "rt", google_flights_url: "https://example.test/trip"},
  page_errors: [{code: "cards_unparsed", message: "2 of 3 itinerary cards parsed."}],
  offers: [{airline: "First", flight_numbers: ["AB1", "AB2"], stay_minutes: 2240,
    legs: [{departure: "17:15"}, {departure: "07:55"}], evidence: {evidence_id: "one"}}],
  pareto: {truncated: true, frontier_size: 4, excluded_count: 1, entries: [
    {price: 50, duration_minutes: 150, stops_count: 1, stay_minutes: 2240, evidence_id: "one"},
    {price: 55.25, duration_minutes: 165, stops_count: 0, offer: {airline: "Second"},
      price_delta: 5.25, minutes_saved: -15, stops_delta: -1},
    {price: 70, duration_minutes: 90, stops_count: 1, evidence_id: "unknown",
      price_delta: 20, minutes_saved: 60, stops_delta: 0}
  ]}};
window.message({source: window.parent, data: {jsonrpc: "2.0",
  method: "ui/notifications/tool-result",
  params: {structuredContent: {currency: "EUR", queries: [row]}}}});
const table = queries.all().find(n => n.tag === "table");
const partial = queries.all().find(n => n.tag === "details");
assert.deepEqual(partial.children.map(n => n.textContent), ["Partial", row.page_errors[0].message]);
const texts = table.all().map(n => n.textContent);
for (const text of ["AB1 AB2", "Second", "Max stops", "Fare · EUR", "37h 20m stay",
                    "3 of 4 trade-offs · 1 not compared", "+5.25", "+15m", "−1", "−1h"])
  assert.ok(texts.includes(text), text);
const buttons = table.all().filter(n => n.tag === "button");
assert.equal(buttons.length, 2);
for (const button of buttons) {
  assert.equal(button["aria-expanded"], "false");
  button.click();
  assert.equal(button["aria-expanded"], "true");
  button.click();
  assert.equal(button["aria-expanded"], "false");
}
assert.deepEqual(table.all().filter(n => n.className === "airline").map(n => n.textContent),
                 ["First", "Second"]);
assert.ok(table.all().some(n => n.href === row.query.google_flights_url));
assert.ok(table.all().some(n => n.textContent === "At destination"));
assert.ok(table.all().some(n => n.textContent === "37h 20m"));
row.pareto.criteria = ["price", "stay_minutes", "stops_count"];
row.pareto.entries = [row.pareto.entries[0],
  {...row.pareto.entries[1], stay_minutes: 2670, stay_minutes_delta: 430}];
window.message({source: window.parent, data: {jsonrpc: "2.0",
  method: "ui/notifications/tool-result",
  params: {structuredContent: {currency: "EUR", queries: [row]}}}});
const byStay = queries.all().filter(n => n.tag === "table").pop().all().map(n => n.textContent);
for (const text of ["Stay", "44h 30m", "+7h 10m"]) assert.ok(byStay.includes(text), text);
const hotel = {selection_id: "sel_1", title: "Casa", total_price: 130};
const media = {sel_1: {link: "https://example.test/casa", photos: ["https://lh3.googleusercontent.com/casa"]}};
window.message({source: window.parent, data: {jsonrpc: "2.0",
  method: "ui/notifications/tool-result",
  params: {_meta: {"viajante/hotelMedia": media}, structuredContent: {compact: true,
    price_basis: "total_stay", currency: "EUR", queries: [{query: {}, offers: [hotel]}]}}}});
assert.ok(queries.all().some(n => n.href === media.sel_1.link));
assert.ok(queries.all().some(n => n.src && n.src.startsWith(media.sel_1.photos[0])));
assert.equal(hotel.link, undefined);
const fail = text => {
  window.message({source: window.parent, data: {jsonrpc: "2.0",
    method: "ui/notifications/tool-result",
    params: {isError: true, content: [{type: "text", text}]}}});
  return queries.children[queries.children.length - 1].textContent;
};
assert.equal(fail('Error executing tool search_flights: ' +
  JSON.stringify({error: {code: "invalid_parameter", field: null, message: "Bad route"}})),
  "Bad route");
assert.equal(fail("Host gave up"), "Host gave up");
"""
        script = self.html.split("<script>", 1)[1].split("</script>", 1)[0]
        subprocess.run(["node"], input=harness + script + probe, text=True, check=True)

    def test_the_view_keeps_the_design_stance(self) -> None:
        # No recommendation prose and no "none found" wording outside provider_empty.
        html = self.html.casefold()
        for banned in ("cheapest", "recommend", "best deal", "skip", "no flights found"):
            # Whole words: the provider name Skiplagged is not advice.
            self.assertIsNone(re.search(rf"\b{banned}\b", html), banned)
        self.assertIn('provider_empty: "', html)
        self.assertIn("filtered_out", html)
        self.assertIn("not_loaded", html)


if __name__ == "__main__":
    unittest.main()
