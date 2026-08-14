CREATE TABLE scraper_daily_schedule (
    schedule_id SMALLINT PRIMARY KEY DEFAULT 1,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    daily_time TIME WITHOUT TIME ZONE NOT NULL DEFAULT TIME '02:00',
    timezone_name TEXT NOT NULL DEFAULT 'Europe/London',
    next_run_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    latest_occurrence_scheduled_at TIMESTAMPTZ,
    latest_occurrence_triggered_at TIMESTAMPTZ,
    latest_occurrence_outcome TEXT,
    latest_started_sources TEXT[] NOT NULL DEFAULT '{}',
    latest_skipped_sources JSONB NOT NULL DEFAULT '[]'::jsonb,
    latest_missed_reason TEXT,
    CONSTRAINT scraper_daily_schedule_singleton
        CHECK (schedule_id = 1),
    CONSTRAINT scraper_daily_schedule_timezone
        CHECK (timezone_name = 'Europe/London'),
    CONSTRAINT scraper_daily_schedule_minute_precision
        CHECK (EXTRACT(SECOND FROM daily_time) = 0),
    CONSTRAINT scraper_daily_schedule_next_run
        CHECK (
            (enabled AND next_run_at IS NOT NULL)
            OR (NOT enabled AND next_run_at IS NULL)
        ),
    CONSTRAINT scraper_daily_schedule_outcome
        CHECK (
            latest_occurrence_outcome IS NULL
            OR latest_occurrence_outcome IN ('started', 'no_eligible', 'missed')
        ),
    CONSTRAINT scraper_daily_schedule_skipped_sources
        CHECK (jsonb_typeof(latest_skipped_sources) = 'array'),
    CONSTRAINT scraper_daily_schedule_missed_reason
        CHECK (
            latest_missed_reason IS NULL
            OR latest_missed_reason IN (
                'service_unavailable',
                'clock_change',
                'reservation_failed'
            )
        ),
    CONSTRAINT scraper_daily_schedule_occurrence
        CHECK (
            (
                latest_occurrence_outcome IS NULL
                AND latest_occurrence_scheduled_at IS NULL
                AND latest_occurrence_triggered_at IS NULL
                AND cardinality(latest_started_sources) = 0
                AND latest_skipped_sources = '[]'::jsonb
                AND latest_missed_reason IS NULL
            )
            OR (
                latest_occurrence_outcome = 'started'
                AND latest_occurrence_scheduled_at IS NOT NULL
                AND latest_occurrence_triggered_at IS NOT NULL
                AND cardinality(latest_started_sources) > 0
                AND latest_missed_reason IS NULL
            )
            OR (
                latest_occurrence_outcome = 'no_eligible'
                AND latest_occurrence_scheduled_at IS NOT NULL
                AND latest_occurrence_triggered_at IS NOT NULL
                AND cardinality(latest_started_sources) = 0
                AND latest_missed_reason IS NULL
            )
            OR (
                latest_occurrence_outcome = 'missed'
                AND latest_occurrence_scheduled_at IS NOT NULL
                AND latest_occurrence_triggered_at IS NULL
                AND cardinality(latest_started_sources) = 0
                AND latest_skipped_sources = '[]'::jsonb
                AND latest_missed_reason IS NOT NULL
            )
        )
);

INSERT INTO scraper_daily_schedule (schedule_id)
VALUES (1);
