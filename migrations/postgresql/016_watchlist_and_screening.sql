-- Shared versioned watchlist document for console edits and analysis snapshots.
-- screening_runs is added with the later tracking work.

CREATE TABLE IF NOT EXISTS watchlist (
    id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    payload JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
