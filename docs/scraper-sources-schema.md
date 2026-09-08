# Scraper source and daily schedule schema

Derived commentary on the two tables this service owns. It explains what the
columns mean, which the schema dump cannot. `ppr-frontend/schema.sql` is the
complete, executable schema for the shared database and the authoritative
definition; where this file disagrees with it, `schema.sql` is correct.

The scraper service owns one `scraper_sources` row per known or historical
source. The static source registry remains authoritative for which rows can be
listed or executed. This table retains only an active attempt and the latest
completed result; it is not a run-history or scheduling table.

## Global daily schedule

The scraper service owns exactly one global schedule. It is not a per-source
configuration or a history table. `daily_time` is a minute-precision UK wall
clock value; `timezone_name` is permanently `Europe/London`. A disabled
schedule has no `next_run_at`. The latest occurrence columns are all empty
until automation reaches a scheduled time, then later occurrences replace the
same fields.

| Column | Type | Meaning |
| --- | --- | --- |
| `schedule_id` | `smallint`, primary key | Singleton key constrained to `1`. |
| `enabled` | `boolean`, default `false` | Whether future automatic daily scraping is active. |
| `daily_time` | `time`, default `02:00` | Saved hour and minute in UK local time. |
| `timezone_name` | `text` | Fixed IANA timezone `Europe/London`. |
| `next_run_at` | `timestamptz`, nullable | Authoritative next future occurrence marker while enabled. For a nonexistent spring wall time, this is the first real instant after the clock gap. |
| `updated_at` | `timestamptz` | Latest configuration update time. |
| `latest_occurrence_scheduled_at` | `timestamptz`, nullable | Intended time of the one retained occurrence. |
| `latest_occurrence_triggered_at` | `timestamptz`, nullable | Actual trigger time when work eligibility was evaluated. |
| `latest_occurrence_outcome` | `text`, nullable | `started`, `no_eligible`, or `missed`. |
| `latest_started_sources` | `text[]` | Source slugs reserved by the retained occurrence. |
| `latest_skipped_sources` | `jsonb` array | Source slugs and bounded skip reasons for the retained occurrence. |
| `latest_missed_reason` | `text`, nullable | `service_unavailable`, `clock_change`, or `reservation_failed` for a missed occurrence. |

The occurrence checks keep empty, started, no-eligible, and missed projections
internally consistent. They retain trigger acceptance only; per-source cards
remain authoritative for scraper completion.

An ordinary occurrence is eligible only during its UK-local scheduled minute.
If the service checks later, it atomically advances the schedule, records the
most recent missed UK-date occurrence, and performs no catch-up reservation.
Several missed days still replace only this singleton summary once. A failure
before run-all reservation uses `reservation_failed`; raw errors remain in
service logs.

On the spring clock change, a configured wall time inside the missing hour uses
`next_run_at` only as a processing marker at the first real instant after the
gap. The missed summary retains the nominal intended wall time and uses
`clock_change`; no shifted scrape is invented. On the autumn clock change, the
first repeated occurrence is selected and advancing `next_run_at` directly to
the following UK date prevents a second start. Outside these transitions, BST
and GMT preserve the same configured local hour and minute.

## Scheduler lifecycle

The scraper service must remain continuously running as one process with one
application worker and one replica. After successful schema verification and
source reconciliation, its lifespan starts one scheduler loop. The loop checks
once immediately and approximately every 60 seconds, and every timing or claim
decision delegates to the explicit single-check scheduling operation described
above. Disabled schedules therefore perform no reservation.

A due occurrence invokes the shared run-all operation inside the process. No
self-service HTTP URL or token, external cron service, queue, broker, additional
worker, or scheduling dependency is involved. A failed loop check is logged
server-side and is followed by the ordinary interval rather than a busy retry;
claimed occurrences retain the single-check operation's bounded missed result
and no-same-day-retry behavior.

Application shutdown stops and awaits the scheduler and cancels and awaits any
scheduled source execution before closing the ingestion client and PostgreSQL
pool. Source execution is not durable and does not survive process loss. A
source left running after an ungraceful exit is converted to an interrupted
latest attempt by the next successful startup reconciliation; it is never
automatically resumed. On-demand/serverless, multiple-worker, and
multiple-replica deployments are unsupported for this scheduling version.

