from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional
from unittest.mock import Mock

import httpx
import pytest

from crypto_news_analyzer.filings.edgar_client import EdgarClient, load_edgar_identity
from crypto_news_analyzer.filings.forms import tracked_forms_for
from crypto_news_analyzer.filings.poller import EdgarPoller, select_backfill_filings
from crypto_news_analyzer.filings.submissions import parse_company_submissions
from crypto_news_analyzer.models import StorageConfig
from crypto_news_analyzer.storage.data_manager import DataManager
from crypto_news_analyzer.storage.filing_repository import FilingRepository
from crypto_news_analyzer.utils.errors import AuthError, ConfigError, RateLimitError

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "edgar"
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
IDENTITY = "Getnews Filings filings@example.com"


def _load_fixture(name: str) -> Dict[str, Any]:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def _json_response(payload: Dict[str, Any], status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, json=payload)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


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


def _count_filings(db_path: Path) -> int:
    connection = sqlite3.connect(db_path)
    try:
        return int(connection.execute("SELECT COUNT(*) FROM sec_filings").fetchone()[0])
    finally:
        connection.close()


def _transport_for(
    routes: Dict[str, Any],
    *,
    on_request: Optional[Callable[[httpx.Request], None]] = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if on_request is not None:
            on_request(request)
        url = str(request.url)
        if url not in routes:
            raise AssertionError(f"unexpected SEC URL in unit test: {url}")
        payload = routes[url]
        if isinstance(payload, httpx.Response):
            return payload
        if isinstance(payload, Exception):
            raise payload
        return _json_response(payload)

    return httpx.MockTransport(handler)


def _client(transport: httpx.BaseTransport, clock: Optional[FakeClock] = None) -> EdgarClient:
    fake = clock or FakeClock()
    return EdgarClient(
        IDENTITY,
        transport=transport,
        sleeper=fake.sleep,
        clock=fake.monotonic,
        max_requests_per_second=10,
    )


def _poller(
    repository: FilingRepository,
    transport: httpx.BaseTransport,
    *,
    backfill_days: int = 90,
) -> EdgarPoller:
    return EdgarPoller(
        repository,
        _client(transport),
        backfill_days=backfill_days,
        now_fn=lambda: NOW,
    )


def test_edgar_identity_is_required_and_must_match_name_email(monkeypatch):
    monkeypatch.delenv("EDGAR_IDENTITY", raising=False)
    with pytest.raises(ConfigError):
        load_edgar_identity()
    with pytest.raises(ConfigError):
        load_edgar_identity("missing-email")
    assert load_edgar_identity(IDENTITY) == IDENTITY


def test_edgar_client_sends_identity_user_agent_and_honors_rate_limit():
    clock = FakeClock()
    seen_headers: list[str] = []

    def on_request(request: httpx.Request) -> None:
        seen_headers.append(request.headers["User-Agent"])

    transport = _transport_for(
        {
            "https://data.sec.gov/submissions/CIK0001045810.json": _load_fixture(
                "nvda_submissions.json"
            )
        },
        on_request=on_request,
    )
    client = _client(transport, clock)
    client.fetch_company_submissions("0001045810")
    client.fetch_company_submissions("1045810")
    assert seen_headers == [IDENTITY, IDENTITY]
    assert clock.sleeps
    assert clock.sleeps[0] == pytest.approx(0.1)


def test_edgar_client_raises_auth_error_on_403():
    transport = _transport_for(
        {
            "https://data.sec.gov/submissions/CIK0001045810.json": httpx.Response(
                403, text="forbidden"
            )
        }
    )
    client = _client(transport)
    with pytest.raises(AuthError, match="EDGAR_IDENTITY"):
        client.fetch_company_submissions("0001045810")


def test_edgar_client_retries_429_with_exponential_backoff():
    clock = FakeClock()
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] < 3:
            return httpx.Response(429, text="slow down")
        return _json_response(_load_fixture("ant_submissions.json"))

    client = EdgarClient(
        IDENTITY,
        transport=httpx.MockTransport(handler),
        sleeper=clock.sleep,
        clock=clock.monotonic,
        backoff_base_seconds=1.0,
    )
    payload = client.fetch_company_submissions("0002130357")
    assert payload["cik"] == "0002130357"
    assert attempts["count"] == 3
    assert clock.sleeps[:2] == [1.0, 2.0]


