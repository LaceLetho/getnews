from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

from crypto_news_analyzer.filings.compare import EarningsComparer
from crypto_news_analyzer.filings.consensus import ConsensusSnapshotter
from crypto_news_analyzer.filings.nasdaq_check import (
    NASDAQ_FORECAST_URL,
    NasdaqConsensusChecker,
)
from crypto_news_analyzer.filings.yfinance_client import YFinanceConsensusClient
from crypto_news_analyzer.models import StorageConfig
from crypto_news_analyzer.storage.data_manager import DataManager
from crypto_news_analyzer.storage.filing_repository import FilingRepository

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "consensus"
NVDA_ACCESSION = "0001045810-26-000200"
TENQ_ACCESSION = "0001045810-26-000150"
TENK_ACCESSION = "0001045810-26-000090"
OTHER_8K_ACCESSION = "0001045810-26-000201"
SIXK_ACCESSION = "0001045810-26-000301"
FORM4_ACCESSION = "0001045810-26-000210"


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeTicker:
    def __init__(self, payload: Dict[str, Any], error: Optional[Exception] = None):
        self._payload = payload
        self._error = error
        self.calls = 0

    def get_earnings_estimate(self, as_dict: bool = False, methodology: Optional[str] = None):
        self._raise_if_needed()
        return self._payload.get("earnings_estimate") or {}

    def get_revenue_estimate(self, as_dict: bool = False):
        self._raise_if_needed()
        return self._payload.get("revenue_estimate") or {}

    def get_calendar(self) -> Dict[str, Any]:
        self._raise_if_needed()
        calendar = dict(self._payload.get("calendar") or {})
        raw_dates = calendar.get("Earnings Date") or []
        calendar["Earnings Date"] = [
            date.fromisoformat(item) if isinstance(item, str) else item for item in raw_dates
        ]
        return calendar

    def _raise_if_needed(self) -> None:
        self.calls += 1
        if self._error is not None:
            raise self._error


def _load_json(name: str) -> Dict[str, Any]:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def _build_repository(db_path: Path) -> tuple[DataManager, FilingRepository]:
    data_manager = DataManager(StorageConfig(database_path=str(db_path)))
    repository = FilingRepository(data_manager)
    repository.bootstrap_issuers_if_empty()
    for issuer in repository.list_issuers():
        issuer["enabled"] = issuer["ticker"] == "NVDA"
        repository.upsert_issuer(issuer)
    return data_manager, repository


def _client_for(
    payload: Dict[str, Any], error: Optional[Exception] = None
) -> YFinanceConsensusClient:
    clock = FakeClock()
    ticker = FakeTicker(payload, error=error)
    return YFinanceConsensusClient(
        ticker_factory=lambda _symbol: ticker,
        sleeper=clock.sleep,
        clock=clock.monotonic,
    )


def _insert_filing(
    repository: FilingRepository,
    *,
    accession_number: str,
    form_type: str,
    filed_at: str,
    items: Optional[list] = None,
    period_of_report: str = "2026-07-26",
    processing_status: str = "processed",
) -> None:
    issuer = repository.get_issuer("NVDA")
    assert issuer is not None
    repository.upsert_filing(
        {
            "accession_number": accession_number,
            "ticker": "NVDA",
            "cik": issuer["cik"],
            "form_type": form_type,
            "filed_at": filed_at,
            "period_of_report": period_of_report,
            "primary_doc_url": f"https://www.sec.gov/{accession_number}",
            "items": items or [],
            "processing_status": processing_status,
        }
    )


def _insert_metric(
    repository: FilingRepository,
    accession_number: str,
    metric_key: str,
    value: Optional[float],
    *,
    basis: str,
    source: str,
    period_end: Optional[str] = "2026-07-26",
    unit: Optional[str] = "USD",
    period_start: Optional[str] = None,
) -> None:
    repository.upsert_metric(
        {
            "accession_number": accession_number,
            "metric_key": metric_key,
            "value": value,
            "unit": unit,
            "period_start": period_start,
            "period_end": period_end,
            "basis": basis,
            "source": source,
        }
    )


