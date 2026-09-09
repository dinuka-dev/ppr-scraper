# PPR Scraper

Standalone FastAPI boundary for PPR property-source integrations. It provides
process liveness, configuration/application seams, a Python mirror of PPR's
version-1 canonical ingestion contract, a static source registry, persistent
source operational status, an authenticated full-run trigger, and fetch-only
listing inspection at the source boundary. It can also reserve and run every
eligible coded source sequentially. The service owns one disabled-by-default
UK-local daily schedule that authenticated clients can inspect and enable. A
scheduler loop in the service process evaluates that schedule approximately
once per minute. Completed Rightmove, LSH, Allsop, Savills, and Vail Williams results are
adapted to the canonical contract and submitted to PPR. Vail Williams is the
fifth integrated source.

## Requirements

- Python 3.12+
- [uv](https://docs.astral.sh/uv/)

## Development

Install all application and development dependencies:

```bash
uv sync
```

Create a local environment file and supply non-placeholder values:

```bash
cp .env.example .env
```

Start one development server process:

```bash
uv run uvicorn ppr_scraper.app:create_app --factory --host 127.0.0.1 --port 8000
```

Exercise public liveness:

```bash
curl http://127.0.0.1:8000/health
# {"status":"ok"}
```

Inspect one canonical Rightmove listing by stable listing ID:

```bash
curl \
  -H "Authorization: Bearer $SCRAPER_API_TOKEN" \
  http://127.0.0.1:8000/v1/scrapers/rightmove/listings/123456
```

This operation remains available while Rightmove is disabled. It returns `409`
while a full Rightmove run is reserved or active, `404` for a missing or invalid
listing ID, and `502` for a temporary Rightmove access or interpretation
failure. Inspection is fetch-only: it does not submit to PPR or change current
or last-full-run source status. Numeric Rightmove listing IDs are accepted;
listing URLs are not.

Start one known, enabled, idle coded scraper with its existing fixed
configuration:

```bash
curl -X POST \
  -H "Authorization: Bearer $SCRAPER_API_TOKEN" \
  http://127.0.0.1:8000/v1/scrapers/{source}/run
```

Replace `{source}` with a slug returned by `GET /v1/scrapers`: `rightmove`,
`lsh`, `allsop`, `savills`, or `vailwilliams`. These are the valid slugs for
source status, fetch-only listing inspection, per-source Run, run-all, and
daily scheduling.
An eligible run is atomically reserved and returns `202`
with the source slug, timezone-aware start time, and unique source-prefixed
batch reference before source work executes in process. Unknown coded-source
paths return `404`; disabled or already-running sources return `409`, and
neither response schedules work.

`POST /v1/scrapers/rightmove/run` remains the documented Rightmove compatibility
operation. It delegates to the same generic claim-and-start behavior and uses
Rightmove's existing fixed search configuration; it accepts no per-run fields.

A successful source result is wrapped in one version-1 canonical batch and
submitted to `PPR_INGESTION_URL` with `PPR_INGESTION_TOKEN`. The source becomes
successful only after PPR returns a 2xx JSON acknowledgement with
`status: "accepted"`, the matching batch reference, a positive property-batch
ID, a replay marker, and the counts required for that acknowledgement shape.
This accepted and staged snapshot is the scrape completion boundary;
normalization, geocoding, property-browser visibility, and matching eligibility
continue independently.

For a newly accepted batch, `submitted` is the number of canonical listings in
the request, `imported` is PPR's `inserted_count`, and `rejected` is PPR's
validation `rejected_count`. For a replay, `imported` is the acknowledged
`property_count`; the rejection count remains null because the replay response
does not restate the original validation outcome. Listing-level rejection
details may accompany an accepted new-batch acknowledgement without failing the
run. A fully successful empty result is submitted as a complete source snapshot.
Source failures, non-2xx PPR responses, transport failures, and malformed
acknowledgements return the source to idle and record a short safe failure
category. Whole runs and ingestion requests are attempted once without automatic
retry. Run work is not durable and does not survive a service restart.

The stored normal-run failure categories are `Source execution failed`,
`Source scraper is not integrated`, `PPR ingestion request failed`, and
`PPR returned an invalid ingestion response`. A failure replaces the previous
completed result, keeps
the current attempt's timestamps and batch reference, and clears older success
counts and property-batch identity. Detailed diagnostics remain only in
batch-correlated service logs. After the source returns to idle, recovery is a
deliberate new call to the ordinary per-source Run operation; the service does
not expose a separate retry operation.

List every coded scraper and its current/latest attempt:

```bash
curl \
  -H "Authorization: Bearer $SCRAPER_API_TOKEN" \
  http://127.0.0.1:8000/v1/scrapers
```

The response is ordered by the static source registry. Database-only rows are
never returned. Each item contains `source`, human-readable `name`, `enabled`,
and a nullable `latest_attempt`. A running attempt contains its persisted start
time and source-prefixed batch reference and excludes any older completed
outcome. Completed attempts use `success` or `failed`; a source that has never
recorded an attempt returns `latest_attempt: null`. Every returned attempt also
has an `origin`: `manual` for per-source Run and externally requested run-all
operations, or `scheduled` only for the in-process daily scheduler.

Read the authoritative global daily schedule:

```bash
curl \
  -H "Authorization: Bearer $SCRAPER_API_TOKEN" \
  http://127.0.0.1:8000/v1/schedule
```

`GET /v1/schedule` returns the persisted enabled state, zero-padded daily time,
fixed `Europe/London` timezone, nullable next-run timestamp, configuration
update timestamp, and nullable latest occurrence. A new schedule row is
disabled at `02:00`, so `next_run_at` and `latest_occurrence` are null. All
returned timestamps are timezone-aware. This read operation never starts or
reserves scraper work.

Update the schedule explicitly:

```bash
curl -X PUT \
  -H "Authorization: Bearer $SCRAPER_API_TOKEN" \
  -H "Content-Type: application/json" \
  --data '{"enabled":true,"daily_time":"02:00"}' \
  http://127.0.0.1:8000/v1/schedule
```

`PUT /v1/schedule` accepts exactly `enabled` and a zero-padded minute-precision
`daily_time`. Enabling or changing the time stores the next strictly future UK
occurrence: a later time is eligible today and a passed time begins tomorrow.
Disabling retains the saved time and latest occurrence while clearing the next
run. The response is the complete authoritative saved projection. Updates are
last-save-wins and never reserve sources, invoke run-all, retry work, or alter
an active source attempt.

The schedule checker accepts work only during the intended UK-local scheduled
minute. A later check consumes the occurrence as `missed`, advances directly to
the next future daily time, and never runs catch-up work. After several missed
days, only the most recent intended occurrence is retained. Missing spring
clock-change times are recorded as missed; repeated autumn times use the first
occurrence and the once-per-UK-date claim prevents a second start. Ordinary BST
and GMT dates keep the configured wall-clock hour and minute.

Missed summaries expose only `service_unavailable`, `clock_change`, or
`reservation_failed`. These are fixed operational categories, never exception
text or upstream diagnostics. A missed summary has no trigger time, started
sources, or skipped sources. If source reservation fails after an occurrence is
claimed, that date is consumed with `reservation_failed` and is not retried.

The scheduler starts only after PostgreSQL startup has verified the required
schema and singleton schedule and reconciled interrupted source attempts. It
checks once immediately and then approximately every 60 seconds. Disabled and
future schedules remain inert. Due schedules call the shared run-all operation
directly in process; the service does not call its own HTTP endpoint and needs
no self-service URL, bearer token, cron service, queue, broker, or scheduling
package.

Shutdown first stops and awaits the scheduler and its scheduled source task,
then closes the ingestion client and PostgreSQL pool. Source execution is
non-durable: if the process exits or is forcibly terminated during a scrape,
the next successful startup reconciles the retained running attempt as
interrupted and does not retry it.

The PPR dashboard's protected Scraper Control Room consumes this operation from
server-side code. Configure the dashboard with this service's base URL as
`SCRAPER_SERVICE_URL` and the same inbound `SCRAPER_API_TOKEN`. These values are
server-only dashboard settings and must never use a `NEXT_PUBLIC_` prefix.

Start every enabled, idle coded source:

```bash
curl -X POST \
  -H "Authorization: Bearer $SCRAPER_API_TOKEN" \
  http://127.0.0.1:8000/v1/scrapers/run-all
```

The operation atomically reserves the complete eligible set, then returns `202`
with `started` and `skipped` lists. Every started source has its own
source-prefixed batch reference. Disabled, already-running, database-only, or
unexpectedly missing-status sources are identified with a safe skip reason and
are not invoked. Reserved sources run one at a time in static registry order;
waiting sources remain `running`, each successful source submits an independent
canonical batch, and one source failure does not prevent later sources from
running. Run-all stores no parent run or aggregate result.

Run the default, network-isolated test suite and static checks:

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

Run the opt-in live Rightmove smoke test with a current listing ID:

```bash
RUN_RIGHTMOVE_LIVE=1 \
RIGHTMOVE_LIVE_LISTING_ID=164227544 \
uv run pytest -m live tests/test_rightmove_live.py
```

Run the opt-in live LSH smoke test with a current listing ID:

```bash
RUN_LSH_LIVE=1 \
LSH_LIVE_LISTING_ID=2051805 \
uv run pytest -m live tests/test_lsh_live.py
```

The LSH smoke test performs a real configured search, maps one returned detail
page, and resolves the supplied listing ID through the sitemap.

Run the opt-in live Allsop smoke test with a current lot UUID:

```bash
RUN_ALLSOP_LIVE=1 \
ALLSOP_LIVE_LISTING_ID=161f0812-9afa-11f1-a66e-0242ac110002 \
uv run pytest -m live tests/test_allsop_live.py
```

The Allsop smoke test fetches that UUID through the fetch-only operation and
checks the source slug, the stable UUID listing identity, and that the mapped
short public lot URL reaches a live Allsop page. It submits nothing to PPR.
Adding `RUN_ALLSOP_LIVE_DISCOVERY=1` also searches the live commercial auction
catalogue and requires every configured scope to succeed.

Run the opt-in live Savills fetch smoke test with a current UUID-style or
`GB...` listing ID:

```bash
RUN_SAVILLS_LIVE=1 \
SAVILLS_LIVE_LISTING_ID=GB0123S456789 \
uv run pytest -m live tests/test_savills_live.py
```

The Savills smoke test calls only the public fetch-only source operation. It
checks the normalized stable identity, revalidates the returned listing against
the strict canonical model, and confirms that its absolute Savills detail URL
is reachable. It does not submit to PPR, reserve a run, or read or change
persisted source status. Use a current ID; the example is illustrative and is
not expected to remain live.

For the stronger, slower live discovery check, add the discovery opt-in:

```bash
RUN_SAVILLS_LIVE=1 \
RUN_SAVILLS_LIVE_DISCOVERY=1 \
SAVILLS_LIVE_LISTING_ID=GB0123S456789 \
uv run pytest -m live tests/test_savills_live.py
```

This runs every configured location search and detail mapping through the
public full-source operation, but does not submit the resulting snapshot. It
requires discovery and detail retrieval to produce a complete snapshot and
validates mapped eligible listings. If the complete live catalogue contains no
eligible listing at that moment, the mapping assertion is reported as skipped;
live listing counts are deliberately not fixed acceptance targets.

Run the opt-in live Vail Williams fetch smoke test with a current numeric
WordPress property ID:

```bash
RUN_VAILWILLIAMS_LIVE=1 \
VAILWILLIAMS_LIVE_LISTING_ID=105893 \
uv run pytest -m live tests/test_vailwilliams_live.py
```

The Vail Williams smoke test calls only the public fetch-only source
operation. It checks the source slug, the numeric stable listing identity,
revalidates the returned listing against the strict canonical model, and
confirms that its absolute `vailwilliams.com` public detail URL is reachable.
It submits nothing to PPR, reserves no source run, and reads or changes no
persisted source status. Use a current ID; the example is illustrative and is
not expected to remain live.

For the stronger, slower live discovery check, add the discovery opt-in:

```bash
RUN_VAILWILLIAMS_LIVE=1 \
RUN_VAILWILLIAMS_LIVE_DISCOVERY=1 \
VAILWILLIAMS_LIVE_LISTING_ID=105893 \
uv run pytest -m live tests/test_vailwilliams_live.py
```

This runs every configured location search, Vail Williams detail retrieval,
WordPress enrichment, and postcode verification through the public
full-source operation, but does not submit the resulting snapshot. It requires
a complete snapshot when upstream systems are healthy and validates mapped
eligible listings. If the complete live catalogue contains no eligible
property at that moment, the mapping assertion is reported as skipped rather
than treated as a failure; live listing counts are deliberately not fixed
acceptance targets.

The normal test suite never makes a request to Rightmove, LSH, the LSH sitemap,
the postcode lookup service, Allsop, Savills, Vail Williams, or the Vail
Williams WordPress endpoint. Live source tests are guarded by their explicit
environment opt-ins and skip during ordinary test and CI runs.

## Environment contract

All settings are required. `.env` is supported for local development and is
ignored by Git. Deployment platforms should inject the values directly.

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | PostgreSQL connection URL for the existing PPR database. |
| `SCRAPER_API_TOKEN` | Inbound static bearer token for protected scraper API operations. It is not used by `/health`. |
| `PPR_INGESTION_URL` | Full URL of PPR's `POST /api/properties/ingestion` operation. |
| `PPR_INGESTION_TOKEN` | Outbound bearer credential shared with the PPR receiver. Keep it distinct from `SCRAPER_API_TOKEN` and PPR dashboard sessions. |

The service validates this contract when the application factory runs and
fails to start if a required value is missing or a URL is invalid. Secret
values must never be committed; `.env.example` intentionally contains none.

`create_app()` accepts an `ApplicationDependencies` instance, and `Settings`
also accepts direct constructor values. Tests can therefore inject controlled
configuration and a fake source registry without reading deployment environment
variables or contacting live PostgreSQL, PPR, or source systems. Future database
and HTTP clients belong in the same dependency container rather than being
constructed by route code.

## Source status persistence

The service persists source status in the `scraper_sources` table and the
singleton `scraper_daily_schedule` table. Schema is operator-applied; startup
never creates or changes schema.

Both tables live in the one PostgreSQL database shared with the dashboard and
the backend worker. Its complete, executable schema is `ppr-frontend/schema.sql`,
which is also how an empty database is built and where schema changes are
recorded. [`docs/scraper-sources-schema.md`](docs/scraper-sources-schema.md) is
derived commentary describing these two tables column by column; where it
disagrees with `schema.sql`, `schema.sql` is correct.

Before accepting requests, production startup connects to PostgreSQL and first
verifies that the required schedule table, singleton row, fixed timezone, and
projection columns are readable. It then verifies the source table while
reconciling registered sources. A persisted `running`
attempt is recorded as the latest failed attempt with the safe error `Scrape
interrupted by service restart.` Its original start time and batch reference
and its manual or scheduled origin are retained, reconciliation time becomes
its completion time, prior success counts and property-batch identity are
cleared, and its active fields return to `idle`. This records the interruption;
it does not retry the scrape.

Startup also inserts a disabled row for each missing coded source. Existing
enabled values are preserved. Database-only source rows are not revived or
exposed because only the static code registry can supply source
implementations. PostgreSQL unavailability, a missing schedule row, or an incomplete schema
fails startup visibly. Reconciliation changes row values only; it never
creates or alters schema.

### Enabling a source

Source rows are disabled by default when startup reconciliation first inserts
them. There is deliberately no API or dashboard control for changing this
database-owned flag. After deploying and restarting, confirm the source card is
present, then enable only the source that has passed a manual check:

```sql
UPDATE scraper_sources SET enabled = TRUE WHERE source_name = 'lsh';
```

Start one manual LSH run and check its counts before enabling any daily schedule.
Enabling `lsh` only makes it eligible for manual runs and run-all; scheduled
scraping remains globally disabled until it is deliberately configured.

Allsop follows the same gate. Startup registers `allsop` as a disabled row, so
run the opt-in live Allsop smoke test against a current lot and then one manual
run before enabling it:

```sql
UPDATE scraper_sources SET enabled = TRUE WHERE source_name = 'allsop';
```

Savills follows the same disabled-first gate. Deployment must not enable it
automatically or change an existing operator-owned `enabled` value. Use this
sequence before production enablement:

1. Run the opt-in live Savills fetch smoke test with a current listing ID. Run
   the stronger live discovery check too when requested by the operator.
2. Deploy and restart the service so startup reconciliation inserts the missing
   `savills` row with the database default `enabled = FALSE`.
3. Confirm the Savills card is present and disabled in the Scraper Control Room.
4. Enable only Savills through the database-owned process:

   ```sql
   UPDATE scraper_sources SET enabled = TRUE WHERE source_name = 'savills';
   ```

5. Start one manual Savills run, then inspect its ingestion counts and concise
   Savills run logs.
6. Only after that run succeeds should Savills be allowed to participate in
   run-all or the globally enabled daily schedule.

Vail Williams follows the same disabled-first gate. Deployment must not enable
it automatically or change an existing operator-owned `enabled` value. Use
this sequence before production enablement:

1. Run the opt-in live Vail Williams fetch smoke test with a current numeric
   listing ID. Run the stronger live discovery check too when requested by the
   operator.
2. Deploy and restart the service so startup reconciliation inserts the
   missing `vailwilliams` row with the database default `enabled = FALSE`.
3. Confirm the Vail Williams card is present and disabled in the Scraper
   Control Room.
4. Enable only Vail Williams through the database-owned process:

   ```sql
   UPDATE scraper_sources SET enabled = TRUE WHERE source_name = 'vailwilliams';
   ```

5. Start one manual Vail Williams run, then inspect its ingestion counts and
   concise Vail Williams run logs.
6. Only after that run succeeds should Vail Williams be allowed to participate
   in run-all or the globally enabled daily schedule.

The default test command remains network-isolated. The PostgreSQL
reconciliation integration coverage is run explicitly against a database on
which the test user may create temporary schemas:

```bash
TEST_DATABASE_URL=postgresql://... uv run pytest -m integration
```

**These integration tests are out of date and will fail.** They build their
fixture schema by reading `migrations/001_create_scraper_sources.sql` through
`005_report_ingestion_outcomes.sql`, and those files were deleted after the
migrations were applied, so `migrations/` is now empty. They also create a stub
`properties_batches` table, which no longer exists in the real schema. They are
skipped unless `TEST_DATABASE_URL` is set, so the default suite is unaffected.

Rebuilding them on `ppr-frontend/schema.sql` is the natural fix, but that dump
qualifies every object with `public.`, while these tests deliberately run inside
an isolated temporary schema. Resolve that during the deployment rehearsal
rather than by loosening the isolation.

## Source integration contract

Every coded source is registered with two asynchronous operations:

- `scrape_all() -> SourceRunResult` returns the usable canonical results and
  whether every membership-affecting operation succeeded.
- `fetch_listing(listing_id: str) -> CanonicalListing` fetches one stable source
  listing ID without importing it.

The source owns source-specific configuration, discovery, retrieval, parsing,
first-occurrence source-listing-ID deduplication, individual-listing best effort,
and adaptation to the canonical contract. When individual discovery or detail
operations fail, the source logs their count, returns the usable canonical
subset, and marks the snapshot incomplete. Intentional catalogue filters do not
make the snapshot incomplete. Shared orchestration owns source status, batch
references and envelopes, PPR submission, safe persistent failure categories,
and overall run outcome. Technical exceptions and tracebacks remain in
batch-correlated application logs, while the database error excludes exception
text, credentials, request headers, canonical batches, source payloads, and
upstream HTML.

Rightmove's only public connection points are the `scrape_all` and
`fetch_listing` operations exported by the `sources/rightmove/` package. The
source uses Scrapling's asynchronous static fetcher with Chrome impersonation.
It does not launch a browser. Full runs search the fixed locations and limits in
`sources/rightmove/config.py`, paginate every location, preserve the first
occurrence while deduplicating listing IDs, pre-filter sector candidates, and
fetch at most `MAX_CONCURRENT_DETAIL_REQUESTS` detail pages at once.

LSH exposes the same two operations from `sources/lsh/`. It searches the fixed
eight locations for for-sale listings, pages each location, preserves the first
occurrence of a listing ID, and fetches detail pages with bounded concurrency.
The full-run scope is £1,000,000–£7,000,000, no more than 30,000 square feet,
and the same healthcare, education, offices, leisure, and small industrial
sectors as Rightmove. Listings without a price or square-foot size are rejected.
The sitemap supplies source update timestamps and ID-to-URL resolution; a
postcode lookup enriches local authority when available, but either enrichment
can be absent without failing a full scrape.

Allsop is the third integrated source and exposes the same two operations from
`sources/allsop/`. Full runs cover the commercial auction catalogue only;
lease-only, private-treaty, and residential catalogues stay out of scope.
Discovery runs the Greater London, national, and South East search scopes, pages
each to its advertised total, keeps the first sighting of every lot UUID, and
decides county membership from the detail payload rather than the search scope.
Requests are sent one at a time with a delay, and timeouts, rate limits, and
server faults get at most three attempts. The stable source listing ID is the
lot UUID in `allsop_lotid`; the human-readable lot reference only builds the
short public `lot-overview/lot/<reference>` page a reviewer inspects.

Allsop is registered after Rightmove and LSH, so it appears in the source-status
projection and runs through the existing per-source Run, run-all, and daily
schedule with no Allsop-specific router, schedule model, or orchestration path.
Its first-registration row is disabled: that is an operational safety gate, not
an incomplete integration.

Savills is the fourth registered source and exposes the same two operations
from `sources/savills/`. Its full-run searches London, Essex, Hertfordshire,
Berkshire, Buckinghamshire, Kent, Surrey, and then the broad South East search.
The exact post-detail gates are for-sale listings priced inclusively from
£1,000,000 through £7,000,000, with a known building size no greater than
30,000 square feet, an available or under-offer status, and a healthcare,
education, offices, leisure, or small-industrial classification.

Savills uses Scrapling's asynchronous static fetcher without a browser. One
client paces all request starts by at least 0.4 seconds, allows no more than
three detail requests in flight, and uses a fixed 30-second request timeout.
Timeouts, connection failures, HTTP 429 responses, and server errors receive up
to three attempts; permanent client errors are not retried. Direct inspection
accepts ASCII letter/digit/hyphen stable IDs, including UUID-style and `GB...`
identities, and does not apply the full-run market filters.

Savills runs through generic status, inspection, per-source Run, run-all, and
daily scheduling paths. Startup reconciliation creates its missing status row
disabled and preserves any existing enabled value. This safety gate is not an
incomplete integration and must be cleared only through the deployment sequence
above.

The fixed full-run scope is £1,000,000–£7,000,000, no more than 30,000 square
feet, across London, Essex, Hertfordshire, Berkshire, Buckinghamshire, Kent,
Surrey, and South East. Target sectors are healthcare, education, offices,
leisure, and small industrial sites. Listings without a usable square-foot size
are skipped because the canonical contract requires that value for an available
listing. Single-listing inspection does not apply the full-run market filters;
an otherwise available listing missing its address or size is returned with an
`unknown` status.

`fetch_listing` distinguishes a missing listing with
`SourceListingNotFoundError` from an inaccessible or uninterpretable upstream
with `SourceUpstreamError`.

Vail Williams is the fifth registered source and exposes the same two
operations from `sources/vailwilliams/`. Its stable listing identity is the
numeric WordPress property post ID. Full runs search London, Essex,
Hertfordshire, Berkshire, Buckinghamshire, Kent, Surrey, and then the broad
South East search, sequentially and in that order. The exact post-detail gates
are for-sale listings priced inclusively from £1,000,000 through £7,000,000,
with a known building size no greater than 30,000 square feet, an available or
under-offer status, and a healthcare, education, offices, leisure, or
small-industrial classification.

Discovery is sequential by configured location and page, and first-seen
candidates by numeric listing ID win over later duplicates. Detail retrieval
uses Scrapling's asynchronous static fetcher without a browser, with no more
than three requests in flight, every request start globally staggered by at
least 0.4 seconds, a fixed 30-second timeout, and up to three attempts for
timeouts, connection failures, HTTP 429, and server errors; permanent client
errors are not retried. The official WordPress property endpoint enriches
first-listed and last-updated timestamps and, when available, property-type
evidence; its failure is best effort and does not discard otherwise usable
listings or make the snapshot incomplete. Postcodes.io bulk lookup is the
authoritative full-run geography check: a verified postcode inside a
configured location supplies local authority and region, an unverifiable or
out-of-area postcode is excluded, and a total postcode-verification outage
fails a run that found properties requiring verification.

Direct inspection accepts only a non-empty numeric WordPress property post ID,
resolves it through that official endpoint to obtain the canonical public
detail URL, and does not apply the full-run location, price, size, sector,
transaction, or status filters. Its postcode geography is best effort, and an
otherwise available listing missing its address or square-foot size is
returned with an `unknown` status. `fetch_listing` distinguishes a missing
listing with `SourceListingNotFoundError` from an inaccessible or
uninterpretable upstream with `SourceUpstreamError`. The integration returns
canonical data in memory only; it never writes the standalone scraper's
listing, run-summary, cache, or debug-HTML files.

Vail Williams runs through generic status, inspection, per-source Run,
run-all, and daily scheduling paths. Startup reconciliation creates its
missing status row disabled and preserves any existing enabled value. This
safety gate is not an incomplete integration and must be cleared only through
the deployment sequence above. The external standalone Vail Williams scraper
project is behavioral reference only; it is never imported, executed,
modified, or deployed by this service.

The checked-in normal tests use fakes and never access a live source. Each live
smoke test is guarded by explicit environment opt-in and remains outside
continuous integration.

## Container and deployment

Build and run locally:

```bash
docker build -t ppr-scraper .
docker run --rm --env-file .env -p 8000:8000 ppr-scraper
```

The image starts this production command:

```bash
uvicorn ppr_scraper.app:create_app --factory --host 0.0.0.0 --port 8000
```

Startup verifies the schema and singleton schedule and refuses to serve when a
required table or projection is absent; it never applies or repairs schema
itself.

Deploy **one continuously running process, exactly one replica, and one
application worker**. Do not add Uvicorn's `--workers` option, use a multiprocess
process manager, scale the container beyond one replica, or deploy the service
on an on-demand/serverless runtime. The daily loop and accepted source work are
in-process and non-durable. The database occurrence claim is atomic, but
multi-process or multi-replica scheduling is outside this deployment contract
and must not be inferred as supported.

Configure deployment liveness against unauthenticated `GET /health`. Liveness
only confirms that the API process can respond; it deliberately does not test
PostgreSQL readiness or read/mutate scraper source state.
