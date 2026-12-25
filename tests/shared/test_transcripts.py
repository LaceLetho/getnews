from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import parse_qs, urlparse

import httpx

from crypto_news_analyzer.filings.fiscal import (
    fiscal_year_and_quarter,
    latest_completed_fiscal_quarter,
)
from crypto_news_analyzer.filings.transcript_clients import AlphaVantageClient, EquiblesClient
from crypto_news_analyzer.filings.transcripts import TranscriptFetcher
from crypto_news_analyzer.models import StorageConfig
from crypto_news_analyzer.storage.data_manager import DataManager
from crypto_news_analyzer.storage.filing_repository import FilingRepository

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "transcripts"
NOW = datetime(2026, 5, 21, 12, 0, tzinfo=timezone.utc)
NVDA_8K = "0001045810-26-000401"
NVDA_10Q = "0001045810-26-000402"
NVDA_OTHER_8K = "0001045810-26-000403"
NVDA_FORM4 = "0001045810-26-000404"


def _load_json(name: str) -> Dict[str, Any]:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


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


def _insert_filing(
    repository: FilingRepository,
    *,
    accession_number: str,
    ticker: str,
    form_type: str,
    filed_at: str,
    period_of_report: Optional[str],
    items: Optional[List[str]] = None,
    processing_status: str = "processed",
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
            "period_of_report": period_of_report,
            "primary_doc_url": "https://www.sec.gov/Archives/example.htm",
            "items": items or [],
            "processing_status": processing_status,
        }
    )


def _json_response(
    payload: Dict[str, Any],
    status_code: int = 200,
    headers: Optional[Dict[str, str]] = None,
) -> httpx.Response:
    return httpx.Response(status_code, json=payload, headers=headers or {})