## Authenticated schedule endpoints

`GET /v1/schedule` requires
`Authorization: Bearer <SCRAPER_API_TOKEN>`. Authentication runs before
schedule database access. The operation returns the complete singleton
projection and never starts work:

```json
{
  "enabled": false,
  "daily_time": "02:00",
  "timezone": "Europe/London",
  "next_run_at": null,
  "updated_at": "2026-08-14T07:30:00Z",
  "latest_occurrence": null
}
```

Timestamps are timezone-aware ISO 8601 values. Database, schema, and projection
failures return only `Daily schedule is unavailable`; raw database details are
logged server-side and are not exposed to clients.

`PUT /v1/schedule` uses the same authentication and accepts only this complete
editable configuration:

```json
{
  "enabled": true,
  "daily_time": "09:15"
}
```

The enabled value must be a JSON boolean and `daily_time` must be an exact,
zero-padded `HH:MM` UK wall-clock value. Missing fields, extra fields, seconds,
and schedule expressions are rejected before persistence. A successful update
sets `updated_at`, derives the next strictly future `Europe/London` occurrence,
and returns the same complete projection as the read operation. A passed time
begins tomorrow; a later time remains eligible today. Disabling retains the
saved time and latest occurrence and sets `next_run_at` to null. Updates have
simple last-save-wins semantics and do not reserve or execute scraper work.

## Startup interruption reconciliation

Before accepting requests, startup converts each persisted `running` attempt
to the latest failed result. The result keeps the active attempt's original
start time and batch reference, records reconciliation time as completion time,
clears prior success counts and property-batch identity, and stores only the
safe error `Scrape interrupted by service restart.` The attempt's origin is
retained. The source returns to `idle`, with its active-attempt fields cleared
and its existing `enabled` value unchanged.

This reconciliation records work that was lost with the previous in-process
worker. It does not retry the scrape. Database-only rows remain unavailable to
the coded registry and are never revived as runnable integrations. Missing
coded rows are inserted with the schema's disabled default. A newly registered
source such as the fourth integration, `savills`, therefore appears as a
disabled card that an operator enables deliberately only after its live check
and first manual-run checks succeed.

## Columns

| Column | Type | Meaning |
| --- | --- | --- |
| `source_name` | `text`, primary key | Stable coded source slug. Historical database-only rows may remain but are not exposed. |
| `enabled` | `boolean`, default `false` | Operator-owned run eligibility. |
| `current_status` | `text` | `idle` or `running`. |
| `current_started_at` | `timestamptz`, nullable | Start time of the active attempt. |
| `current_batch_reference` | `text`, nullable | Source-prefixed active correlation reference. |
| `current_attempt_origin` | `text`, nullable | Active attempt origin: `manual` or `scheduled`; null while idle. |
| `latest_run_status` | `text`, nullable | Latest completed result: `success` or `failed`. |
| `latest_started_at` | `timestamptz`, nullable | Start time retained for the latest completed attempt. |
| `latest_completed_at` | `timestamptz`, nullable | Completion time of the latest completed attempt. |
| `latest_batch_reference` | `text`, nullable | Correlation reference for the latest completed attempt. |
| `latest_submitted_count` | `integer`, nullable | Canonical listings submitted to PPR. |
| `latest_inserted_count` | `integer`, nullable | New stable properties PPR inserted. |
| `latest_updated_count` | `integer`, nullable | Existing stable properties PPR updated. |
| `latest_unchanged_count` | `integer`, nullable | Observations PPR left unchanged. |
| `latest_rejected_count` | `integer`, nullable | Listings rejected by PPR validation. |
| `latest_ingestion_run_id` | `bigint`, nullable | Accepted ingestion-run identity. |
| `latest_error` | `text`, nullable | Bounded dashboard-safe failure category. |
| `latest_attempt_origin` | `text`, nullable | Latest completed attempt origin: `manual` or `scheduled`; null before any completion. |

