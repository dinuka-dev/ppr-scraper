CREATE TABLE scraper_sources (
    source_name TEXT PRIMARY KEY,
    current_status TEXT NOT NULL DEFAULT 'idle'
        CONSTRAINT scraper_sources_current_status_check
        CHECK (current_status IN ('idle', 'running')),
    last_run_status TEXT
        CONSTRAINT scraper_sources_last_run_status_check
        CHECK (last_run_status IN ('success', 'failed')),
    last_run TIMESTAMPTZ,
    error TEXT,
    enabled BOOLEAN NOT NULL DEFAULT FALSE
);
