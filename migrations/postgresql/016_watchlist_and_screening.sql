-- Shared versioned watchlist document for console edits and analysis snapshots.
-- Independent screening-run records for reviewable compression and source coverage.

CREATE TABLE IF NOT EXISTS watchlist (
    id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    payload JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS screening_runs (
    id TEXT PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    time_window_hours INTEGER,
    model TEXT,
    watchlist_version INTEGER,
    watchlist_snapshot JSONB NOT NULL,
    template_summary JSONB NOT NULL,
    market_alerts TEXT,
    input_ids JSONB NOT NULL,
    events JSONB NOT NULL,
    invalid_sources JSONB NOT NULL,
    failed_batch_count INTEGER NOT NULL,
    input_count INTEGER NOT NULL,
    event_count INTEGER NOT NULL,
    compression_rate DOUBLE PRECISION,
    source_coverage DOUBLE PRECISION,
    complete BOOLEAN NOT NULL,
    counted_as_evaluation BOOLEAN NOT NULL
);