class RecordingTransport:
    def __init__(self, handler):
        self.requests: List[httpx.Request] = []
        self._handler = handler

    def transport(self) -> httpx.MockTransport:
        def wrapped(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            host = request.url.host or ""
            if host.endswith("sec.gov") or "stockanalysis" in host or "fool.com" in host:
                raise AssertionError(f"forbidden live host in unit test: {request.url}")
            return self._handler(request)

        return httpx.MockTransport(wrapped)


def _equibles_handler(request: httpx.Request) -> httpx.Response:
    parsed = urlparse(str(request.url))
    query = parse_qs(parsed.query)
    offset = int((query.get("offset") or ["0"])[0])
    if request.headers.get("Authorization") != "Bearer eq_test":
        return httpx.Response(401, json={"error": {"code": "unauthorized"}})
    if parsed.path.endswith("/earnings-calls/2027/1/speakers"):
        if offset == 0:
            return _json_response(
                _load_json("nvda_fy2027_q1_speakers_page1.json"),
                headers={"X-RateLimit-Remaining": "90"},
            )
        return _json_response(
            _load_json("nvda_fy2027_q1_speakers_page2.json"),
            headers={"X-RateLimit-Remaining": "89"},
        )
    return _json_response(_load_json("equibles_not_found.json"), status_code=404)


def _av_handler(request: httpx.Request) -> httpx.Response:
    query = parse_qs(urlparse(str(request.url)).query)
    if (query.get("function") or [""])[0] != "EARNINGS_CALL_TRANSCRIPT":
        raise AssertionError(f"unexpected Alpha Vantage function: {request.url}")
    if (query.get("quarter") or [""])[0] != "2027Q1":
        return _json_response({"symbol": "NVDA", "quarter": query.get("quarter"), "transcript": []})
    return _json_response(_load_json("alphavantage_nvda_2027q1.json"))


def _combined_handler(
    *,
    equibles=None,
    alphavantage=None,
):
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host or ""
        if host == "api.equibles.com":
            if equibles is None:
                raise AssertionError(f"unexpected Equibles call: {request.url}")
            return equibles(request)
        if host == "www.alphavantage.co":
            if alphavantage is None:
                raise AssertionError(f"unexpected Alpha Vantage call: {request.url}")
            return alphavantage(request)
        raise AssertionError(f"unexpected transcript URL: {request.url}")

    return handler


def _fetcher(
    repository: FilingRepository,
    transport: httpx.BaseTransport,
    *,
    now: datetime = NOW,
    equibles_key: str = "eq_test",
    av_key: str = "av_test",
) -> TranscriptFetcher:
    return TranscriptFetcher(
        repository,
        equibles_client=EquiblesClient(equibles_key, transport=transport) if equibles_key else None,
        alphavantage_client=(AlphaVantageClient(av_key, transport=transport) if av_key else None),
        clock=lambda: now,
    )


def test_nvda_may_call_maps_to_fiscal_q1_not_calendar_quarter():
    assert fiscal_year_and_quarter("2026-04-26", "0131") == (2027, 1)
    assert latest_completed_fiscal_quarter("2026-05-20", "0131") == (2027, 1)
    assert fiscal_year_and_quarter("2026-05-20", "1231") == (2026, 2)


def test_equibles_success_stores_speakers_and_full_text(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "equibles.db")
    recorder = RecordingTransport(_combined_handler(equibles=_equibles_handler, alphavantage=None))
    try:
        _enable_only(repository, ["NVDA"])
        _insert_filing(
            repository,
            accession_number=NVDA_8K,
            ticker="NVDA",
            form_type="8-K",
            filed_at="2026-05-20T20:00:00",
            period_of_report="2026-05-20",
            items=["2.02", "9.01"],
        )
        repository.upsert_metric(
            {
                "accession_number": NVDA_8K,
                "metric_key": "revenue",
                "value": 1,
                "unit": "USD",
                "period_end": "2026-04-26",
                "basis": "gaap",
                "source": "exhibit",
            }
        )
        result = _fetcher(repository, recorder.transport()).fetch_missing_transcripts()
        stored = repository.get_transcript("NVDA", 2027, 1)
        assert result.fetched == 1
        assert stored is not None
        assert stored["status"] == "available"
        assert stored["source"] == "equibles"
        assert stored["fiscal_quarter"] == 1
        assert stored["call_date"] == "2026-05-20"
        assert stored["speakers"][0]["speaker"] == "Operator"
        assert stored["speakers"][1]["speaker"] == "Jensen Huang"
        assert "first quarter fiscal 2027" in stored["full_text"]
        assert repository.get_transcript("NVDA", 2026, 2) is None
        assert all("alphavantage" not in (req.url.host or "") for req in recorder.requests)
        assert len(recorder.requests) == 2
    finally:
        data_manager.close()


def test_alphavantage_fallback_only_after_equibles_miss(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "fallback.db")

    def equibles_miss(request: httpx.Request) -> httpx.Response:
        return _json_response(_load_json("equibles_not_found.json"), status_code=404)

    recorder = RecordingTransport(
        _combined_handler(equibles=equibles_miss, alphavantage=_av_handler)
    )
    try:
        _enable_only(repository, ["NVDA"])
        _insert_filing(
            repository,
            accession_number=NVDA_10Q,
            ticker="NVDA",
            form_type="10-Q",
            filed_at="2026-05-21T16:00:00",
            period_of_report="2026-04-26",
        )
        result = _fetcher(repository, recorder.transport()).fetch_missing_transcripts()
        stored = repository.get_transcript("NVDA", 2027, 1)
        hosts = [req.url.host for req in recorder.requests]
        assert result.fetched == 1
        assert stored is not None
        assert stored["source"] == "alphavantage"
        assert stored["speakers"][1]["speaker_role"] == "CEO"
        assert hosts[0] == "api.equibles.com"
        assert "www.alphavantage.co" in hosts
        quarter = parse_qs(urlparse(str(recorder.requests[-1].url)).query)["quarter"][0]
        assert quarter == "2027Q1"
    finally:
        data_manager.close()


def test_both_sources_fail_store_missing_and_retry_within_ten_days(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "missing.db")

    def equibles_miss(request: httpx.Request) -> httpx.Response:
        return _json_response(_load_json("equibles_not_found.json"), status_code=404)

    def av_miss(request: httpx.Request) -> httpx.Response:
        return _json_response({"symbol": "NVDA", "quarter": "2027Q1", "transcript": []})

    recorder = RecordingTransport(_combined_handler(equibles=equibles_miss, alphavantage=av_miss))
    try:
        _enable_only(repository, ["NVDA"])
        _insert_filing(
            repository,
            accession_number=NVDA_8K,
            ticker="NVDA",
            form_type="8-K",
            filed_at="2026-05-20T20:00:00",
            period_of_report="2026-04-26",
            items=["2.02"],
        )
        first = _fetcher(repository, recorder.transport()).fetch_missing_transcripts()
        missing = repository.get_transcript("NVDA", 2027, 1)
        assert first.missing == 1
        assert missing is not None
        assert missing["status"] == "missing"
        connection = sqlite3.connect(tmp_path / "missing.db")
        try:
            connection.execute(
                "UPDATE earnings_transcripts SET created_at = ? WHERE ticker = ?",
                (NOW.replace(tzinfo=None).isoformat(), "NVDA"),
            )
            connection.commit()
        finally:
            connection.close()

        later = NOW + timedelta(days=2)
        retry_recorder = RecordingTransport(
            _combined_handler(equibles=_equibles_handler, alphavantage=None)
        )
        second = _fetcher(
            repository,
            retry_recorder.transport(),
            now=later,
        ).fetch_missing_transcripts()
        stored = repository.get_transcript("NVDA", 2027, 1)
        assert second.retried == 1
        assert second.fetched == 1
        assert stored is not None
        assert stored["status"] == "available"
        assert stored["source"] == "equibles"
    finally:
        data_manager.close()


def test_missing_transcript_is_not_retried_after_ten_days(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "expired.db")
    recorder = RecordingTransport(
        _combined_handler(
            equibles=lambda request: (_ for _ in ()).throw(
                AssertionError("expired missing transcripts must not call Equibles")
            ),
            alphavantage=lambda request: (_ for _ in ()).throw(
                AssertionError("expired missing transcripts must not call Alpha Vantage")
            ),
        )
    )
    try:
        _enable_only(repository, ["NVDA"])
        _insert_filing(
            repository,
            accession_number=NVDA_10Q,
            ticker="NVDA",
            form_type="10-Q",
            filed_at="2026-05-21T16:00:00",
            period_of_report="2026-04-26",
        )
        repository.upsert_transcript(
            {
                "ticker": "NVDA",
                "fiscal_year": 2027,
                "fiscal_quarter": 1,
                "status": "missing",
            }
        )
        expired = (NOW - timedelta(days=11)).replace(tzinfo=None).isoformat()
        connection = sqlite3.connect(tmp_path / "expired.db")
        try:
            connection.execute(
                "UPDATE earnings_transcripts SET created_at = ? WHERE ticker = ?",
                (expired, "NVDA"),
            )
            connection.commit()
        finally:
            connection.close()
        result = _fetcher(repository, recorder.transport()).fetch_missing_transcripts()
        assert result.skipped == 1
        assert result.fetched == 0
        assert recorder.requests == []
        stored = repository.get_transcript("NVDA", 2027, 1)
        assert stored is not None
        assert stored["status"] == "missing"
    finally:
        data_manager.close()


def test_quota_is_recorded_and_source_is_not_called_again_that_day(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "quota.db")
    calls = {"equibles": 0, "av": 0}

    def equibles_quota(request: httpx.Request) -> httpx.Response:
        calls["equibles"] += 1
        return _json_response(
            _load_json("equibles_quota.json"),
            status_code=429,
            headers={"Retry-After": "3600", "X-RateLimit-Remaining": "0"},
        )

    def av_quota(request: httpx.Request) -> httpx.Response:
        calls["av"] += 1
        return _json_response(_load_json("alphavantage_quota.json"))

    recorder = RecordingTransport(_combined_handler(equibles=equibles_quota, alphavantage=av_quota))
    try:
        _enable_only(repository, ["NVDA"])
        _insert_filing(
            repository,
            accession_number=NVDA_8K,
            ticker="NVDA",
            form_type="8-K",
            filed_at="2026-05-20T20:00:00",
            period_of_report="2026-04-26",
            items=["2.02"],
        )
        _insert_filing(
            repository,
            accession_number="0001045810-26-000405",
            ticker="NVDA",
            form_type="10-Q",
            filed_at="2026-08-27T16:00:00",
            period_of_report="2026-07-26",
        )
        fetcher = _fetcher(repository, recorder.transport())
        first = fetcher.fetch_missing_transcripts()
        assert first.missing == 2
        assert "equibles" in first.quota_sources
        assert "alphavantage" in first.quota_sources
        assert calls["equibles"] == 1
        assert calls["av"] == 1
        assert repository.transcript_source_quota_hit("equibles", NOW.date())
        assert repository.transcript_source_quota_hit("alphavantage", NOW.date())

        second = fetcher.fetch_missing_transcripts()
        assert second.fetched == 0
        assert calls["equibles"] == 1
        assert calls["av"] == 1
    finally:
        data_manager.close()


def test_available_transcript_does_not_spend_alphavantage_quota(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "available.db")
    recorder = RecordingTransport(
        _combined_handler(
            equibles=lambda request: (_ for _ in ()).throw(
                AssertionError("available transcripts must not refetch")
            ),
            alphavantage=lambda request: (_ for _ in ()).throw(
                AssertionError("available transcripts must not call Alpha Vantage")
            ),
        )
    )
    try:
        _enable_only(repository, ["NVDA"])
        _insert_filing(
            repository,
            accession_number=NVDA_10Q,
            ticker="NVDA",
            form_type="10-Q",
            filed_at="2026-05-21T16:00:00",
            period_of_report="2026-04-26",
        )
        repository.upsert_transcript(
            {
                "ticker": "NVDA",
                "fiscal_year": 2027,
                "fiscal_quarter": 1,
                "source": "equibles",
                "full_text": "already stored",
                "speakers": [{"speaker": "CEO", "text": "Hello"}],
                "status": "available",
            }
        )
        result = _fetcher(repository, recorder.transport()).fetch_missing_transcripts()
        assert result.skipped == 1
        assert recorder.requests == []
    finally:
        data_manager.close()


def test_non_earnings_forms_do_not_trigger_fetch(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "skip.db")
    recorder = RecordingTransport(
        _combined_handler(
            equibles=lambda request: (_ for _ in ()).throw(
                AssertionError("non-earnings filings must not fetch transcripts")
            )
        )
    )
    try:
        _enable_only(repository, ["NVDA"])
        _insert_filing(
            repository,
            accession_number=NVDA_OTHER_8K,
            ticker="NVDA",
            form_type="8-K",
            filed_at="2026-05-20T20:00:00",
            period_of_report="2026-05-20",
            items=["5.02"],
        )
        _insert_filing(
            repository,
            accession_number=NVDA_FORM4,
            ticker="NVDA",
            form_type="4",
            filed_at="2026-05-21T16:00:00",
            period_of_report="2026-05-20",
        )
        result = _fetcher(repository, recorder.transport()).fetch_missing_transcripts()
        assert result.fetched == 0
        assert result.missing == 0
        assert recorder.requests == []
    finally:
        data_manager.close()


def test_equibles_daily_cap_is_enforced_per_page(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "page_cap.db")
    recorder = RecordingTransport(
        _combined_handler(equibles=_equibles_handler, alphavantage=_av_handler)
    )
    try:
        _enable_only(repository, ["NVDA"])
        _insert_filing(
            repository,
            accession_number=NVDA_8K,
            ticker="NVDA",
            form_type="8-K",
            filed_at="2026-05-20T20:00:00",
            period_of_report="2026-04-26",
            items=["2.02"],
        )
        for _ in range(99):
            repository.record_transcript_source_request("equibles", NOW.date())
        result = _fetcher(repository, recorder.transport()).fetch_missing_transcripts()
        stored = repository.get_transcript("NVDA", 2027, 1)
        equibles_requests = [
            request for request in recorder.requests if request.url.host == "api.equibles.com"
        ]
        offsets = [
            parse_qs(urlparse(str(request.url)).query).get("offset", ["0"])[0]
            for request in equibles_requests
        ]
        assert result.fetched == 1
        assert stored is not None
        assert stored["source"] == "alphavantage"
        assert stored["status"] == "available"
        assert len(equibles_requests) == 1
        assert offsets == ["0"]
        assert repository.transcript_source_request_count("equibles", NOW.date()) == 100
        assert repository.transcript_source_quota_hit("equibles", NOW.date())
        assert any(request.url.host == "www.alphavantage.co" for request in recorder.requests)
    finally:
        data_manager.close()


def test_unit_tests_do_not_call_live_transcript_apis(tmp_path: Path, monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("live HTTP is forbidden in transcript unit tests")

    monkeypatch.setattr(httpx.Client, "send", blocked)
    data_manager, repository = _build_repository(tmp_path / "no_live.db")
    try:
        _enable_only(repository, ["NVDA"])
        fetcher = TranscriptFetcher(
            repository,
            equibles_api_key="",
            alphavantage_api_key="",
            clock=lambda: NOW,
        )
        result = fetcher.fetch_missing_transcripts()
        assert result.fetched == 0
    finally:
        data_manager.close()
