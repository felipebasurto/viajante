# Flight search research and five changes to Viajante

Reviewed 29 December 2026. The test case was a group leaving different
cities, flexible on the airport, date and length of stay. An agent should
be able to count combinations, price a chosen subset and trace every
quoted amount to one returned offer. [Usage examples](usage.md#airport-radius-and-flight-matrix)
and [implementation details](architecture.md#flight-matrix-and-local-joins)
cover the resulting interfaces.

## 1. Count before shopping

[ITA Matrix](https://support.google.com/faqs/answer/2736592?hl=en-AU)
allows a departure window and a range of stays. [KAYAK](https://www.kayak.com/c/help/pricing/find-cheap-flights-flexible-dates.62048.faq)
also treats date flexibility as a search input. The open-source tools
[airflair](https://github.com/haath/airflair),
[flt](https://github.com/doublej/flt) and
[fli](https://github.com/punitarani/fli) illustrate three useful choices
for agents. Name many airports explicitly, separate comparison from
inspection and make the same operation available from a shell and MCP.
[gfli](https://github.com/davefmurray/gfli-google-flights) provides another
example of separating connection preferences from calendar exploration.

Viajante already had single-route calendars and adaptive one-way sampling.
The missing operation was to count a precise cross product including
**packaged** returns, remove duplicates and same-metro pairs and let the
caller decide how much to shop. `matrix` and `search_matrix` now do that.
The weekday filters apply to the departure date of each direction.
Same-day returns remain outside the positive stay-length model.

The [MCP pagination specification](https://modelcontextprotocol.io/specification/2026-07-28/server/utilities/pagination)
uses opaque cursors for listing operations. Viajante borrows that interaction
for tool arguments. `cursor` and `next_cursor` are fields of this tool.
The budget counts logical trips. It cannot predict HTTP request volume
because a package may require several return boards and searches can retry.
The cursor keeps positions and deferred cells. Only the result holds prices.

## 2. Resolve a geographic catchment

[OurAirports](https://ourairports.com/data/) publishes public-domain data
with an explicit [scheduled service field](https://ourairports.com/help/data-dictionary.html).
[airportsdata](https://github.com/mborsetti/airportsdata) supplies the
installed airport catalogue and IANA zones. [OpenFlights](https://openflights.org/data.php)
documents that its route updates stopped in June 2014. That route table
cannot support a filter for current flights.

An offline join on unique IATA, ICAO and country keeps the result auditable.
The 2026-12-28 snapshot matched 7,087 of 7,884 local codes with airportsdata
20260905. Of those, 3,677 had scheduled service and 3,410 did not. The 797
unmatched codes stay unknown. A named radius can cross a national border
and never implies a ground transfer time.

A coordinate cross-check found 133 matched points over 5 km apart, 51 with
scheduled service. For example, the original point for BRU was about 42 km
from the [Belgian aeronautical publication's airport reference point](https://ops.skeyes.be/html/belgocontrol_static/eaip/eAIP_Main/pdf/EB_AD_2_EBBR_en.pdf#page=1).
The source value looked like degrees, minutes and seconds read as decimal
degrees. The index prefers the OurAirports point for those discrepancies
only while the original airport key and coordinates still match. The
threshold targets location differences large enough to move an airport
across a city search boundary while leaving small reference-point differences
alone. Only the Brussels example was checked against an aeronautical
publication. The remaining substitutions are a source preference.

## 3. Synchronize arrivals instead of connecting tickets

[PanFlights](https://panflights.com/post/find-flights-from-different-cities-to-a-common-meetup-destination/)
compares destinations for groups from multiple origins. [Meet.flights](https://meet.flights/)
lets travellers restrict arrivals to one airport and limit waiting time.
The open-source [multi-city-flight-finder](https://github.com/kakn/multi-city-flight-finder)
also illustrates grouping by destination and synchronizing arrivals.

A single traveller's connections and several groups arriving independently
have different constraints. `find_meetup` works on stored flight results.
It uses one party per origin and checks all groups against the same
destination airport, currency and UTC window. Round trips add an optional
minimum overlap. A party whose cell fell outside a budget remains required.
The local algorithm sweeps arrival times, so six groups with 100 offers
each need only 600 input offers. A small exhaustive reference checks the
minimum sum and arrival gap. The large fixture has a trillion possible
tuples and does not enumerate them.

## 4. Keep a short result inspectable

[Skyroute MCP](https://github.com/J-Lenz/skyroute-mcp) exposes a dedicated
flight detail operation. [Duffel's search formats](https://duffel.com/docs/guides/choosing-your-search-response-format)
separate itinerary groups from flat offers. Its [offer retrieval API](https://duffel.com/docs/api/offers/get-offer-by-id)
illustrates why offer identifiers and price freshness matter. The local
[flights-mcp](https://github.com/ricardo-perello/flights-mcp) documents
which facts public pages can leave unresolved. [OpenTripPlanner](https://docs.opentripplanner.org/en/latest/RouteRequest/)
models the journeys into and out of a transport network separately.

Viajante already retained full evidence when sending a compact response.
`get_flight_details` reopens that evidence and calculates elapsed time on
a UTC timeline. Ground time is a caller-provided scenario. Original timestamps
and airport changes stay visible. A new search for a current fare still
requires `recheck_offer`. No routing engine or additional flight API runs.

## 5. Check the right offer

[FActScore](https://aclanthology.org/2023.emnlp-main.741/) and
[SAFE](https://deepmind.google/research/publications/85420/) evaluate
individual claims. The relevant failure here is narrower. A draft can
pair one offer's route with another offer's price and still contain facts
found somewhere in the search.

`verify_answer` accepts an optional `evidence_id`. It checks recognized
tokens and ordered pairs against one saved flight and requires an exact
amount and currency. No model or external fact-checking service receives
the draft. `checked_kinds` describes the limits of the check. Unsupported
prose can still be present, and a draft with no recognizable facts fails.
The earlier process-wide check remains available for multi-offer drafts.

## Other providers considered

- [Skyscanner indicative prices](https://developers.skyscanner.net/docs/flights-indicative-prices/overview)
  can be cached for up to four days. Its [live refresh](https://developers.skyscanner.net/docs/flights-live-prices/refresh-prices)
  and [API credentials](https://developers.skyscanner.net/docs/getting-started/authentication)
  are separate concerns. An indicative price cannot fill a live matrix cell.
- [Duffel MCP](https://github.com/bokangsibolla/duffel-mcp) and the
  [Duffel test environment](https://duffel.com/docs/api/overview/test-mode/test-card-numbers)
  illustrate account-backed testing. A test token would yield no evidence
  of bookable inventory for this run.
- [seats-MCP](https://github.com/baeleb/seats-MCP) targets partner award
  inventory. Cash and award availability require separate evidence and
  should never share a cash-price comparison.

These projects informed the interfaces. OurAirports is the new data input.
No new live fare provider was enabled. No account was created, private
endpoints called or credentials requested.

## Reproduce the checks

From the checkout run the following offline tests after syncing dependencies.

```bash
uv run --locked python scripts/bench_matrix.py --repeat 9
PYTHONPATH=tests uv run --locked python -m unittest test_matrix test_matrix_scale test_matrix_cli test_airport_radius test_meetup test_flight_details test_bound_claims test_mcp_matrix
```

Before the [route indexing change](performance.md#local-footprint-and-startup-2026-12-29),
on a local arm64 Mac with Python 3.13.7, the warm median of nine plans
was 0.077 ms for 10 origins × 20 destinations × 31 dates × 3 stays
and 1.855 ms for 100 × 200 × 31 × 3. Separate allocation traces peaked at
36,910 and 1,331,102 bytes. Both plans yielded five preview rows and zero
calls to the flight search. The second plan covers 1,860,000 possibilities,
100 times the reference count. These figures measure planning only.
They exclude process startup, cold catalogue loading and network access.

The replay fixture reduced 180 input combinations to 54 after 108 duplicates
and 18 invalid route cells. It deferred three indices, resumed with smaller
budgets and emitted the same 54 cells in reference order over ten pages.
All 54 simulated sends were distinct. Another test inserts a blocked cell
between two completed cells. Tests also cover cancellation and a mismatched
cursor before a provider call. Two additional negative controls invert
the returned query order and quote an airport and date found only in the
unsearched axes. Both fail closed.

A separate live stdio smoke test used two one-way searches into LHR and
a single one-way matrix cell. Five offers per origin produced a feasible
pair 100 minutes apart under a 180-minute bound. Reopening its first part
yielded 135 flight minutes and 230 minutes with 60 and 35 caller-supplied
ground minutes. The exact fare passed. Changing it by one euro failed.
One of eight matrix cells was priced and seven remained pending. These
observations verify the interfaces at test time and provide no current fare.
