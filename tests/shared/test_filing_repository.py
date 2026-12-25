from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from crypto_news_analyzer.models import StorageConfig
from crypto_news_analyzer.storage.data_manager import DataManager
from crypto_news_analyzer.storage.filing_repository import (
    SEED_FILING_ISSUERS,
    SEED_TICKERS,
    FilingRepository,
)
from crypto_news_analyzer.storage.filing_schema import FILING_TABLES


class _FakeCursor:
    def __init__(self, executed):
        self.executed = executed
        self.rowcount = 1

    def execute(self, query, params=None):
        self.executed.append((query, params))

    def fetchone(self):
        return None

    def fetchall(self):
        return []


class _FakeConnection:
    def __init__(self, executed):
        self._executed = executed

    def cursor(self):
        return _FakeCursor(self._executed)

    def commit(self):
        return None

    def rollback(self):
        return None

    def close(self):
        return None


class _FakePsycopg:
    def __init__(self, executed):
        self.executed = executed

    def connect(self, *_args, **_kwargs):
        return _FakeConnection(self.executed)


def _build_repository(db_path: Path) -> tuple[DataManager, FilingRepository]:
    data_manager = DataManager(StorageConfig(database_path=str(db_path)))
    repository = FilingRepository(data_manager)
    repository.bootstrap_issuers_if_empty()
    return data_manager, repository


def _sqlite_tables(db_path: Path) -> set[str]:
    connection = sqlite3.connect(db_path)
    try:
        rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        return {row[0] for row in rows}
    finally:
        connection.close()


def _insert_filing(
    repository: FilingRepository,
    *,
    accession_number: str,
    ticker: str = "NVDA",
    form_type: str = "10-Q",
    filed_at: str = "2026-08-27T16:00:00",
) -> None:
    issuer = repository.get_issuer(ticker)
    assert issuer is not None
    repository.upsert_filing(
        {
            "accession_number": accession_number,
            "ticker": ticker,
            "cik": issuer["cik"],
            "form_type": form_type,
            "filed_at": filed_at,
            "period_of_report": "2026-07-26",
            "primary_doc_url": f"https://www.sec.gov/{accession_number}",
            "items": ["2.02"] if form_type.startswith("8-K") else [],
            "processing_status": "parsed",
        }
    )


def test_data_manager_sqlite_bootstrap_creates_filing_tables(tmp_path: Path):
    db_path = tmp_path / "filing_schema.db"
    manager = DataManager(StorageConfig(database_path=str(db_path)))
    try:
        tables = _sqlite_tables(db_path)
        for table_name in FILING_TABLES:
            assert table_name in tables
        connection = sqlite3.connect(db_path)
        try:
            issuer_count = connection.execute("SELECT COUNT(*) FROM filing_issuers").fetchone()[0]
            tickers = {
                row[0] for row in connection.execute("SELECT ticker FROM filing_issuers").fetchall()
            }
        finally:
            connection.close()
        assert issuer_count == 14
        assert tickers == set(SEED_TICKERS)
    finally:
        manager.close()


def test_filing_schema_postgres_bootstrap_executes_expected_ddl(monkeypatch):
    executed = []
    fake_psycopg = _FakePsycopg(executed)

    monkeypatch.setattr("crypto_news_analyzer.storage.data_manager.psycopg", fake_psycopg)
    monkeypatch.setattr("crypto_news_analyzer.storage.data_manager.dict_row", object())
    monkeypatch.setattr("crypto_news_analyzer.storage.postgres_connection.psycopg", fake_psycopg)

    manager = DataManager(
        StorageConfig(
            backend="postgres",
            database_url="postgresql://user:pass@localhost:5432/db",
            pgvector_dimensions=1536,
        )
    )
    try:
        executed_sql = "\n".join(query for query, _ in executed)
        for table_name in FILING_TABLES:
            assert f"CREATE TABLE IF NOT EXISTS {table_name}" in executed_sql
        assert "items JSONB NOT NULL DEFAULT '[]'::jsonb" in executed_sql
        assert "filer_kind TEXT NOT NULL DEFAULT 'domestic'" in executed_sql
        assert "UNIQUE (ticker, fiscal_year, fiscal_quarter)" in executed_sql
        assert "COALESCE(period_start, DATE '0001-01-01')" in executed_sql
        assert "COALESCE(period_end, DATE '0001-01-01')" in executed_sql
        assert "ON CONFLICT (ticker) DO NOTHING" in executed_sql
    finally:
        manager.close()