def test_yfinance_client_reads_fixture_estimates_without_live_yahoo():
    client = _client_for(_load_json("nvda_yfinance.json"))
    result = client.fetch_consensus("NVDA")
    assert result.status == "ok"
    by_label = {period.period_label: period for period in result.periods}
    assert by_label["0q"].eps_avg == 1.01
    assert by_label["0q"].revenue_avg == 45000000000
    assert by_label["0y"].eps_avg == 4.2
    assert result.next_earnings_date == date(2026, 8, 27)


def test_empty_yfinance_table_is_not_a_request_failure():
    client = _client_for(_load_json("empty_yfinance.json"))
    result = client.fetch_consensus("ANT")
    assert result.status == "empty"
    assert result.periods == []
    assert result.failed is False


def test_failed_yfinance_fetch_does_not_overwrite_older_snapshot(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "failed_fetch.db")
    try:
        repository.insert_consensus_snapshot(
            {
                "ticker": "NVDA",
                "as_of": "2026-08-20T00:00:00",
                "period_label": "0q",
                "eps_avg": 1.01,
                "revenue_avg": 45.0,
                "source": "yfinance",
            }
        )
        snapshotter = ConsensusSnapshotter(
            repository,
            _client_for({}, error=RuntimeError("yahoo unavailable")),
            now_fn=lambda: datetime(2026, 8, 27, 12, 0, tzinfo=timezone.utc),
        )
        result = snapshotter.snapshot_enabled_issuers()
        assert result.failed == 1
        latest = repository.get_latest_consensus_snapshot("NVDA")
        assert latest is not None
        assert latest["as_of"] == "2026-08-20T00:00:00"
        assert latest["eps_avg"] == 1.01
        assert repository.count_consensus_snapshots("NVDA") == 1
    finally:
        data_manager.close()


def test_empty_table_stores_marker_and_is_distinct_from_failure(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "empty_table.db")
    try:
        snapshotter = ConsensusSnapshotter(
            repository,
            _client_for(_load_json("empty_yfinance.json")),
            now_fn=lambda: datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc),
        )
        result = snapshotter.snapshot_enabled_issuers()
        assert result.empty == 1
        assert result.failed == 0
        latest = repository.get_latest_consensus_snapshot("NVDA")
        assert latest is not None
        assert latest["eps_avg"] is None
        assert latest["revenue_avg"] is None
        assert latest["source"] == "yfinance"
    finally:
        data_manager.close()


def test_snapshot_runs_at_most_once_per_day_outside_pre_filing_window(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "daily.db")
    try:
        payload = _load_json("nvda_yfinance.json")
        payload["calendar"]["Earnings Date"] = ["2026-09-30"]
        now = datetime(2026, 8, 20, 9, 0, tzinfo=timezone.utc)
        snapshotter = ConsensusSnapshotter(
            repository,
            _client_for(payload),
            now_fn=lambda: now,
        )
        first = snapshotter.snapshot_enabled_issuers()
        second = snapshotter.snapshot_enabled_issuers()
        assert first.snapshotted == 1
        assert second.skipped == 1
        assert repository.count_consensus_snapshots("NVDA") == 4
    finally:
        data_manager.close()


def test_pre_filing_window_allows_denser_same_day_snapshot(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "dense.db")
    clock = {"now": datetime(2026, 8, 20, 9, 0, tzinfo=timezone.utc)}
    try:
        snapshotter = ConsensusSnapshotter(
            repository,
            _client_for(_load_json("nvda_yfinance.json")),
            now_fn=lambda: clock["now"],
        )
        first = snapshotter.snapshot_enabled_issuers()
        clock["now"] = datetime(2026, 8, 20, 15, 0, tzinfo=timezone.utc)
        second = snapshotter.snapshot_enabled_issuers()
        assert first.snapshotted == 1
        assert second.snapshotted == 1
        assert repository.count_consensus_snapshots("NVDA") == 8
    finally:
        data_manager.close()