def test_domestic_backfill_selects_periodic_quota_and_recent_window():
    filings = parse_company_submissions(_load_fixture("nvda_submissions.json"), "0001045810")
    selected = select_backfill_filings(filings, filer_kind="domestic", now=NOW, backfill_days=90)
    forms = [item.form_type for item in selected]
    accessions = {item.accession_number for item in selected}
    assert forms.count("10-K") == 2
    assert forms.count("10-Q") == 4
    assert "0001045810-24-000010" not in accessions
    assert "0001045810-25-000040" not in accessions
    assert "0001045810-26-000040" in accessions
    assert "0001045810-26-000130" not in accessions  # 8-K older than 90 days
    assert "0001045810-26-000210" in accessions
    assert "0001045810-26-000300" in accessions
    assert "0001045810-26-000301" in accessions
    assert "0001045810-26-000200" in accessions
    assert "0001045810-26-000110" not in accessions  # DEF 14A
    assert "0001045810-26-000140" not in accessions  # Form 4 older than 90 days
    assert "10-Q/A" in forms


def test_first_enable_backfill_persists_nvda_and_is_idempotent(tmp_path: Path):
    db_path = tmp_path / "nvda_backfill.db"
    data_manager, repository = _build_repository(db_path)
    try:
        _enable_only(repository, ["NVDA"])
        transport = _transport_for(
            {
                "https://data.sec.gov/submissions/CIK0001045810.json": _load_fixture(
                    "nvda_submissions.json"
                )
            }
        )
        poller = _poller(repository, transport)
        first = poller.poll_enabled_issuers()
        stored_after_first = _count_filings(db_path)
        second = poller.poll_enabled_issuers()
        stored_after_second = _count_filings(db_path)

        assert first.inserted == stored_after_first
        assert first.inserted > 0
        assert second.inserted == 0
        assert stored_after_second == stored_after_first
        assert repository.get_filing("0001045810-24-000010") is None
        assert repository.get_filing("0001045810-26-000130") is None

        amendment = repository.get_filing("0001045810-26-000300")
        assert amendment is not None
        assert amendment["form_type"] == "8-K/A"
        assert amendment["original_accession"] == "0001045810-26-000210"
        assert amendment["processing_status"] == "pending"
        assert amendment["primary_doc_url"].endswith("/nvda-8ka.htm")
        assert "html" not in (amendment.get("primary_doc_url") or "")
        ten_q_amendment = repository.get_filing("0001045810-26-000201")
        assert ten_q_amendment is not None
        assert ten_q_amendment["original_accession"] == "0001045810-26-000150"

        cursor = repository.get_filing_cursor("NVDA", "10-K")
        assert cursor is not None
        assert cursor["last_accession"] == "0001045810-26-000100"
        assert repository.get_filing("0001045810-26-000110") is None
        pending = repository.list_filings_by_status("pending")
        assert len(pending) == stored_after_first
        assert all("<html" not in json.dumps(row) for row in pending)
    finally:
        data_manager.close()