def test_filing_schema_postgres_migration_is_additive_only():
    migration_sql = Path("migrations/postgresql/016_filing_schema.sql").read_text(encoding="utf-8")
    for table_name in FILING_TABLES:
        assert f"CREATE TABLE IF NOT EXISTS {table_name}" in migration_sql
    assert "cik TEXT NOT NULL" in migration_sql
    assert "accession_number TEXT PRIMARY KEY" in migration_sql
    assert "COALESCE(period_start, DATE '0001-01-01')" in migration_sql
    assert "COALESCE(period_end, DATE '0001-01-01')" in migration_sql
    assert "JSONB" in migration_sql
    forbidden_tokens = [
        "DROP TABLE",
        "INSERT INTO content_items",
        "ALTER TABLE content_items",
        "TRUNCATE",
    ]
    assert not any(token in migration_sql for token in forbidden_tokens)


def test_issuer_seed_inserts_fourteen_verified_companies(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "issuer_seed.db")
    try:
        issuers = repository.list_issuers()
        assert [row["ticker"] for row in issuers] == sorted(SEED_TICKERS)
        assert len(issuers) == 14
        by_ticker = {row["ticker"]: row for row in issuers}
        assert by_ticker["ANT"]["cik"] == "0002130357"
        assert by_ticker["SPCX"]["cik"] == "0001181412"
        assert by_ticker["NVDA"]["cik"] == "0001045810"
        assert by_ticker["ORCL"]["exchange"] == "NYSE"
        assert by_ticker["NVDA"]["fiscal_year_end"] == "0131"
        assert all(row["filer_kind"] == "domestic" for row in issuers)
        assert all(row["enabled"] is True for row in issuers)
        assert {row["ticker"] for row in SEED_FILING_ISSUERS} == set(SEED_TICKERS)
    finally:
        data_manager.close()


def test_issuer_seed_skips_when_table_is_not_empty(tmp_path: Path):
    db_path = tmp_path / "issuer_seed_existing.db"
    data_manager = DataManager(StorageConfig(database_path=str(db_path)))
    repository = FilingRepository(data_manager)
    try:
        inserted = repository.bootstrap_issuers_if_empty()
        assert inserted is False
        issuers = repository.list_issuers()
        assert [row["ticker"] for row in issuers] == sorted(SEED_TICKERS)
        repository.upsert_issuer(
            {
                "ticker": "CUSTOM",
                "cik": "0000000001",
                "name": "Custom Issuer",
                "exchange": "Nasdaq",
                "filer_kind": "domestic",
                "enabled": True,
                "fiscal_year_end": "1231",
            }
        )
        assert repository.bootstrap_issuers_if_empty() is False
        assert repository.get_issuer("CUSTOM") is not None
        assert len(repository.list_issuers()) == 15
    finally:
        data_manager.close()


def test_issuer_seed_does_not_overwrite_database_after_bootstrap(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "issuer_source_of_truth.db")
    try:
        repository.upsert_issuer(
            {
                "ticker": "NVDA",
                "cik": "0001045810",
                "name": "NVIDIA Corp",
                "exchange": "Nasdaq",
                "filer_kind": "domestic",
                "enabled": False,
                "fiscal_year_end": "0131",
            }
        )
        assert repository.bootstrap_issuers_if_empty() is False
        nvda = repository.get_issuer("NVDA")
        assert nvda is not None
        assert nvda["enabled"] is False
        enabled = repository.list_issuers(enabled_only=True)
        assert "NVDA" not in {row["ticker"] for row in enabled}
        assert len(repository.list_issuers()) == 14
    finally:
        data_manager.close()


def test_issuer_seed_inserts_are_conflict_safe(tmp_path: Path):
    db_path = tmp_path / "issuer_seed_conflict.db"
    data_manager, repository = _build_repository(db_path)
    try:
        connection = sqlite3.connect(db_path)
        try:
            connection.execute("""
                INSERT INTO filing_issuers (
                    ticker, cik, name, exchange, filer_kind, enabled,
                    fiscal_year_end, created_at, updated_at
                )
                VALUES ('NVDA', '0001045810', 'NVIDIA Corp', 'Nasdaq', 'domestic', 1,
                        '0131', '2026-01-01T00:00:00', '2026-01-01T00:00:00')
                ON CONFLICT(ticker) DO NOTHING
                """)
            connection.commit()
            count = connection.execute("SELECT COUNT(*) FROM filing_issuers").fetchone()[0]
        finally:
            connection.close()
        assert count == 14
        assert repository.bootstrap_issuers_if_empty() is False
    finally:
        data_manager.close()


