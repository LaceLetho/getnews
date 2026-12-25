from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from crypto_news_analyzer.domain.models import IngestionJobStatus
from crypto_news_analyzer.execution_coordinator import MainController
from crypto_news_analyzer.filings.edgar_client import (
    EdgarClient,
    accession_directory_url,
    filing_index_url,
    load_backfill_days,
    submissions_url,
)
from crypto_news_analyzer.filings.fiscal import resolve_filing_fiscal_period
from crypto_news_analyzer.filings.stage import (
    STAGE_ORDER,
    FilingIngestionStage,
    FilingStageResult,
    load_filings_enabled,
)
from crypto_news_analyzer.filings.transcript_clients import EquiblesClient
from crypto_news_analyzer.filings.transcripts import TranscriptFetcher
from crypto_news_analyzer.filings.yfinance_client import YFinanceConsensusClient
from crypto_news_analyzer.models import StorageConfig
from crypto_news_analyzer.storage.data_manager import DataManager
from crypto_news_analyzer.storage.filing_repository import FilingRepository
from crypto_news_analyzer.storage.repositories import SQLiteIngestionRepository

EDGAR_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "edgar"
FILING_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "filings"
CONSENSUS_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "consensus"
TRANSCRIPT_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "transcripts"
IDENTITY = "Getnews Filings filings@example.com"
NVDA_CIK = "0001045810"
ANT_CIK = "0002130357"
NVDA_8K = "0001045810-26-000200"
BROKEN_8K = "0001045810-26-000299"
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeTicker:
    def __init__(self, payload: Dict[str, Any]):
        self._payload = payload

    def get_earnings_estimate(self, as_dict: bool = False, methodology: Optional[str] = None):
        return self._payload.get("earnings_estimate") or {}

    def get_revenue_estimate(self, as_dict: bool = False):
        return self._payload.get("revenue_estimate") or {}

    def get_calendar(self) -> Dict[str, Any]:
        calendar = dict(self._payload.get("calendar") or {})
        raw_dates = calendar.get("Earnings Date") or []
        calendar["Earnings Date"] = [
            date.fromisoformat(item) if isinstance(item, str) else item for item in raw_dates
        ]
        return calendar


class RecordingCalls:
    def __init__(self) -> None:
        self.order: list[str] = []


def _load_json(directory: Path, name: str) -> Dict[str, Any]:
    return json.loads((directory / name).read_text(encoding="utf-8"))


def _read(directory: Path, name: str) -> str:
    return (directory / name).read_text(encoding="utf-8")


def _build_repository(db_path: Path) -> tuple[DataManager, FilingRepository]:
    data_manager = DataManager(StorageConfig(database_path=str(db_path)))
    repository = FilingRepository(data_manager)
    repository.bootstrap_issuers_if_empty()
    return data_manager, repository


def _enable_only(repository: FilingRepository, tickers: Iterable[str]) -> None:
    wanted = {ticker.upper() for ticker in tickers}
    for issuer in repository.list_issuers():
        issuer["enabled"] = issuer["ticker"] in wanted
        repository.upsert_issuer(issuer)


def _yfinance_client() -> YFinanceConsensusClient:
    clock = FakeClock()
    payload = _load_json(CONSENSUS_DIR, "nvda_yfinance.json")
    payload["calendar"]["Earnings Date"] = ["2027-02-25"]
    ticker = FakeTicker(payload)
    return YFinanceConsensusClient(
        ticker_factory=lambda _symbol: ticker,
        sleeper=clock.sleep,
        clock=clock.monotonic,
    )