`running` rows require active timing, correlation, and origin fields; `idle`
rows require all three to be null. A completed status requires a latest origin,
while a row with no completed status has no latest origin. All stored counts
are non-negative. The accepted ingestion-run foreign key is `ON DELETE SET
NULL`, so deleting a run removes only the link identity and retains the
attempt outcome and counts.

## Accepted-ingestion completion boundary

A source transitions from `running` to a successful latest result only after
PPR accepts and stages its canonical listings. Later normalization,
geocoding, property-browser visibility, and matching eligibility are separate
pipeline work and do not delay scraper completion.

- `latest_submitted_count` is the number of canonical listings sent to PPR. It
  is not a discovery or filtered-candidate count.
- `latest_inserted_count`, `latest_updated_count`, and `latest_unchanged_count`
  are PPR's separate outcome counts for the accepted listings — never a single
  combined "imported" figure. A repeat run that observes 350 identical
  listings reports `inserted: 0`, `updated: 0`, `unchanged: 350`, not "350
  imported."
- `latest_rejected_count` is PPR's validation rejection count.

For every accepted run, `latest_submitted_count` equals the sum of inserted,
updated, unchanged, and rejected. A successful result with a positive rejected
count is presented as **Completed with warnings**. Zero rejected listings is
presented as **Completed**. Both are successful outcomes. Deleting the
accepted ingestion run sets only `latest_ingestion_run_id` to null; the
status, timestamps, correlation reference, and counts remain available.

## Failed-attempt handling

A source execution or PPR submission failure replaces the previous completed
result. The failed result retains the failed attempt's start time, completion
time, and batch reference, but clears all outcome counts and the accepted
ingestion-run identity. Once the source returns to `idle`, an operator may
deliberately start it again through the ordinary per-source Run operation;
there is no separate retry operation.

Only these bounded categories are stored and returned for normal run failures:

- `Source execution failed`
- `Source scraper is not integrated`
- `PPR ingestion request failed`
- `PPR returned an invalid ingestion response`

Raw exception text, tracebacks, credentials, authorization headers, response
bodies, upstream HTML, canonical payloads, and source diagnostics remain in
batch-correlated service logs only. Source execution and PPR submission are
each attempted once. The service performs no automatic retry; another external
scrape occurs only after a caller explicitly starts a new run.

## Authenticated status endpoint

`GET /v1/scrapers` requires `Authorization: Bearer <SCRAPER_API_TOKEN>`.
Authentication runs before registry or database access. The response is a JSON
array in static registry order:

```json
[
  {
    "source": "rightmove",
    "name": "Rightmove",
    "enabled": true,
    "latest_attempt": {
      "status": "running",
      "origin": "scheduled",
      "started_at": "2026-08-13T03:15:00Z",
      "completed_at": null,
      "batch_reference": "rightmove-8bf51c04-613e-4f6a-850d-c32dce752f15",
      "submitted_count": null,
      "inserted_count": null,
      "updated_count": null,
      "unchanged_count": null,
      "rejected_count": null,
      "ingestion_run_id": null,
      "error": null
    }
  },
  {
    "source": "lsh",
    "name": "LSH",
    "enabled": false,
    "latest_attempt": null
  },
  {
    "source": "allsop",
    "name": "Allsop",
    "enabled": false,
    "latest_attempt": null
  }
]
```

While a source is running, its projection is built only from active-attempt
fields. Older completed fields may remain stored but are not returned. An idle
source with no completed result returns `latest_attempt: null`. Per-source Run
and externally requested run-all operations create `manual` attempts. Only the
in-process daily scheduler creates `scheduled` attempts.

## Operational boundaries

- Claims are single PostgreSQL `UPDATE ... WHERE current_status = 'idle'`
  operations that store status, start time, batch reference, and manual origin
  together.
- Run-all locks the status rows and persists one active attempt for each
  eligible coded source, including its caller-supplied manual or scheduled
  origin, in the same transaction.
- Batch references use `<source>-<uuid>` and are suitable for correlating
  service and ingestion logs.
- Detailed exceptions, credentials, request/response bodies, canonical
  payloads, and source HTML never belong in this table or status response.
- Source execution remains in-process, once-only, and single-worker. There is
  no durable queue or automatic retry.