def test_filing_insert_is_idempotent_by_accession(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "filing_idempotent.db")
    try:
        payload = {
            "accession_number": "0001045810-26-000001",
            "ticker": "NVDA",
            "cik": "0001045810",
            "form_type": "8-K",
            "filed_at": "2026-08-27T16:05:00",
            "items": ["2.02"],
        }
        assert repository.insert_filing_if_absent(payload) is True
        assert repository.insert_filing_if_absent(payload) is False
        stored = repository.get_filing("0001045810-26-000001")
        assert stored is not None
        assert stored["items"] == ["2.02"]
        assert (
            repository.insert_filing_if_absent({**payload, "processing_status": "parsed"}) is False
        )
        stored_after_retry = repository.get_filing("0001045810-26-000001")
        assert stored_after_retry is not None
        assert stored_after_retry["processing_status"] == "pending"
        repository.upsert_filing({**payload, "processing_status": "parsed"})
        updated = repository.get_filing("0001045810-26-000001")
        assert updated is not None
        assert updated["processing_status"] == "parsed"
    finally:
        data_manager.close()


def test_persistence_helpers_round_trip_sections_metrics_and_cursors(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "filing_helpers.db")
    try:
        _insert_filing(repository, accession_number="0001045810-26-000010")
        repository.upsert_section(
            {
                "accession_number": "0001045810-26-000010",
                "section_key": "risk_factors",
                "text": "Item 1A risk text",
                "text_hash": "abc123",
            }
        )
        repository.upsert_metric(
            {
                "accession_number": "0001045810-26-000010",
                "metric_key": "revenue",
                "value": 100.5,
                "unit": "USD",
                "period_start": "2026-04-27",
                "period_end": "2026-07-26",
                "basis": "gaap",
                "source": "xbrl",
            }
        )
        repository.upsert_filing_cursor(
            {
                "ticker": "NVDA",
                "form_type": "10-Q",
                "last_accession": "0001045810-26-000010",
                "last_filed_at": "2026-08-27T16:00:00",
            }
        )
        section = repository.get_section("0001045810-26-000010", "risk_factors")
        assert section is not None
        assert section["text_hash"] == "abc123"
        repository.upsert_metric(
            {
                "accession_number": "0001045810-26-000010",
                "metric_key": "revenue",
                "value": 101.0,
                "unit": "USD",
                "period_start": "2026-04-27",
                "period_end": "2026-07-26",
                "basis": "gaap",
                "source": "xbrl",
            }
        )
        metrics = repository.list_metrics("0001045810-26-000010")
        assert len(metrics) == 1
        assert metrics[0]["metric_key"] == "revenue"
        assert metrics[0]["value"] == 101.0
        cursor = repository.get_filing_cursor("NVDA", "10-Q")
        assert cursor is not None
        assert cursor["last_accession"] == "0001045810-26-000010"
        repository.upsert_metric(
            {
                "accession_number": "0001045810-26-000010",
                "metric_key": "eps_diluted",
                "value": 1.01,
                "unit": "USD",
                "basis": "gaap",
                "source": "xbrl",
            }
        )
        repository.upsert_metric(
            {
                "accession_number": "0001045810-26-000010",
                "metric_key": "eps_diluted",
                "value": 1.05,
                "unit": "USD",
                "basis": "gaap",
                "source": "xbrl",
            }
        )
        null_period_metrics = [
            row
            for row in repository.list_metrics("0001045810-26-000010")
            if row["metric_key"] == "eps_diluted"
        ]
        assert len(null_period_metrics) == 1
        assert null_period_metrics[0]["value"] == 1.05
        repository.upsert_metric(
            {
                "accession_number": "0001045810-26-000010",
                "metric_key": "revenue",
                "value": 400.0,
                "unit": "USD",
                "period_start": "2026-01-26",
                "period_end": "2026-07-26",
                "basis": "gaap",
                "source": "xbrl",
            }
        )
        revenue_metrics = [
            row
            for row in repository.list_metrics("0001045810-26-000010")
            if row["metric_key"] == "revenue"
        ]
        assert len(revenue_metrics) == 2
        assert {row["period_start"] for row in revenue_metrics} == {
            "2026-04-27",
            "2026-01-26",
        }
        assert repository.update_filing_processing_status(
            "0001045810-26-000010", "failed", "parse error"
        )
        failed = repository.list_filings_by_status("failed")
        assert failed[0]["error_message"] == "parse error"
    finally:
        data_manager.close()