def _edgar_routes(*, include_broken: bool = False) -> Dict[str, Any]:
    submissions = _load_json(EDGAR_DIR, "nvda_wire_submissions.json")
    if include_broken:
        recent = submissions["filings"]["recent"]
        recent["accessionNumber"].append(BROKEN_8K)
        recent["filingDate"].append("2026-12-11")
        recent["reportDate"].append("2026-12-11")
        recent["acceptanceDateTime"].append("2026-12-11T16:00:00.000Z")
        recent["form"].append("8-K")
        recent["items"].append("8.01")
        recent["primaryDocument"].append("missing.htm")
    routes: Dict[str, Any] = {
        submissions_url(NVDA_CIK): submissions,
        f"{accession_directory_url(NVDA_CIK, NVDA_8K)}nvda-8k.htm": _read(
            FILING_DIR, "nvda_8k.html"
        ),
        filing_index_url(NVDA_CIK, NVDA_8K): _load_json(FILING_DIR, "nvda_8k_index.json"),
        f"{accession_directory_url(NVDA_CIK, NVDA_8K)}ex991.htm": _read(
            FILING_DIR, "nvda_8k_ex991.html"
        ),
        submissions_url(ANT_CIK): httpx.Response(500, json={"error": "unavailable"}),
    }
    return routes


def _sec_handler(routes: Dict[str, Any]):
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host or ""
        url = str(request.url)
        if host.endswith("sec.gov"):
            if url not in routes:
                raise AssertionError(f"unexpected SEC URL in unit test: {url}")
            payload = routes[url]
            if isinstance(payload, httpx.Response):
                return payload
            if isinstance(payload, dict):
                return httpx.Response(200, json=payload)
            return httpx.Response(200, text=str(payload))
        if host == "api.equibles.com":
            parsed = urlparse(url)
            query = parse_qs(parsed.query)
            offset = int((query.get("offset") or ["0"])[0])
            if offset == 0:
                return httpx.Response(
                    200,
                    json=_load_json(TRANSCRIPT_DIR, "nvda_fy2027_q1_speakers_page1.json"),
                    headers={"X-RateLimit-Remaining": "90"},
                )
            return httpx.Response(
                200,
                json=_load_json(TRANSCRIPT_DIR, "nvda_fy2027_q1_speakers_page2.json"),
                headers={"X-RateLimit-Remaining": "89"},
            )
        raise AssertionError(f"forbidden live host in unit test: {url}")

    return handler


def _edgar_client(transport: httpx.BaseTransport) -> EdgarClient:
    clock = FakeClock()
    return EdgarClient(
        IDENTITY,
        transport=transport,
        sleeper=clock.sleep,
        clock=clock.monotonic,
    )


def _stage(
    repository: FilingRepository,
    transport: httpx.BaseTransport,
    *,
    edgar_client: Optional[EdgarClient] = None,
) -> FilingIngestionStage:
    client = edgar_client if edgar_client is not None else _edgar_client(transport)
    return FilingIngestionStage(
        repository,
        edgar_client=client,
        yfinance_client=_yfinance_client(),
        enable_nasdaq_check=False,
        transcript_fetcher=TranscriptFetcher(
            repository,
            equibles_client=EquiblesClient("eq_test", transport=transport),
            alphavantage_client=None,
            clock=lambda: NOW,
        ),
        backfill_days=90,
    )


def _insert_pre_filing_snapshot(repository: FilingRepository) -> None:
    repository.insert_consensus_snapshot(
        {
            "ticker": "NVDA",
            "as_of": "2026-12-09T12:00:00",
            "period_label": "0q",
            "fiscal_period_end": "2026-10-26",
            "eps_avg": 0.70,
            "revenue_avg": 28000000000,
            "source": "yfinance",
        }
    )


def test_filings_enabled_defaults_true_and_backfill_defaults_90(monkeypatch):
    monkeypatch.delenv("FILINGS_ENABLED", raising=False)
    monkeypatch.delenv("FILING_BACKFILL_DAYS", raising=False)
    assert load_filings_enabled() is True
    assert load_backfill_days() == 90
    monkeypatch.setenv("FILINGS_ENABLED", "false")
    assert load_filings_enabled() is False


