"""Filing ingestion table definitions for startup bootstrap.

PostgreSQL is the production backend. SQLite statements create equivalent
tables so local tests can persist filing records without Postgres.
"""

from __future__ import annotations

from typing import Any, List

FILING_TABLES = (
    "filing_issuers",
    "sec_filings",
    "filing_sections",
    "filing_metrics",
    "consensus_snapshots",
    "earnings_comparisons",
    "risk_diffs",
    "insider_transactions",
    "form144_notices",
    "earnings_transcripts",
    "filing_cursors",
)


def postgres_filing_schema_statements() -> List[str]:
    """Return PostgreSQL DDL for filing tables and indexes."""
    return [
        """
        CREATE TABLE IF NOT EXISTS filing_issuers (
            ticker TEXT PRIMARY KEY,
            cik TEXT NOT NULL,
            name TEXT NOT NULL,
            exchange TEXT,
            filer_kind TEXT NOT NULL DEFAULT 'domestic',
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            fiscal_year_end TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_filing_issuers_cik
        ON filing_issuers (cik)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_filing_issuers_enabled
        ON filing_issuers (enabled)
        """,
        """
        CREATE TABLE IF NOT EXISTS sec_filings (
            accession_number TEXT PRIMARY KEY,
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            cik TEXT NOT NULL,
            form_type TEXT NOT NULL,
            filed_at TIMESTAMPTZ NOT NULL,
            period_of_report DATE,
            primary_doc_url TEXT,
            items JSONB NOT NULL DEFAULT '[]'::jsonb,
            processing_status TEXT NOT NULL DEFAULT 'pending',
            error_message TEXT,
            original_accession TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_sec_filings_ticker_filed_at
        ON sec_filings (ticker, filed_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_sec_filings_form_type
        ON sec_filings (form_type, filed_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_sec_filings_processing_status
        ON sec_filings (processing_status)
        """,
        """
        CREATE TABLE IF NOT EXISTS filing_sections (
            id BIGSERIAL PRIMARY KEY,
            accession_number TEXT NOT NULL REFERENCES sec_filings (accession_number)
                ON DELETE CASCADE,
            section_key TEXT NOT NULL,
            text TEXT NOT NULL,
            text_hash TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (accession_number, section_key)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS filing_metrics (
            id BIGSERIAL PRIMARY KEY,
            accession_number TEXT NOT NULL REFERENCES sec_filings (accession_number)
                ON DELETE CASCADE,
            metric_key TEXT NOT NULL,
            value NUMERIC,
            unit TEXT,
            period_start DATE,
            period_end DATE,
            basis TEXT NOT NULL DEFAULT 'gaap',
            source TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        DROP INDEX IF EXISTS idx_filing_metrics_identity
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_filing_metrics_identity
        ON filing_metrics (
            accession_number,
            metric_key,
            basis,
            (COALESCE(period_start, DATE '0001-01-01')),
            (COALESCE(period_end, DATE '0001-01-01')),
            source
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_filing_metrics_accession
        ON filing_metrics (accession_number)
        """,
        """
        CREATE TABLE IF NOT EXISTS consensus_snapshots (
            id BIGSERIAL PRIMARY KEY,
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            as_of TIMESTAMPTZ NOT NULL,
            period_label TEXT,
            fiscal_period_end DATE,
            eps_avg NUMERIC,
            revenue_avg NUMERIC,
            eps_analysts INTEGER,
            revenue_analysts INTEGER,
            source TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_consensus_snapshots_ticker_as_of
        ON consensus_snapshots (ticker, as_of DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS earnings_comparisons (
            id BIGSERIAL PRIMARY KEY,
            accession_number TEXT NOT NULL REFERENCES sec_filings (accession_number)
                ON DELETE CASCADE,
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            metric_key TEXT NOT NULL,
            actual NUMERIC,
            consensus NUMERIC,
            surprise NUMERIC,
            surprise_pct NUMERIC,
            basis TEXT,
            snapshot_as_of TIMESTAMPTZ,
            status TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (accession_number, metric_key)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_earnings_comparisons_ticker
        ON earnings_comparisons (ticker, created_at DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS risk_diffs (
            id BIGSERIAL PRIMARY KEY,
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            form_type TEXT NOT NULL,
            current_accession TEXT NOT NULL REFERENCES sec_filings (accession_number)
                ON DELETE CASCADE,
            prior_accession TEXT,
            added JSONB NOT NULL DEFAULT '[]'::jsonb,
            removed JSONB NOT NULL DEFAULT '[]'::jsonb,
            changed JSONB NOT NULL DEFAULT '[]'::jsonb,
            unchanged_count INTEGER NOT NULL DEFAULT 0,
            baseline_kind TEXT,
            status TEXT NOT NULL DEFAULT 'complete',
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (current_accession)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_risk_diffs_ticker
        ON risk_diffs (ticker, created_at DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS insider_transactions (
            id BIGSERIAL PRIMARY KEY,
            accession_number TEXT NOT NULL REFERENCES sec_filings (accession_number)
                ON DELETE CASCADE,
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            transaction_index INTEGER NOT NULL DEFAULT 0,
            reporter_name TEXT,
            reporter_cik TEXT,
            officer_title TEXT,
            transaction_date DATE,
            transaction_code TEXT,
            shares NUMERIC,
            price NUMERIC,
            shares_owned_after NUMERIC,
            is_10b51 BOOLEAN NOT NULL DEFAULT FALSE,
            original_accession TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (accession_number, transaction_index)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_insider_transactions_ticker_date
        ON insider_transactions (ticker, transaction_date DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS form144_notices (
            id BIGSERIAL PRIMARY KEY,
            accession_number TEXT NOT NULL UNIQUE
                REFERENCES sec_filings (accession_number) ON DELETE CASCADE,
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            seller_name TEXT,
            relationship TEXT,
            shares NUMERIC,
            market_value NUMERIC,
            approx_sale_date DATE,
            broker TEXT,
            filed_at TIMESTAMPTZ,
            original_accession TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_form144_notices_ticker_filed_at
        ON form144_notices (ticker, filed_at DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS earnings_transcripts (
            id BIGSERIAL PRIMARY KEY,
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            fiscal_year INTEGER NOT NULL,
            fiscal_quarter INTEGER NOT NULL,
            source TEXT,
            call_date DATE,
            full_text TEXT,
            speakers JSONB NOT NULL DEFAULT '[]'::jsonb,
            status TEXT NOT NULL DEFAULT 'missing',
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (ticker, fiscal_year, fiscal_quarter)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS filing_cursors (
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            form_type TEXT NOT NULL,
            last_accession TEXT,
            last_filed_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (ticker, form_type)
        )
        """,
    ]