def test_ant_new_issuer_without_periodic_reports_does_not_crash(tmp_path: Path):
    db_path = tmp_path / "ant_backfill.db"
    data_manager, repository = _build_repository(db_path)
    try:
        _enable_only(repository, ["ANT"])
        transport = _transport_for(
            {
                "https://data.sec.gov/submissions/CIK0002130357.json": _load_fixture(
                    "ant_submissions.json"
                )
            }
        )
        result = _poller(repository, transport).poll_enabled_issuers()
        assert result.issuer_errors == 0
        assert result.inserted == 2
        assert repository.get_filing("0002130357-26-000010")["form_type"] == "8-K"
        assert repository.get_filing("0002130357-26-000020")["form_type"] == "4"
        ten_k_cursor = repository.get_filing_cursor("ANT", "10-K")
        assert ten_k_cursor is not None
        assert ten_k_cursor["last_accession"] is None
        assert ten_k_cursor["last_filed_at"] is not None
    finally:
        data_manager.close()


def test_fpi_forms_are_tracked_only_when_filer_kind_is_fpi(tmp_path: Path):
    assert "6-K" not in tracked_forms_for("domestic")
    assert "20-F" in tracked_forms_for("fpi")
    assert "10-K" not in tracked_forms_for("fpi")

    db_path = tmp_path / "fpi_backfill.db"
    data_manager, repository = _build_repository(db_path)
    try:
        _enable_only(repository, [])
        repository.upsert_issuer(
            {
                "ticker": "TSM",
                "cik": "0001046179",
                "name": "Taiwan Semiconductor Manufacturing",
                "exchange": "NYSE",
                "filer_kind": "fpi",
                "enabled": True,
                "fiscal_year_end": "1231",
            }
        )
        transport = _transport_for(
            {
                "https://data.sec.gov/submissions/CIK0001046179.json": _load_fixture(
                    "fpi_submissions.json"
                )
            }
        )
        result = _poller(repository, transport).poll_enabled_issuers()
        stored = [
            repository.get_filing(accession)["form_type"]
            for accession in [
                "0001046179-26-000030",
                "0001046179-26-000020",
                "0001046179-26-000010",
                "0001046179-25-000010",
                "0001046179-24-000010",
            ]
            if repository.get_filing(accession) is not None
        ]
        assert result.inserted == 4
        assert stored.count("20-F") == 2
        assert stored.count("6-K") == 2
        assert repository.get_filing("0001046179-24-000010") is None
    finally:
        data_manager.close()


def test_backfill_reads_additional_submissions_pages(tmp_path: Path):
    db_path = tmp_path / "extra_page.db"
    data_manager, repository = _build_repository(db_path)
    try:
        _enable_only(repository, ["NVDA"])
        transport = _transport_for(
            {
                "https://data.sec.gov/submissions/CIK0001045810.json": _load_fixture(
                    "nvda_submissions_recent_only.json"
                ),
                (
                    "https://data.sec.gov/submissions/" "CIK0001045810-submissions-001.json"
                ): _load_fixture("nvda_submissions_001.json"),
            }
        )
        result = _poller(repository, transport).poll_enabled_issuers()
        assert result.inserted == 4
        assert repository.get_filing("0001045810-25-000010") is not None
        assert repository.get_filing("0001045810-25-000040") is not None
    finally:
        data_manager.close()


def test_incremental_poll_inserts_only_unseen_accessions(tmp_path: Path):
    db_path = tmp_path / "incremental.db"
    data_manager, repository = _build_repository(db_path)
    try:
        _enable_only(repository, ["NVDA"])
        payload = _load_fixture("nvda_submissions.json")
        routes = {"https://data.sec.gov/submissions/CIK0001045810.json": payload}
        poller = _poller(repository, _transport_for(routes))
        first = poller.poll_enabled_issuers()
        payload["filings"]["recent"]["accessionNumber"].insert(0, "0001045810-26-000400")
        payload["filings"]["recent"]["filingDate"].insert(0, "2026-12-20")
        payload["filings"]["recent"]["reportDate"].insert(0, "2026-12-20")
        payload["filings"]["recent"]["acceptanceDateTime"].insert(0, "2026-12-20T16:00:00.000Z")
        payload["filings"]["recent"]["form"].insert(0, "8-K")
        payload["filings"]["recent"]["items"].insert(0, "2.02")
        payload["filings"]["recent"]["primaryDocument"].insert(0, "nvda-new-8k.htm")
        second = poller.poll_enabled_issuers()
        assert first.inserted > 0
        assert second.inserted == 1
        stored = repository.get_filing("0001045810-26-000400")
        assert stored is not None
        assert stored["items"] == ["2.02"]
    finally:
        data_manager.close()