def test_consensus_snapshot_before_filed_at_ignores_later_rows(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "consensus_before.db")
    try:
        repository.insert_consensus_snapshot(
            {
                "ticker": "NVDA",
                "as_of": "2026-08-20T00:00:00",
                "period_label": "FY2027Q2",
                "eps_avg": 1.01,
                "revenue_avg": 45.0,
                "source": "yfinance",
            }
        )
        repository.insert_consensus_snapshot(
            {
                "ticker": "NVDA",
                "as_of": "2026-08-28T00:00:00",
                "period_label": "FY2027Q2",
                "eps_avg": 1.20,
                "revenue_avg": 50.0,
                "source": "yfinance",
            }
        )
        snapshot = repository.get_consensus_snapshot_before(
            "NVDA",
            "2026-08-27T16:05:00",
            period_label="FY2027Q2",
        )
        assert snapshot is not None
        assert snapshot["eps_avg"] == 1.01
        assert snapshot["as_of"] == "2026-08-20T00:00:00"
    finally:
        data_manager.close()


def test_latest_earnings_comparison_and_risk_diff_queries(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "latest_reads.db")
    try:
        _insert_filing(
            repository,
            accession_number="0001045810-26-000020",
            filed_at="2026-05-28T16:00:00",
        )
        _insert_filing(
            repository,
            accession_number="0001045810-26-000021",
            filed_at="2026-08-27T16:00:00",
        )
        repository.upsert_earnings_comparison(
            {
                "accession_number": "0001045810-26-000020",
                "ticker": "NVDA",
                "metric_key": "eps_adjusted",
                "actual": 0.96,
                "consensus": 0.90,
                "surprise": 0.06,
                "surprise_pct": 6.67,
                "basis": "non_gaap",
                "status": "beat",
            }
        )
        repository.upsert_earnings_comparison(
            {
                "accession_number": "0001045810-26-000021",
                "ticker": "NVDA",
                "metric_key": "revenue",
                "actual": 46.7,
                "consensus": 45.0,
                "surprise": 1.7,
                "surprise_pct": 3.78,
                "basis": "gaap",
                "snapshot_as_of": "2026-08-20T00:00:00",
                "status": "beat",
            }
        )
        repository.upsert_earnings_comparison(
            {
                "accession_number": "0001045810-26-000021",
                "ticker": "NVDA",
                "metric_key": "eps_adjusted",
                "actual": 1.05,
                "consensus": 1.01,
                "surprise": 0.04,
                "surprise_pct": 3.96,
                "basis": "non_gaap",
                "status": "beat",
            }
        )
        latest_comparison = repository.get_latest_earnings_comparison("NVDA")
        assert latest_comparison is not None
        assert latest_comparison["accession_number"] == "0001045810-26-000021"
        assert [row["metric_key"] for row in latest_comparison["metrics"]] == [
            "eps_adjusted",
            "revenue",
        ]

        repository.upsert_risk_diff(
            {
                "ticker": "NVDA",
                "form_type": "10-Q",
                "current_accession": "0001045810-26-000020",
                "prior_accession": "0001045810-26-000010",
                "added": ["old add"],
                "removed": [],
                "changed": [],
                "unchanged_count": 10,
                "baseline_kind": "prior_same_form",
                "status": "complete",
            }
        )
        repository.upsert_risk_diff(
            {
                "ticker": "NVDA",
                "form_type": "10-Q",
                "current_accession": "0001045810-26-000021",
                "prior_accession": "0001045810-26-000020",
                "added": ["new supply risk"],
                "removed": ["retired risk"],
                "changed": [{"from": "a", "to": "b"}],
                "unchanged_count": 12,
                "baseline_kind": "prior_same_form",
                "status": "complete",
            }
        )
        latest_diff = repository.get_latest_risk_diff("NVDA")
        assert latest_diff is not None
        assert latest_diff["current_accession"] == "0001045810-26-000021"
        assert latest_diff["added"] == ["new supply risk"]
        assert repository.get_latest_earnings_comparison("ANT") is None
        assert repository.get_latest_risk_diff("ANT") is None
    finally:
        data_manager.close()