def test_stage_fixture_round_polls_parses_compares_and_fetches_transcripts(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("EDGAR_IDENTITY", IDENTITY)
    monkeypatch.setenv("EQUIBLES_API_KEY", "eq_test")
    data_manager, repository = _build_repository(tmp_path / "stage.db")
    try:
        _enable_only(repository, ["NVDA"])
        _insert_pre_filing_snapshot(repository)
        transport = httpx.MockTransport(_sec_handler(_edgar_routes()))
        result = _stage(repository, transport).run()

        assert result.stage_order == list(STAGE_ORDER)
        assert result.filings == 1
        assert result.filings_parsed == 1
        assert result.comparisons == 1
        assert result.transcripts == 1
        filing = repository.get_filing(NVDA_8K)
        assert filing is not None
        assert filing["processing_status"] == "processed"
        comparisons = repository.list_earnings_comparisons(NVDA_8K)
        assert comparisons
        assert any(row["status"] in {"beat", "miss", "inline"} for row in comparisons)
        fiscal_year, fiscal_quarter = resolve_filing_fiscal_period(
            filing,
            "0131",
            repository.list_metrics(NVDA_8K),
        )
        transcript = repository.get_transcript("NVDA", fiscal_year, fiscal_quarter)
        assert transcript is not None
        assert transcript["status"] == "available"
        snapshots = repository.count_consensus_snapshots("NVDA")
        assert snapshots >= 1
    finally:
        data_manager.close()


def test_stage_second_round_does_not_duplicate_accession(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("EDGAR_IDENTITY", IDENTITY)
    data_manager, repository = _build_repository(tmp_path / "idempotent.db")
    try:
        _enable_only(repository, ["NVDA"])
        _insert_pre_filing_snapshot(repository)
        transport = httpx.MockTransport(_sec_handler(_edgar_routes()))
        stage = _stage(repository, transport)
        first = stage.run()
        second = stage.run()
        assert first.filings == 1
        assert second.filings == 0
        assert repository.get_filing(NVDA_8K) is not None
        assert len(repository.list_filings_for_ticker("NVDA")) == 1
    finally:
        data_manager.close()


def test_one_issuer_and_one_filing_failure_do_not_block_others(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("EDGAR_IDENTITY", IDENTITY)
    data_manager, repository = _build_repository(tmp_path / "isolation.db")
    try:
        _enable_only(repository, ["NVDA", "ANT"])
        _insert_pre_filing_snapshot(repository)
        transport = httpx.MockTransport(_sec_handler(_edgar_routes(include_broken=True)))
        result = _stage(repository, transport).run()
        assert result.issuer_errors >= 1
        assert result.filings_parsed == 1
        assert result.filings_parse_failed >= 1
        assert repository.get_filing(NVDA_8K)["processing_status"] == "processed"
        broken = repository.get_filing(BROKEN_8K)
        assert broken is not None
        assert broken["processing_status"] == "failed"
    finally:
        data_manager.close()


def test_missing_edgar_identity_skips_poll_parse_but_still_snapshots(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("EDGAR_IDENTITY", raising=False)
    data_manager, repository = _build_repository(tmp_path / "identity.db")
    try:
        _enable_only(repository, ["NVDA"])
        stage = FilingIngestionStage(
            repository,
            yfinance_client=_yfinance_client(),
            enable_nasdaq_check=False,
            transcript_fetcher=TranscriptFetcher(
                repository,
                equibles_client=None,
                alphavantage_client=None,
                clock=lambda: NOW,
            ),
        )
        result = stage.run()
        assert result.identity_error is not None
        assert "EDGAR_IDENTITY" in result.identity_error
        assert result.filings == 0
        assert result.snapshots == 1
        assert repository.list_filings_for_ticker("NVDA") == []
    finally:
        data_manager.close()


def test_disabled_stage_does_not_poll(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FILINGS_ENABLED", "0")
    data_manager, repository = _build_repository(tmp_path / "disabled.db")
    try:
        _enable_only(repository, ["NVDA"])
        called = {"poll": False}

        class BoomPoller:
            def poll_enabled_issuers(self):
                called["poll"] = True
                raise AssertionError("disabled stage must not poll")

        stage = FilingIngestionStage(repository, poller=BoomPoller(), enabled=None)
        result = stage.run()
        assert result.enabled is False
        assert called["poll"] is False
        assert repository.list_filings_for_ticker("NVDA") == []
    finally:
        data_manager.close()


def test_orchestrated_stage_keeps_later_steps_after_step_failure(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "order.db")
    recorder = RecordingCalls()

    class Step:
        def __init__(self, name: str, boom: bool = False):
            self.name = name
            self.boom = boom

        def poll_enabled_issuers(self):
            recorder.order.append(self.name)
            if self.boom:
                raise RuntimeError("poll failed")
            from crypto_news_analyzer.filings.poller import PollRoundResult

            return PollRoundResult(inserted=2)

        def parse_pending_filings(self):
            recorder.order.append(self.name)
            from crypto_news_analyzer.filings.parser import ParseRoundResult

            return ParseRoundResult(processed=2)

        def snapshot_enabled_issuers(self):
            recorder.order.append(self.name)
            from crypto_news_analyzer.filings.consensus import SnapshotRoundResult

            return SnapshotRoundResult(snapshotted=1)

        def compare_processed_filings(self):
            recorder.order.append(self.name)
            from crypto_news_analyzer.filings.compare import CompareRoundResult

            return CompareRoundResult(compared=1)

        def diff_processed_filings(self):
            recorder.order.append(self.name)
            from crypto_news_analyzer.filings.risk_diff import RiskDiffRoundResult

            return RiskDiffRoundResult(stored=1)

        def fetch_missing_transcripts(self):
            recorder.order.append(self.name)
            from crypto_news_analyzer.filings.transcripts import TranscriptRoundResult

            return TranscriptRoundResult(fetched=1)

    try:
        stage = FilingIngestionStage(
            repository,
            edgar_client=Mock(),
            poller=Step("poll", boom=True),
            parser=Step("parse"),
            snapshotter=Step("snapshot"),
            comparer=Step("compare"),
            risk_differ=Step("risk_diff"),
            transcript_fetcher=Step("transcripts"),
        )
        result = stage.run()
        assert recorder.order == list(STAGE_ORDER)
        assert result.filings_parsed == 2
        assert result.comparisons == 1
        assert result.transcripts == 1
        assert any("poll failed" in item for item in result.errors)
    finally:
        data_manager.close()


def _controller_with_repo(config_path: str, ingestion_repo: SQLiteIngestionRepository):
    controller = MainController(config_path)
    controller._initialized = True
    controller.ingestion_repository = ingestion_repo
    controller.config_manager = Mock()
    controller.config_manager.get_time_window_hours.return_value = 24
    controller.validate_prerequisites = Mock(
        return_value={"valid": True, "errors": [], "warnings": []}
    )
    controller._save_execution_history = Mock()
    return controller


@pytest.fixture
def temp_config_file(tmp_path: Path):
    config_data = {
        "execution_interval": 10,
        "time_window_hours": 24,
        "storage": {
            "retention_days": 30,
            "max_storage_mb": 1000,
            "cleanup_frequency": "daily",
            "database_path": ":memory:",
        },
        "llm_config": {
            "model": "MiniMax-M2.1",
            "temperature": 0.1,
            "max_tokens": 1000,
            "prompt_config_path": "./prompts/analysis_prompt.json",
            "batch_size": 10,
        },
        "rss_sources": [],
        "x_sources": [],
        "rest_api_sources": [],
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config_data), encoding="utf-8")
    return str(path)


class FakeFilingStage:
    def __init__(self, calls: list[str]):
        self.calls = calls

    def run(self) -> FilingStageResult:
        self.calls.append("filings")
        return FilingStageResult(filings=3, transcripts=2, comparisons=1, filings_parsed=3)


def test_run_crawl_only_records_filing_counts_in_job_metadata(
    temp_config_file, tmp_path: Path, monkeypatch
):
    monkeypatch.delenv("FILINGS_ENABLED", raising=False)
    data_manager = DataManager(StorageConfig(database_path=str(tmp_path / "job.db")))
    repository = SQLiteIngestionRepository(data_manager)
    calls: list[str] = []
    try:
        controller = _controller_with_repo(temp_config_file, repository)
        controller.filing_stage = FakeFilingStage(calls)
        controller._execute_crawling_stage = Mock(
            return_value={
                "success": True,
                "content_items": [object()],
                "items_new": 1,
                "errors": [],
            }
        )
        result = controller.run_crawl_only()
        assert result.success is True
        assert calls == ["filings"]
        jobs = repository.get_by_source("scheduler", "crawl_only", limit=5)
        assert jobs[0].status == IngestionJobStatus.COMPLETED.value
        assert jobs[0].metadata["filings"] == 3
        assert jobs[0].metadata["transcripts"] == 2
        assert jobs[0].metadata["comparisons"] == 1
        assert jobs[0].metadata["filing_stage_order"] == list(STAGE_ORDER)
    finally:
        data_manager.close()


def test_news_failure_does_not_block_filings(temp_config_file, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FILINGS_ENABLED", "true")
    data_manager = DataManager(StorageConfig(database_path=str(tmp_path / "news_fail.db")))
    repository = SQLiteIngestionRepository(data_manager)
    calls: list[str] = []
    try:
        controller = _controller_with_repo(temp_config_file, repository)
        controller.filing_stage = FakeFilingStage(calls)
        controller._execute_crawling_stage = Mock(
            return_value={
                "success": False,
                "content_items": [],
                "items_new": 0,
                "errors": ["forced crawl failure"],
            }
        )
        result = controller.run_crawl_only()
        assert result.success is False
        assert calls == ["filings"]
        jobs = repository.get_by_source("scheduler", "crawl_only", limit=5)
        assert jobs[0].status == IngestionJobStatus.FAILED.value
        assert jobs[0].metadata["filings"] == 3
        assert jobs[0].metadata["transcripts"] == 2
        assert jobs[0].metadata["comparisons"] == 1
    finally:
        data_manager.close()


def test_news_exception_does_not_block_filings(temp_config_file, tmp_path: Path):
    data_manager = DataManager(StorageConfig(database_path=str(tmp_path / "news_exc.db")))
    repository = SQLiteIngestionRepository(data_manager)
    calls: list[str] = []
    try:
        controller = _controller_with_repo(temp_config_file, repository)
        controller.filing_stage = FakeFilingStage(calls)
        controller._execute_crawling_stage = Mock(side_effect=RuntimeError("news exploded"))
        result = controller.run_crawl_only()
        assert result.success is False
        assert calls == ["filings"]
        jobs = repository.get_by_source("scheduler", "crawl_only", limit=5)
        assert jobs[0].metadata["filings"] == 3
    finally:
        data_manager.close()


def test_run_crawl_only_skips_filings_when_disabled(temp_config_file, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FILINGS_ENABLED", "false")
    data_manager = DataManager(StorageConfig(database_path=str(tmp_path / "skip.db")))
    repository = SQLiteIngestionRepository(data_manager)
    calls: list[str] = []
    try:
        controller = _controller_with_repo(temp_config_file, repository)
        controller.filing_stage = FakeFilingStage(calls)
        controller._execute_crawling_stage = Mock(
            return_value={
                "success": True,
                "content_items": [object()],
                "items_new": 1,
                "errors": [],
            }
        )
        result = controller.run_crawl_only()
        assert result.success is True
        assert calls == []
        jobs = repository.get_by_source("scheduler", "crawl_only", limit=5)
        assert jobs[0].metadata["filings_enabled"] is False
        assert jobs[0].metadata["filings"] == 0
    finally:
        data_manager.close()