def test_failed_filing_stays_behind_cursor_for_retry(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "failed_cursor.db"
    data_manager, repository = _build_repository(db_path)
    original_insert = repository.insert_filing_if_absent
    fail_earlier = {"enabled": True}

    def flaky_insert(filing: Dict[str, Any]) -> bool:
        if fail_earlier["enabled"] and filing["accession_number"] == "0002130357-26-000010":
            raise RuntimeError("simulated persist failure")
        return original_insert(filing)

    monkeypatch.setattr(repository, "insert_filing_if_absent", flaky_insert)
    try:
        _enable_only(repository, ["ANT"])
        transport = _transport_for(
            {
                "https://data.sec.gov/submissions/CIK0002130357.json": _load_fixture(
                    "retry_two_8k.json"
                )
            }
        )
        poller = _poller(repository, transport)
        first = poller.poll_enabled_issuers()
        cursor_after_failure = repository.get_filing_cursor("ANT", "8-K")

        assert first.failed_filings == 1
        assert repository.get_filing("0002130357-26-000030") is not None
        assert repository.get_filing("0002130357-26-000010") is None
        assert cursor_after_failure is not None
        assert cursor_after_failure["last_accession"] != "0002130357-26-000030"

        fail_earlier["enabled"] = False
        second = poller.poll_enabled_issuers()
        assert second.inserted == 1
        assert repository.get_filing("0002130357-26-000010") is not None
        assert repository.get_filing_cursor("ANT", "8-K")["last_accession"] == (
            "0002130357-26-000030"
        )
    finally:
        data_manager.close()


def test_empty_form_first_enable_cursor_stays_bounded(tmp_path: Path):
    db_path = tmp_path / "empty_form_cursor.db"
    data_manager, repository = _build_repository(db_path)
    try:
        _enable_only(repository, ["ANT"])
        payload = _load_fixture("ant_submissions.json")
        routes = {"https://data.sec.gov/submissions/CIK0002130357.json": payload}
        poller = _poller(repository, _transport_for(routes))
        first = poller.poll_enabled_issuers()
        ten_k_cursor = repository.get_filing_cursor("ANT", "10-K")

        assert first.inserted == 2
        assert ten_k_cursor is not None
        assert ten_k_cursor["last_filed_at"] is not None

        recent = payload["filings"]["recent"]
        recent["accessionNumber"].insert(0, "0002130357-24-000010")
        recent["filingDate"].insert(0, "2024-02-21")
        recent["reportDate"].insert(0, "2024-01-28")
        recent["acceptanceDateTime"].insert(0, "2024-02-21T16:00:00.000Z")
        recent["form"].insert(0, "10-K")
        recent["items"].insert(0, "")
        recent["primaryDocument"].insert(0, "ant-old-10k.htm")
        second = poller.poll_enabled_issuers()
        assert second.inserted == 0
        assert repository.get_filing("0002130357-24-000010") is None

        recent["accessionNumber"].insert(0, "0002130357-26-000040")
        recent["filingDate"].insert(0, "2026-12-26")
        recent["reportDate"].insert(0, "2026-12-26")
        recent["acceptanceDateTime"].insert(0, "2026-12-26T16:00:00.000Z")
        recent["form"].insert(0, "10-K")
        recent["items"].insert(0, "")
        recent["primaryDocument"].insert(0, "ant-new-10k.htm")
        third = poller.poll_enabled_issuers()
        stored = repository.get_filing("0002130357-26-000040")
        assert third.inserted == 1
        assert stored is not None
        assert stored["form_type"] == "10-K"
        assert repository.get_filing("0002130357-24-000010") is None
    finally:
        data_manager.close()


def test_single_filing_failure_does_not_stop_other_filings(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "filing_failure.db"
    data_manager, repository = _build_repository(db_path)
    original_insert = repository.insert_filing_if_absent

    def flaky_insert(filing: Dict[str, Any]) -> bool:
        if filing["accession_number"] == "0002130357-26-000010":
            raise RuntimeError("simulated persist failure")
        return original_insert(filing)

    monkeypatch.setattr(repository, "insert_filing_if_absent", flaky_insert)
    try:
        _enable_only(repository, ["ANT", "NVDA"])
        transport = _transport_for(
            {
                "https://data.sec.gov/submissions/CIK0002130357.json": _load_fixture(
                    "ant_submissions.json"
                ),
                "https://data.sec.gov/submissions/CIK0001045810.json": _load_fixture(
                    "nvda_submissions.json"
                ),
            }
        )
        result = _poller(repository, transport).poll_enabled_issuers()
        assert result.failed_filings == 1
        assert repository.get_filing("0002130357-26-000020") is not None
        assert repository.get_filing("0001045810-26-000100") is not None
        assert "ANT" in result.processed_tickers
        assert "NVDA" in result.processed_tickers
    finally:
        data_manager.close()


def test_403_stops_round_and_asks_to_check_identity(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "forbidden.db")
    try:
        _enable_only(repository, ["ANT", "NVDA"])
        transport = _transport_for(
            {
                "https://data.sec.gov/submissions/CIK0002130357.json": httpx.Response(
                    403, text="forbidden"
                ),
                "https://data.sec.gov/submissions/CIK0001045810.json": _load_fixture(
                    "nvda_submissions.json"
                ),
            }
        )
        result = _poller(repository, transport).poll_enabled_issuers()
        assert result.identity_error is not None
        assert "EDGAR_IDENTITY" in result.identity_error
        assert result.deferred_tickers == ["ANT", "NVDA"]
        assert repository.get_filing("0001045810-26-000100") is None
    finally:
        data_manager.close()


def test_429_defers_remaining_issuers_after_backoff(tmp_path: Path):
    clock = FakeClock()
    data_manager, repository = _build_repository(tmp_path / "rate_limited.db")
    try:
        _enable_only(repository, ["ANT", "NVDA"])

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("CIK0002130357.json"):
                return _json_response(_load_fixture("ant_submissions.json"))
            return httpx.Response(429, text="slow down")

        client = EdgarClient(
            IDENTITY,
            transport=httpx.MockTransport(handler),
            sleeper=clock.sleep,
            clock=clock.monotonic,
            max_429_retries=2,
            backoff_base_seconds=1.0,
        )
        poller = EdgarPoller(repository, client, backfill_days=90, now_fn=lambda: NOW)
        result = poller.poll_enabled_issuers()
        assert result.rate_limited is True
        assert "NVDA" in result.deferred_tickers
        assert repository.get_filing("0002130357-26-000010") is not None
        assert repository.get_filing("0001045810-26-000100") is None
        assert clock.sleeps
        with pytest.raises(RateLimitError):
            client.fetch_company_submissions("0001045810")
    finally:
        data_manager.close()


def test_poller_does_not_call_live_sec(tmp_path: Path, monkeypatch):
    blocked = Mock(side_effect=AssertionError("live SEC calls are forbidden in unit tests"))
    monkeypatch.setattr("urllib.request.urlopen", blocked)
    data_manager, repository = _build_repository(tmp_path / "no_live_sec.db")
    try:
        _enable_only(repository, ["ANT"])
        transport = _transport_for(
            {
                "https://data.sec.gov/submissions/CIK0002130357.json": _load_fixture(
                    "ant_submissions.json"
                )
            }
        )
        result = _poller(repository, transport).poll_enabled_issuers()
        assert result.inserted == 2
        blocked.assert_not_called()
    finally:
        data_manager.close()