def test_past_earnings_date_falls_back_to_daily_cadence(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "past_earnings.db")
    clock = {"now": datetime(2026, 8, 20, 9, 0, tzinfo=timezone.utc)}
    try:
        payload = _load_json("nvda_yfinance.json")
        payload["calendar"]["Earnings Date"] = ["2026-08-10"]
        snapshotter = ConsensusSnapshotter(
            repository,
            _client_for(payload),
            now_fn=lambda: clock["now"],
        )
        first = snapshotter.snapshot_enabled_issuers()
        clock["now"] = datetime(2026, 8, 20, 15, 0, tzinfo=timezone.utc)
        second = snapshotter.snapshot_enabled_issuers()
        assert first.snapshotted == 1
        assert second.skipped == 1
        assert repository.count_consensus_snapshots("NVDA") == 4
    finally:
        data_manager.close()


def test_nasdaq_check_uses_fixture_json_and_does_not_replace_yfinance(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "nasdaq.db")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        expected = NASDAQ_FORECAST_URL.format(ticker="nvda")
        if str(request.url) != expected:
            raise AssertionError(f"unexpected Nasdaq URL in unit test: {request.url}")
        return httpx.Response(200, json=_load_json("nvda_nasdaq_mismatch.json"))

    try:
        snapshotter = ConsensusSnapshotter(
            repository,
            _client_for(_load_json("nvda_yfinance.json")),
            nasdaq_checker=NasdaqConsensusChecker(transport=httpx.MockTransport(handler)),
            now_fn=lambda: datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc),
        )
        result = snapshotter.snapshot_enabled_issuers()
        latest = repository.get_consensus_snapshot_before(
            "NVDA",
            "2026-08-21T00:00:00",
            period_label="0q",
        )
        assert result.nasdaq_mismatches == 1
        assert latest is not None
        assert latest["eps_avg"] == 1.01
        assert latest["source"] == "yfinance"
        assert seen
    finally:
        data_manager.close()


def test_compare_prefers_adjusted_eps_and_pre_filing_snapshot(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "compare_adjusted.db")
    try:
        repository.insert_consensus_snapshot(
            {
                "ticker": "NVDA",
                "as_of": "2026-08-20T00:00:00",
                "period_label": "0q",
                "eps_avg": 1.01,
                "revenue_avg": 45.0,
                "source": "yfinance",
            }
        )
        repository.insert_consensus_snapshot(
            {
                "ticker": "NVDA",
                "as_of": "2026-08-28T00:00:00",
                "period_label": "0q",
                "eps_avg": 1.20,
                "revenue_avg": 50.0,
                "source": "yfinance",
            }
        )
        _insert_filing(
            repository,
            accession_number=NVDA_ACCESSION,
            form_type="8-K",
            filed_at="2026-08-27T16:05:00",
            items=["2.02"],
        )
        _insert_metric(
            repository,
            NVDA_ACCESSION,
            "revenue",
            46.7,
            basis="gaap",
            source="exhibit",
        )
        _insert_metric(
            repository,
            NVDA_ACCESSION,
            "eps_diluted",
            0.81,
            basis="gaap",
            source="exhibit",
        )
        _insert_metric(
            repository,
            NVDA_ACCESSION,
            "eps_adjusted",
            1.05,
            basis="non_gaap",
            source="exhibit",
        )
        comparer = EarningsComparer(repository)
        rows = comparer.compare_filing(repository.get_filing(NVDA_ACCESSION))
        by_key = {row["metric_key"]: row for row in rows}
        assert by_key["eps_adjusted"]["consensus"] == 1.01
        assert by_key["eps_adjusted"]["snapshot_as_of"] == "2026-08-20T00:00:00"
        assert by_key["eps_adjusted"]["status"] == "beat"
        assert by_key["revenue"]["status"] == "beat"
        stored = repository.list_earnings_comparisons(NVDA_ACCESSION)
        assert {row["metric_key"] for row in stored} == {"eps_adjusted", "revenue"}
    finally:
        data_manager.close()


