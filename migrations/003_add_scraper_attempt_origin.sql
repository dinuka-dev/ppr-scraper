BEGIN;

ALTER TABLE scraper_sources
    ADD COLUMN current_attempt_origin TEXT,
    ADD COLUMN latest_attempt_origin TEXT;

-- Every attempt created before scheduling existed came from an explicit
-- per-source or run-all API request.
UPDATE scraper_sources
SET current_attempt_origin = 'manual'
WHERE current_status = 'running';

UPDATE scraper_sources
SET latest_attempt_origin = 'manual'
WHERE latest_run_status IS NOT NULL;

ALTER TABLE scraper_sources
    ADD CONSTRAINT scraper_sources_current_attempt_origin_check
        CHECK (
            (
                current_status = 'running'
                AND current_attempt_origin IN ('manual', 'scheduled')
            )
            OR
            (
                current_status = 'idle'
                AND current_attempt_origin IS NULL
            )
        ),
    ADD CONSTRAINT scraper_sources_latest_attempt_origin_check
        CHECK (
            (
                latest_run_status IS NOT NULL
                AND latest_attempt_origin IN ('manual', 'scheduled')
            )
            OR
            (
                latest_run_status IS NULL
                AND latest_attempt_origin IS NULL
            )
        );

COMMIT;
