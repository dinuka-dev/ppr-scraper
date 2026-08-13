# Scraper source status schema

The scraper service owns one `scraper_sources` row per known or historical
source. The static source registry remains authoritative for which rows can be
listed or executed. This table retains only an active attempt and the latest
completed result; it is not a run-history or scheduling table.

## Operator migration

New databases apply both migrations in order:

```bash
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 \
  -f migrations/001_create_scraper_sources.sql
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 \
  -f migrations/002_expand_scraper_attempt_status.sql
```

Databases that already have the original table apply only migration `002`.
Before applying it, confirm that `public.properties_batches(id)` exists and
take the deployment's normal database backup. Stop the single scraper service
worker while the migration runs, then start it only after `psql` succeeds.

Migration `002` preserves every source row, its `enabled` value, and the
available legacy latest status, completion time, and safe error. The legacy
schema did not retain start time or batch reference, so those fields remain
null for migrated completed results. Legacy rows marked `running` are returned
to `idle` because their missing correlation details cannot satisfy the new
active-attempt contract. The migration never enables a source and creates no
run-history table.

Application startup verifies the expanded columns by reading them and fails if
the operator migration is absent or incomplete. Startup may reconcile row
values but never creates or alters schema.

## Startup interruption reconciliation

Before accepting requests, startup converts each persisted `running` attempt
to the latest failed result. The result keeps the active attempt's original
start time and batch reference, records reconciliation time as completion time,
clears prior success counts and property-batch identity, and stores only the
safe error `Scrape interrupted by service restart.` The source returns to
`idle`, with both active-attempt fields cleared and its existing `enabled`
value unchanged.

This reconciliation records work that was lost with the previous in-process
worker. It does not retry the scrape. Database-only rows remain unavailable to
the coded registry and are never revived as runnable integrations. Missing
coded rows are inserted with the schema's disabled default.

## Columns

| Column | Type | Meaning |
| --- | --- | --- |
| `source_name` | `text`, primary key | Stable coded source slug. Historical database-only rows may remain but are not exposed. |
| `enabled` | `boolean`, default `false` | Operator-owned run eligibility. |
| `current_status` | `text` | `idle` or `running`. |
| `current_started_at` | `timestamptz`, nullable | Start time of the active attempt. |
| `current_batch_reference` | `text`, nullable | Source-prefixed active correlation reference. |
| `latest_run_status` | `text`, nullable | Latest completed result: `success` or `failed`. |
| `latest_started_at` | `timestamptz`, nullable | Start time retained for the latest completed attempt. |
| `latest_completed_at` | `timestamptz`, nullable | Completion time of the latest completed attempt. |
| `latest_batch_reference` | `text`, nullable | Correlation reference for the latest completed attempt. |
| `latest_submitted_count` | `integer`, nullable | Canonical listings submitted to PPR. |
| `latest_imported_count` | `integer`, nullable | Properties staged by PPR. |
| `latest_rejected_count` | `integer`, nullable | Listings rejected by PPR validation. |
| `latest_property_batch_id` | `bigint`, nullable | Accepted `properties_batches.id`. |
| `latest_error` | `text`, nullable | Bounded dashboard-safe failure category. |

`running` rows require both active fields; `idle` rows require both to be null.
All stored counts are non-negative. The accepted property-batch foreign key is
`ON DELETE SET NULL`, so deleting a batch removes only the link identity and
retains the attempt outcome and counts.

## Accepted-ingestion completion boundary

A source transitions from `running` to a successful latest result only after
PPR accepts and stages its canonical property batch. Later normalization,
geocoding, property-browser visibility, and matching eligibility are separate
pipeline work and do not delay scraper completion.

- `latest_submitted_count` is the number of canonical listings sent to PPR. It
  is not a discovery or filtered-candidate count.
- `latest_imported_count` is the property count PPR confirms is staged in the
  accepted batch (`inserted_count` for a new batch or `property_count` for a
  replay).
- `latest_rejected_count` is PPR's validation rejection count. It is nullable
  when an accepted replay does not restate the original rejection count.

A successful result with a positive rejected count is presented as **Completed
with warnings**. Zero rejected listings is presented as **Completed**. Both are
successful outcomes. Deleting the accepted property batch sets only
`latest_property_batch_id` to null; the status, timestamps, correlation
reference, and counts remain available.

## Failed-attempt handling

A source execution or PPR submission failure replaces the previous completed
result. The failed result retains the failed attempt's start time, completion
time, and batch reference, but clears all submitted/imported/rejected counts and
the accepted property-batch identity. Once the source returns to `idle`, an
operator may deliberately start it again through the ordinary per-source Run
operation; there is no separate retry operation.

Only these bounded categories are stored and returned for normal run failures:

- `Source execution failed`
- `Source scraper is not integrated`
- `Source returned no usable canonical listings`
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
      "started_at": "2026-08-13T03:15:00Z",
      "completed_at": null,
      "batch_reference": "rightmove-8bf51c04-613e-4f6a-850d-c32dce752f15",
      "submitted_count": null,
      "imported_count": null,
      "rejected_count": null,
      "property_batch_id": null,
      "error": null
    }
  }
]
```

While a source is running, its projection is built only from active-attempt
fields. Older completed fields may remain stored but are not returned. An idle
source with no completed result returns `latest_attempt: null`.

## Operational boundaries

- Claims are single PostgreSQL `UPDATE ... WHERE current_status = 'idle'`
  operations that store status, start time, and batch reference together.
- Run-all locks the status rows and persists one active attempt for each
  eligible coded source in the same transaction.
- Batch references use `<source>-<uuid>` and are suitable for correlating
  service and ingestion logs.
- Detailed exceptions, credentials, request/response bodies, canonical
  payloads, and source HTML never belong in this table or status response.
- Source execution remains in-process, once-only, and single-worker. There is
  no durable queue or automatic retry.