def test_compare_falls_back_to_diluted_eps_and_marks_inline(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "compare_inline.db")
    try:
        repository.insert_consensus_snapshot(
            {
                "ticker": "NVDA",
                "as_of": "2026-08-20T00:00:00",
                "period_label": "0q",
                "eps_avg": 1.00,
                "revenue_avg": 100.0,
                "source": "yfinance",
            }
        )
        _insert_filing(
            repository,
            accession_number=TENQ_ACCESSION,
            form_type="10-Q",
            filed_at="2026-08-27T16:05:00",
        )
        _insert_metric(
            repository,
            TENQ_ACCESSION,
            "revenue",
            100.4,
            basis="gaap",
            source="xbrl",
        )
        _insert_metric(
            repository,
            TENQ_ACCESSION,
            "eps_diluted",
            1.005,
            basis="gaap",
            source="xbrl",
        )
        rows = EarningsComparer(repository).compare_filing(repository.get_filing(TENQ_ACCESSION))
        by_key = {row["metric_key"]: row for row in rows}
        assert by_key["eps_diluted"]["status"] == "inline"
        assert by_key["revenue"]["status"] == "inline"
    finally:
        data_manager.close()


def test_compare_marks_miss_no_consensus_and_no_actual(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "compare_status.db")
    try:
        repository.insert_consensus_snapshot(
            {
                "ticker": "NVDA",
                "as_of": "2026-08-20T00:00:00",
                "period_label": "0q",
                "eps_avg": 1.10,
                "revenue_avg": 50.0,
                "source": "yfinance",
            }
        )
        _insert_filing(
            repository,
            accession_number=TENQ_ACCESSION,
            form_type="10-Q",
            filed_at="2026-08-27T16:05:00",
        )
        _insert_metric(
            repository,
            TENQ_ACCESSION,
            "eps_diluted",
            0.90,
            basis="gaap",
            source="companyfacts",
        )
        rows = EarningsComparer(repository).compare_filing(repository.get_filing(TENQ_ACCESSION))
        by_key = {row["metric_key"]: row for row in rows}
        assert by_key["eps_diluted"]["status"] == "miss"
        assert by_key["revenue"]["status"] == "no_actual"

        _insert_filing(
            repository,
            accession_number=NVDA_ACCESSION,
            form_type="8-K",
            filed_at="2026-08-10T16:05:00",
            items=["2.02"],
        )
        _insert_metric(
            repository,
            NVDA_ACCESSION,
            "revenue",
            40.0,
            basis="gaap",
            source="exhibit",
        )
        early_rows = EarningsComparer(repository).compare_filing(
            repository.get_filing(NVDA_ACCESSION)
        )
        early = {row["metric_key"]: row for row in early_rows}
        assert early["revenue"]["status"] == "no_consensus"
        assert early["revenue"]["actual"] == 40.0
        assert early["eps_diluted"]["status"] == "no_actual"
    finally:
        data_manager.close()


def test_compare_uses_annual_snapshot_for_10k_and_skips_non_earnings(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "compare_forms.db")
    try:
        repository.insert_consensus_snapshot(
            {
                "ticker": "NVDA",
                "as_of": "2026-03-01T00:00:00",
                "period_label": "0q",
                "eps_avg": 0.80,
                "revenue_avg": 30.0,
                "source": "yfinance",
            }
        )
        repository.insert_consensus_snapshot(
            {
                "ticker": "NVDA",
                "as_of": "2026-03-01T00:00:00",
                "period_label": "0y",
                "eps_avg": 3.90,
                "revenue_avg": 160.0,
                "source": "yfinance",
            }
        )
        _insert_filing(
            repository,
            accession_number=TENK_ACCESSION,
            form_type="10-K",
            filed_at="2026-03-15T16:00:00",
            period_of_report="2026-01-25",
        )
        _insert_metric(
            repository,
            TENK_ACCESSION,
            "revenue",
            165.0,
            basis="gaap",
            source="xbrl",
            period_end="2026-01-25",
        )
        _insert_metric(
            repository,
            TENK_ACCESSION,
            "eps_diluted",
            4.10,
            basis="gaap",
            source="xbrl",
            period_end="2026-01-25",
        )
        _insert_filing(
            repository,
            accession_number=OTHER_8K_ACCESSION,
            form_type="8-K",
            filed_at="2026-03-16T16:00:00",
            items=["5.02"],
        )
        _insert_filing(
            repository,
            accession_number=FORM4_ACCESSION,
            form_type="4",
            filed_at="2026-03-17T16:00:00",
        )
        _insert_filing(
            repository,
            accession_number=SIXK_ACCESSION,
            form_type="6-K",
            filed_at="2026-03-18T16:00:00",
        )
        repository.upsert_section(
            {
                "accession_number": SIXK_ACCESSION,
                "section_key": "earnings_release",
                "text": "Quarterly results and earnings",
                "text_hash": "abc",
            }
        )
        _insert_metric(
            repository,
            SIXK_ACCESSION,
            "eps_adjusted",
            0.82,
            basis="non_gaap",
            source="exhibit",
        )
        result = EarningsComparer(repository).compare_processed_filings()
        assert TENK_ACCESSION in result.compared_accessions
        assert SIXK_ACCESSION in result.compared_accessions
        assert OTHER_8K_ACCESSION not in result.compared_accessions
        assert FORM4_ACCESSION not in result.compared_accessions
        tenk = {
            row["metric_key"]: row for row in repository.list_earnings_comparisons(TENK_ACCESSION)
        }
        assert tenk["eps_diluted"]["consensus"] == 3.90
        sixk = {
            row["metric_key"]: row for row in repository.list_earnings_comparisons(SIXK_ACCESSION)
        }
        assert sixk["eps_adjusted"]["status"] == "beat"
    finally:
        data_manager.close()