def sqlite_filing_schema_statements() -> List[str]:
    """Return SQLite DDL equivalent to the PostgreSQL filing schema."""
    return [
        """
        CREATE TABLE IF NOT EXISTS filing_issuers (
            ticker TEXT PRIMARY KEY,
            cik TEXT NOT NULL,
            name TEXT NOT NULL,
            exchange TEXT,
            filer_kind TEXT NOT NULL DEFAULT 'domestic',
            enabled INTEGER NOT NULL DEFAULT 1,
            fiscal_year_end TEXT,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_filing_issuers_cik
        ON filing_issuers (cik)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_filing_issuers_enabled
        ON filing_issuers (enabled)
        """,
        """
        CREATE TABLE IF NOT EXISTS sec_filings (
            accession_number TEXT PRIMARY KEY,
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            cik TEXT NOT NULL,
            form_type TEXT NOT NULL,
            filed_at DATETIME NOT NULL,
            period_of_report DATE,
            primary_doc_url TEXT,
            items TEXT NOT NULL DEFAULT '[]',
            processing_status TEXT NOT NULL DEFAULT 'pending',
            error_message TEXT,
            original_accession TEXT,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_sec_filings_ticker_filed_at
        ON sec_filings (ticker, filed_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_sec_filings_form_type
        ON sec_filings (form_type, filed_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_sec_filings_processing_status
        ON sec_filings (processing_status)
        """,
        """
        CREATE TABLE IF NOT EXISTS filing_sections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            accession_number TEXT NOT NULL REFERENCES sec_filings (accession_number)
                ON DELETE CASCADE,
            section_key TEXT NOT NULL,
            text TEXT NOT NULL,
            text_hash TEXT NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (accession_number, section_key)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS filing_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            accession_number TEXT NOT NULL REFERENCES sec_filings (accession_number)
                ON DELETE CASCADE,
            metric_key TEXT NOT NULL,
            value NUMERIC,
            unit TEXT,
            period_start DATE,
            period_end DATE,
            basis TEXT NOT NULL DEFAULT 'gaap',
            source TEXT NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        DROP INDEX IF EXISTS idx_filing_metrics_identity
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_filing_metrics_identity
        ON filing_metrics (
            accession_number,
            metric_key,
            basis,
            ifnull(period_start, ''),
            ifnull(period_end, ''),
            source
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_filing_metrics_accession
        ON filing_metrics (accession_number)
        """,
        """
        CREATE TABLE IF NOT EXISTS consensus_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            as_of DATETIME NOT NULL,
            period_label TEXT,
            fiscal_period_end DATE,
            eps_avg NUMERIC,
            revenue_avg NUMERIC,
            eps_analysts INTEGER,
            revenue_analysts INTEGER,
            source TEXT,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_consensus_snapshots_ticker_as_of
        ON consensus_snapshots (ticker, as_of DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS earnings_comparisons (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            accession_number TEXT NOT NULL REFERENCES sec_filings (accession_number)
                ON DELETE CASCADE,
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            metric_key TEXT NOT NULL,
            actual NUMERIC,
            consensus NUMERIC,
            surprise NUMERIC,
            surprise_pct NUMERIC,
            basis TEXT,
            snapshot_as_of DATETIME,
            status TEXT NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (accession_number, metric_key)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_earnings_comparisons_ticker
        ON earnings_comparisons (ticker, created_at DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS risk_diffs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            form_type TEXT NOT NULL,
            current_accession TEXT NOT NULL REFERENCES sec_filings (accession_number)
                ON DELETE CASCADE,
            prior_accession TEXT,
            added TEXT NOT NULL DEFAULT '[]',
            removed TEXT NOT NULL DEFAULT '[]',
            changed TEXT NOT NULL DEFAULT '[]',
            unchanged_count INTEGER NOT NULL DEFAULT 0,
            baseline_kind TEXT,
            status TEXT NOT NULL DEFAULT 'complete',
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (current_accession)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_risk_diffs_ticker
        ON risk_diffs (ticker, created_at DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS insider_transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            accession_number TEXT NOT NULL REFERENCES sec_filings (accession_number)
                ON DELETE CASCADE,
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            transaction_index INTEGER NOT NULL DEFAULT 0,
            reporter_name TEXT,
            reporter_cik TEXT,
            officer_title TEXT,
            transaction_date DATE,
            transaction_code TEXT,
            shares NUMERIC,
            price NUMERIC,
            shares_owned_after NUMERIC,
            is_10b51 INTEGER NOT NULL DEFAULT 0,
            original_accession TEXT,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (accession_number, transaction_index)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_insider_transactions_ticker_date
        ON insider_transactions (ticker, transaction_date DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS form144_notices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            accession_number TEXT NOT NULL UNIQUE
                REFERENCES sec_filings (accession_number) ON DELETE CASCADE,
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            seller_name TEXT,
            relationship TEXT,
            shares NUMERIC,
            market_value NUMERIC,
            approx_sale_date DATE,
            broker TEXT,
            filed_at DATETIME,
            original_accession TEXT,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_form144_notices_ticker_filed_at
        ON form144_notices (ticker, filed_at DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS earnings_transcripts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            fiscal_year INTEGER NOT NULL,
            fiscal_quarter INTEGER NOT NULL,
            source TEXT,
            call_date DATE,
            full_text TEXT,
            speakers TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'missing',
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (ticker, fiscal_year, fiscal_quarter)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS filing_cursors (
            ticker TEXT NOT NULL REFERENCES filing_issuers (ticker),
            form_type TEXT NOT NULL,
            last_accession TEXT,
            last_filed_at DATETIME,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (ticker, form_type)
        )
        """,
    ]


def ensure_filing_schema(cursor: Any, backend: str) -> None:
    """Create filing tables on the current backend if they do not exist."""
    statements = (
        postgres_filing_schema_statements()
        if backend == "postgres"
        else sqlite_filing_schema_statements()
    )
    for statement in statements:
        cursor.execute(statement)
