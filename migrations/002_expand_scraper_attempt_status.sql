BEGIN;

ALTER TABLE scraper_sources
    RENAME COLUMN last_run_status TO latest_run_status;

ALTER TABLE scraper_sources
    RENAME COLUMN last_run TO latest_completed_at;

ALTER TABLE scraper_sources
    RENAME COLUMN error TO latest_error;

ALTER TABLE scraper_sources
    ADD COLUMN current_started_at TIMESTAMPTZ,
    ADD COLUMN current_batch_reference TEXT,
    ADD COLUMN latest_started_at TIMESTAMPTZ,
    ADD COLUMN latest_batch_reference TEXT,
    ADD COLUMN latest_submitted_count INTEGER,
    ADD COLUMN latest_imported_count INTEGER,
    ADD COLUMN latest_rejected_count INTEGER,
    ADD COLUMN latest_property_batch_id BIGINT;

-- The legacy model retained no correlation details for in-flight work. Return
-- those rows to the only truthful representable state before enforcing the new
-- active-attempt invariant. Existing enablement and completed history remain.
UPDATE scraper_sources
SET current_status = 'idle'
WHERE current_status = 'running';

ALTER TABLE scraper_sources
    DROP CONSTRAINT scraper_sources_current_status_check,
    DROP CONSTRAINT scraper_sources_last_run_status_check,
    ADD CONSTRAINT scraper_sources_current_status_check
        CHECK (current_status IN ('idle', 'running')),
    ADD CONSTRAINT scraper_sources_latest_run_status_check
        CHECK (latest_run_status IN ('success', 'failed')),
    ADD CONSTRAINT scraper_sources_active_attempt_check
        CHECK (
            (
                current_status = 'running'
                AND current_started_at IS NOT NULL
                AND current_batch_reference IS NOT NULL
            )
            OR
            (
                current_status = 'idle'
                AND current_started_at IS NULL
                AND current_batch_reference IS NULL
            )
        ),
    ADD CONSTRAINT scraper_sources_latest_submitted_count_check
        CHECK (latest_submitted_count >= 0),
    ADD CONSTRAINT scraper_sources_latest_imported_count_check
        CHECK (latest_imported_count >= 0),
    ADD CONSTRAINT scraper_sources_latest_rejected_count_check
        CHECK (latest_rejected_count >= 0),
    ADD CONSTRAINT scraper_sources_latest_property_batch_id_fkey
        FOREIGN KEY (latest_property_batch_id)
        REFERENCES properties_batches(id)
        ON DELETE SET NULL;

COMMIT;
