"""Fetch missing earnings-call transcripts for stored SEC filings.

Triggers when an issuer has an earnings 8-K or earnings 6-K, or when a
10-Q/10-K/20-F is stored and that fiscal quarter's transcript is still
missing. Equibles is tried first; Alpha Vantage is the fallback for
missing transcripts only. This stage does not wire into `run_crawl_only`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from ..storage.filing_repository import FilingRepository
from ..utils.errors import AuthError, CryptoNewsAnalyzerError, RateLimitError
from .earnings import filing_has_item_202
from .fiscal import resolve_filing_fiscal_period
from .forms import base_form_type
from .transcript_clients import (
    ALPHA_VANTAGE_DAILY_LIMIT,
    EQUIBLES_DAILY_LIMIT,
    AlphaVantageClient,
    EquiblesClient,
    TranscriptFetchError,
    load_optional_key,
)

logger = logging.getLogger(__name__)

TRANSCRIPT_RETRY_DAYS = 10
EARNINGS_CURRENT_FORMS = frozenset({"8-K", "6-K"})
PERIODIC_FORMS = frozenset({"10-Q", "10-K", "20-F"})
SOURCE_EQUIBLES = "equibles"
SOURCE_ALPHA_VANTAGE = "alphavantage"


@dataclass
class TranscriptRoundResult:
    """Counts from one transcript fetch pass."""

    fetched: int = 0
    missing: int = 0
    skipped: int = 0
    retried: int = 0
    quota_sources: List[str] = field(default_factory=list)
    fetched_keys: List[str] = field(default_factory=list)
    missing_keys: List[str] = field(default_factory=list)


class TranscriptFetcher:
    """Fetch and persist earnings transcripts for enabled issuers."""

    def __init__(
        self,
        repository: FilingRepository,
        *,
        equibles_client: Optional[EquiblesClient] = None,
        alphavantage_client: Optional[AlphaVantageClient] = None,
        equibles_api_key: Optional[str] = None,
        alphavantage_api_key: Optional[str] = None,
        clock: Optional[Callable[[], datetime]] = None,
        retry_days: int = TRANSCRIPT_RETRY_DAYS,
    ):
        self._repository = repository
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._retry_days = retry_days
        equibles_key = load_optional_key("EQUIBLES_API_KEY", equibles_api_key)
        av_key = load_optional_key("ALPHA_VANTAGE_API_KEY", alphavantage_api_key)
        self._equibles = equibles_client or (EquiblesClient(equibles_key) if equibles_key else None)
        self._alphavantage = alphavantage_client or (AlphaVantageClient(av_key) if av_key else None)

    def fetch_missing_transcripts(self) -> TranscriptRoundResult:
        """Fetch transcripts for triggered fiscal quarters that are still missing."""
        result = TranscriptRoundResult()
        today = self._utc_today()
        self._repository.ensure_transcript_quota_table()
        for issuer in self._repository.list_issuers(enabled_only=True):
            try:
                self._fetch_issuer(issuer, today, result)
            except Exception:
                logger.exception("Transcript fetch failed for %s", issuer.get("ticker"))
        return result

    def _fetch_issuer(
        self,
        issuer: Dict[str, Any],
        today: datetime,
        result: TranscriptRoundResult,
    ) -> None:
        ticker = str(issuer["ticker"]).upper()
        fiscal_year_end = issuer.get("fiscal_year_end")
        targets = self._collect_targets(ticker, fiscal_year_end)
        for fiscal_year, fiscal_quarter in sorted(targets):
            key = f"{ticker}:{fiscal_year}Q{fiscal_quarter}"
            existing = self._repository.get_transcript(ticker, fiscal_year, fiscal_quarter)
            if existing and existing.get("status") == "available":
                result.skipped += 1
                continue
            if existing and existing.get("status") == "missing":
                if not self._within_retry_window(existing, today):
                    result.skipped += 1
                    continue
                result.retried += 1
            fetched = self._fetch_one(ticker, fiscal_year, fiscal_quarter, today)
            if fetched:
                result.fetched += 1
                result.fetched_keys.append(key)
            else:
                result.missing += 1
                result.missing_keys.append(key)
        for source in (SOURCE_EQUIBLES, SOURCE_ALPHA_VANTAGE):
            if self._repository.transcript_source_quota_hit(source, today.date()):
                if source not in result.quota_sources:
                    result.quota_sources.append(source)

    def _collect_targets(
        self,
        ticker: str,
        fiscal_year_end: Optional[str],
    ) -> Set[Tuple[int, int]]:
        targets: Set[Tuple[int, int]] = set()
        for filing in self._repository.list_filings_for_ticker(ticker):
            if not self._filing_triggers_transcript(filing):
                continue
            metrics = self._repository.list_metrics(str(filing["accession_number"]))
            try:
                targets.add(resolve_filing_fiscal_period(filing, fiscal_year_end, metrics))
            except (TypeError, ValueError):
                logger.warning(
                    "Could not map fiscal period for %s %s",
                    ticker,
                    filing.get("accession_number"),
                )
        for transcript in self._repository.list_transcripts_by_status("missing"):
            if str(transcript.get("ticker") or "").upper() != ticker:
                continue
            targets.add((int(transcript["fiscal_year"]), int(transcript["fiscal_quarter"])))
        return targets

    def _filing_triggers_transcript(self, filing: Dict[str, Any]) -> bool:
        form = base_form_type(str(filing.get("form_type") or ""))
        if form in PERIODIC_FORMS:
            return True
        if form == "8-K":
            items = filing.get("items") or []
            if filing_has_item_202(items):
                return True
            section = self._repository.get_section(
                str(filing["accession_number"]),
                "earnings_release",
            )
            return section is not None
        if form == "6-K":
            section = self._repository.get_section(
                str(filing["accession_number"]),
                "earnings_release",
            )
            return section is not None
        return False

    def _fetch_one(
        self,
        ticker: str,
        fiscal_year: int,
        fiscal_quarter: int,
        today: datetime,
    ) -> bool:
        payload = self._try_equibles(ticker, fiscal_year, fiscal_quarter, today)
        if payload is None:
            payload = self._try_alphavantage(ticker, fiscal_year, fiscal_quarter, today)
        if payload is None:
            self._store_missing(ticker, fiscal_year, fiscal_quarter)
            logger.info(
                "Transcript missing for %s %sQ%s; will retry for up to %s days",
                ticker,
                fiscal_year,
                fiscal_quarter,
                self._retry_days,
            )
            return False
        self._repository.upsert_transcript(
            {
                "ticker": ticker,
                "fiscal_year": fiscal_year,
                "fiscal_quarter": fiscal_quarter,
                "source": payload["source"],
                "call_date": payload.get("call_date"),
                "full_text": payload.get("full_text"),
                "speakers": payload.get("speakers") or [],
                "status": "available",
            }
        )
        logger.info(
            "Stored %s transcript for %s %sQ%s",
            payload["source"],
            ticker,
            fiscal_year,
            fiscal_quarter,
        )
        return True

    def _try_equibles(
        self,
        ticker: str,
        fiscal_year: int,
        fiscal_quarter: int,
        today: datetime,
    ) -> Optional[Dict[str, Any]]:
        if self._equibles is None:
            return None
        if not self._source_available(SOURCE_EQUIBLES, today, EQUIBLES_DAILY_LIMIT):
            return None
        try:
            payload = self._equibles.fetch_speakers(
                ticker,
                fiscal_year,
                fiscal_quarter,
                acquire_page=lambda: self._acquire_equibles_page(today),
            )
        except RateLimitError as exc:
            daily = bool((exc.details or {}).get("daily_quota", True))
            if daily:
                self._mark_quota(SOURCE_EQUIBLES, today)
            logger.warning("Equibles quota or rate limit for %s: %s", ticker, exc)
            return None
        except (AuthError, TranscriptFetchError, CryptoNewsAnalyzerError) as exc:
            logger.warning("Equibles transcript fetch failed for %s: %s", ticker, exc)
            return None
        remaining = payload.get("remaining")
        used = self._repository.transcript_source_request_count(SOURCE_EQUIBLES, today.date())
        if remaining == 0 or used >= EQUIBLES_DAILY_LIMIT:
            self._mark_quota(SOURCE_EQUIBLES, today)
        return payload

    def _acquire_equibles_page(self, today: datetime) -> None:
        """Reserve one Equibles request against the local daily cap."""
        if not self._source_available(SOURCE_EQUIBLES, today, EQUIBLES_DAILY_LIMIT):
            raise RateLimitError(
                "Equibles local daily cap reached before the next transcript page",
                service="equibles",
                details={"daily_quota": True, "local_cap": True},
            )
        used = self._repository.record_transcript_source_request(
            SOURCE_EQUIBLES,
            today.date(),
        )
        if used >= EQUIBLES_DAILY_LIMIT:
            self._mark_quota(SOURCE_EQUIBLES, today)

    def _try_alphavantage(
        self,
        ticker: str,
        fiscal_year: int,
        fiscal_quarter: int,
        today: datetime,
    ) -> Optional[Dict[str, Any]]:
        if self._alphavantage is None:
            return None
        existing = self._repository.get_transcript(ticker, fiscal_year, fiscal_quarter)
        if existing and existing.get("status") == "available":
            return None
        if not self._source_available(
            SOURCE_ALPHA_VANTAGE,
            today,
            ALPHA_VANTAGE_DAILY_LIMIT,
        ):
            return None
        try:
            payload = self._alphavantage.fetch_transcript(ticker, fiscal_year, fiscal_quarter)
        except RateLimitError as exc:
            self._repository.record_transcript_source_request(
                SOURCE_ALPHA_VANTAGE,
                today.date(),
            )
            self._mark_quota(SOURCE_ALPHA_VANTAGE, today)
            logger.warning("Alpha Vantage quota for %s: %s", ticker, exc)
            return None
        except (AuthError, TranscriptFetchError, CryptoNewsAnalyzerError) as exc:
            self._repository.record_transcript_source_request(
                SOURCE_ALPHA_VANTAGE,
                today.date(),
            )
            logger.warning("Alpha Vantage transcript fetch failed for %s: %s", ticker, exc)
            return None
        self._repository.record_transcript_source_request(SOURCE_ALPHA_VANTAGE, today.date())
        used = self._repository.transcript_source_request_count(
            SOURCE_ALPHA_VANTAGE,
            today.date(),
        )
        if used >= ALPHA_VANTAGE_DAILY_LIMIT:
            self._mark_quota(SOURCE_ALPHA_VANTAGE, today)
        return payload

    def _source_available(self, source: str, today: datetime, daily_limit: int) -> bool:
        if self._repository.transcript_source_quota_hit(source, today.date()):
            logger.info("%s quota already recorded for %s; skipping", source, today.date())
            return False
        used = self._repository.transcript_source_request_count(source, today.date())
        if used >= daily_limit:
            self._mark_quota(source, today)
            return False
        return True

    def _mark_quota(self, source: str, today: datetime) -> None:
        self._repository.record_transcript_source_quota(source, today.date())
        logger.warning("%s hit daily quota on %s; no further calls today", source, today.date())

    def _store_missing(self, ticker: str, fiscal_year: int, fiscal_quarter: int) -> None:
        existing = self._repository.get_transcript(ticker, fiscal_year, fiscal_quarter)
        self._repository.upsert_transcript(
            {
                "ticker": ticker,
                "fiscal_year": fiscal_year,
                "fiscal_quarter": fiscal_quarter,
                "source": None if existing is None else existing.get("source"),
                "call_date": None if existing is None else existing.get("call_date"),
                "full_text": None if existing is None else existing.get("full_text"),
                "speakers": [] if existing is None else existing.get("speakers") or [],
                "status": "missing",
            }
        )

    def _within_retry_window(self, transcript: Dict[str, Any], today: datetime) -> bool:
        created = _parse_datetime(transcript.get("created_at"))
        if created is None:
            return True
        return today - created <= timedelta(days=self._retry_days)

    def _utc_today(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)


def _parse_datetime(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