def test_inline_threshold_is_configurable(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "inline_cfg.db")
    try:
        repository.insert_consensus_snapshot(
            {
                "ticker": "NVDA",
                "as_of": "2026-08-20T00:00:00",
                "period_label": "0q",
                "eps_avg": 1.00,
                "revenue_avg": 100.0,
                "source": "yfinance",
            }
        )
        _insert_filing(
            repository,
            accession_number=TENQ_ACCESSION,
            form_type="10-Q",
            filed_at="2026-08-27T16:05:00",
        )
        _insert_metric(
            repository,
            TENQ_ACCESSION,
            "eps_diluted",
            1.015,
            basis="gaap",
            source="xbrl",
        )
        _insert_metric(
            repository,
            TENQ_ACCESSION,
            "revenue",
            101.5,
            basis="gaap",
            source="xbrl",
        )
        default_rows = EarningsComparer(repository).compare_filing(
            repository.get_filing(TENQ_ACCESSION)
        )
        default_eps = next(row for row in default_rows if row["metric_key"] == "eps_diluted")
        assert default_eps["status"] == "beat"
        wide_rows = EarningsComparer(repository, inline_surprise_pct=2.0).compare_filing(
            repository.get_filing(TENQ_ACCESSION)
        )
        wide_eps = next(row for row in wide_rows if row["metric_key"] == "eps_diluted")
        assert wide_eps["status"] == "inline"
    finally:
        data_manager.close()


def test_quarterly_filing_does_not_fall_back_to_annual_consensus(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "no_period_fallback.db")
    try:
        repository.insert_consensus_snapshot(
            {
                "ticker": "NVDA",
                "as_of": "2026-08-20T00:00:00",
                "period_label": "0y",
                "eps_avg": 4.20,
                "revenue_avg": 180.0,
                "source": "yfinance",
            }
        )
        _insert_filing(
            repository,
            accession_number=TENQ_ACCESSION,
            form_type="10-Q",
            filed_at="2026-08-27T16:05:00",
        )
        _insert_metric(
            repository,
            TENQ_ACCESSION,
            "revenue",
            46.7,
            basis="gaap",
            source="xbrl",
        )
        _insert_metric(
            repository,
            TENQ_ACCESSION,
            "eps_diluted",
            1.05,
            basis="gaap",
            source="xbrl",
            unit="USD/share",
        )
        rows = EarningsComparer(repository).compare_filing(repository.get_filing(TENQ_ACCESSION))
        by_key = {row["metric_key"]: row for row in rows}
        assert by_key["eps_diluted"]["status"] == "no_consensus"
        assert by_key["eps_diluted"]["consensus"] is None
        assert by_key["revenue"]["status"] == "no_consensus"
        assert by_key["revenue"]["actual"] == 46.7
    finally:
        data_manager.close()