def test_recent_form4_net_buy_sell_and_form144_notices(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "insider_activity.db")
    as_of = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    try:
        _insert_filing(
            repository,
            accession_number="0001045810-26-000030",
            form_type="4",
            filed_at="2026-12-20T10:00:00",
        )
        _insert_filing(
            repository,
            accession_number="0001045810-26-000031",
            form_type="4",
            filed_at="2026-11-01T10:00:00",
        )
        _insert_filing(
            repository,
            accession_number="0001045810-26-000032",
            form_type="144",
            filed_at="2026-12-18T10:00:00",
        )
        repository.upsert_insider_transaction(
            {
                "accession_number": "0001045810-26-000030",
                "ticker": "NVDA",
                "transaction_index": 0,
                "reporter_name": "Jane Insider",
                "officer_title": "CEO",
                "transaction_date": "2026-12-19",
                "transaction_code": "P",
                "shares": 100,
                "price": 10,
                "shares_owned_after": 1000,
                "is_10b51": False,
            }
        )
        repository.upsert_insider_transaction(
            {
                "accession_number": "0001045810-26-000030",
                "ticker": "NVDA",
                "transaction_index": 1,
                "reporter_name": "Jane Insider",
                "officer_title": "CEO",
                "transaction_date": "2026-12-19",
                "transaction_code": "S",
                "shares": 40,
                "price": 12,
                "shares_owned_after": 960,
                "is_10b51": True,
            }
        )
        repository.upsert_insider_transaction(
            {
                "accession_number": "0001045810-26-000030",
                "ticker": "NVDA",
                "transaction_index": 2,
                "reporter_name": "Jane Insider",
                "officer_title": "CEO",
                "transaction_date": "2026-12-19",
                "transaction_code": "M",
                "shares": 5,
                "price": 0,
                "is_10b51": False,
            }
        )
        repository.upsert_insider_transaction(
            {
                "accession_number": "0001045810-26-000031",
                "ticker": "NVDA",
                "transaction_index": 0,
                "reporter_name": "Old Trade",
                "transaction_date": (as_of.date() - timedelta(days=40)).isoformat(),
                "transaction_code": "P",
                "shares": 999,
                "price": 1,
            }
        )
        repository.upsert_form144_notice(
            {
                "accession_number": "0001045810-26-000032",
                "ticker": "NVDA",
                "seller_name": "Jane Insider",
                "relationship": "Officer",
                "shares": 50,
                "market_value": 600,
                "approx_sale_date": "2026-12-22",
                "broker": "Example Broker",
                "filed_at": "2026-12-18T10:00:00",
            }
        )

        activity = repository.get_recent_insider_activity("NVDA", days=30, as_of=as_of)
        assert activity["form4"]["buy_shares"] == 100
        assert activity["form4"]["sell_shares"] == 40
        assert activity["form4"]["net_shares"] == 60
        assert activity["form4"]["net_value"] == 100 * 10 - 40 * 12
        assert activity["form4"]["transaction_count"] == 3
        assert len(activity["form144_notices"]) == 1
        assert activity["form144_notices"][0]["broker"] == "Example Broker"
    finally:
        data_manager.close()


def test_transcript_lookup_by_fiscal_quarter(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "transcript.db")
    try:
        repository.upsert_transcript(
            {
                "ticker": "NVDA",
                "fiscal_year": 2027,
                "fiscal_quarter": 1,
                "source": "equibles",
                "call_date": "2026-05-28",
                "full_text": "Operator: welcome",
                "speakers": [{"speaker": "CEO", "text": "Hello"}],
                "status": "available",
            }
        )
        transcript = repository.get_transcript("NVDA", 2027, 1)
        assert transcript is not None
        assert transcript["full_text"] == "Operator: welcome"
        assert transcript["speakers"][0]["speaker"] == "CEO"
        assert repository.get_transcript("NVDA", 2027, 2) is None
        repository.upsert_transcript(
            {
                "ticker": "NVDA",
                "fiscal_year": 2027,
                "fiscal_quarter": 1,
                "source": "alphavantage",
                "full_text": "updated",
                "speakers": [],
                "status": "available",
            }
        )
        updated = repository.get_transcript("NVDA", 2027, 1)
        assert updated is not None
        assert updated["full_text"] == "updated"
        assert updated["source"] == "alphavantage"
    finally:
        data_manager.close()


def test_filing_repository_does_not_call_live_sec(tmp_path: Path, monkeypatch):
    blocked = Mock(side_effect=AssertionError("live SEC calls are forbidden in unit tests"))
    monkeypatch.setattr("urllib.request.urlopen", blocked)
    data_manager, repository = _build_repository(tmp_path / "no_live_sec.db")
    try:
        assert len(repository.list_issuers()) == 14
        blocked.assert_not_called()
    finally:
        data_manager.close()