def test_newer_empty_marker_supersedes_older_quarterly_snapshot(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "empty_supersedes.db")
    try:
        repository.insert_consensus_snapshot(
            {
                "ticker": "NVDA",
                "as_of": "2026-08-20T00:00:00",
                "period_label": "0q",
                "eps_avg": 1.01,
                "revenue_avg": 45.0,
                "source": "yfinance",
            }
        )
        repository.insert_consensus_snapshot(
            {
                "ticker": "NVDA",
                "as_of": "2026-08-26T12:00:00",
                "period_label": None,
                "eps_avg": None,
                "revenue_avg": None,
                "source": "yfinance",
            }
        )
        _insert_filing(
            repository,
            accession_number=NVDA_ACCESSION,
            form_type="8-K",
            filed_at="2026-08-27T16:05:00",
            items=["2.02"],
            period_of_report="2026-08-26",
        )
        _insert_metric(
            repository,
            NVDA_ACCESSION,
            "revenue",
            46.7,
            basis="gaap",
            source="exhibit",
            period_end="2026-07-26",
        )
        _insert_metric(
            repository,
            NVDA_ACCESSION,
            "eps_adjusted",
            1.05,
            basis="non_gaap",
            source="exhibit",
            period_end="2026-07-26",
            unit="USD/share",
        )
        rows = EarningsComparer(repository).compare_filing(repository.get_filing(NVDA_ACCESSION))
        by_key = {row["metric_key"]: row for row in rows}
        assert by_key["eps_adjusted"]["status"] == "no_consensus"
        assert by_key["eps_adjusted"]["consensus"] is None
        assert by_key["revenue"]["status"] == "no_consensus"
        assert by_key["revenue"]["snapshot_as_of"] is None
    finally:
        data_manager.close()


def test_compare_uses_metric_period_end_and_reported_unit_not_announcement_date(
    tmp_path: Path,
):
    data_manager, repository = _build_repository(tmp_path / "period_unit.db")
    try:
        repository.insert_consensus_snapshot(
            {
                "ticker": "NVDA",
                "as_of": "2026-08-20T00:00:00",
                "period_label": "0q",
                "eps_avg": 1.01,
                "revenue_avg": 45.0,
                "source": "yfinance",
            }
        )
        _insert_filing(
            repository,
            accession_number=NVDA_ACCESSION,
            form_type="8-K",
            filed_at="2026-08-27T16:05:00",
            items=["2.02"],
            period_of_report="2026-08-26",
        )
        _insert_metric(
            repository,
            NVDA_ACCESSION,
            "revenue",
            12.0,
            basis="gaap",
            source="exhibit",
            period_end="2026-04-26",
            unit="EUR",
        )
        _insert_metric(
            repository,
            NVDA_ACCESSION,
            "revenue",
            46.7,
            basis="gaap",
            source="exhibit",
            period_end="2026-07-26",
            unit="EUR",
        )
        _insert_metric(
            repository,
            NVDA_ACCESSION,
            "eps_adjusted",
            1.05,
            basis="non_gaap",
            source="exhibit",
            period_end="2026-07-26",
            unit="EUR/share",
        )
        metrics = {
            (row["metric_key"], str(row.get("period_end") or "")[:10]): row
            for row in repository.list_metrics(NVDA_ACCESSION)
        }
        assert metrics[("revenue", "2026-07-26")]["unit"] == "EUR"
        assert metrics[("eps_adjusted", "2026-07-26")]["unit"] == "EUR/share"
        rows = EarningsComparer(repository).compare_filing(repository.get_filing(NVDA_ACCESSION))
        by_key = {row["metric_key"]: row for row in rows}
        assert by_key["revenue"]["actual"] == 46.7
        assert by_key["revenue"]["consensus"] == 45.0
        assert by_key["revenue"]["status"] == "beat"
        assert by_key["eps_adjusted"]["actual"] == 1.05
        filing = repository.get_filing(NVDA_ACCESSION)
        assert filing is not None
        assert str(filing["period_of_report"])[:10] == "2026-08-26"
        assert str(filing["period_of_report"])[:10] != "2026-07-26"
    finally:
        data_manager.close()
