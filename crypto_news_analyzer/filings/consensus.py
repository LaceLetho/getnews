"""Snapshot yfinance consensus at most daily, with a denser pre-filing cadence."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

from ..storage.filing_repository import FilingRepository
from ..utils.errors import ConfigError
from .nasdaq_check import NasdaqConsensusChecker
from .yfinance_client import ConsensusFetchResult, YFinanceConsensusClient

logger = logging.getLogger(__name__)

DEFAULT_PRE_FILING_DAYS = 10
SNAPSHOT_SOURCE = "yfinance"


def load_pre_filing_days(explicit: Optional[int] = None) -> int:
    """Return the pre-filing denser snapshot window in days."""
    if explicit is not None:
        days = int(explicit)
    else:
        raw = os.getenv("CONSENSUS_PRE_FILING_DAYS", str(DEFAULT_PRE_FILING_DAYS)).strip()
        try:
            days = int(raw)
        except ValueError as exc:
            raise ConfigError(
                "CONSENSUS_PRE_FILING_DAYS must be a positive integer",
                config_field="CONSENSUS_PRE_FILING_DAYS",
            ) from exc
    if days <= 0:
        raise ConfigError(
            "CONSENSUS_PRE_FILING_DAYS must be a positive integer",
            config_field="CONSENSUS_PRE_FILING_DAYS",
        )
    return days


@dataclass
class SnapshotRoundResult:
    """Counts from one consensus snapshot pass."""

    snapshotted: int = 0
    skipped: int = 0
    empty: int = 0
    failed: int = 0
    nasdaq_mismatches: int = 0
    snapshotted_tickers: List[str] = field(default_factory=list)
    failed_tickers: List[str] = field(default_factory=list)
    rate_limited: bool = False


class ConsensusSnapshotter:
    """Fetch and store consensus snapshots for enabled filing issuers."""

    def __init__(
        self,
        repository: FilingRepository,
        client: YFinanceConsensusClient,
        *,
        nasdaq_checker: Optional[NasdaqConsensusChecker] = None,
        pre_filing_days: Optional[int] = None,
        now_fn: Optional[Any] = None,
    ):
        self._repository = repository
        self._client = client
        self._nasdaq_checker = nasdaq_checker
        self._pre_filing_days = load_pre_filing_days(pre_filing_days)
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    def snapshot_enabled_issuers(self) -> SnapshotRoundResult:
        """Snapshot enabled issuers. A failed fetch never replaces an older row."""
        result = SnapshotRoundResult()
        now = self._now()
        for issuer in self._repository.list_issuers(enabled_only=True):
            ticker = str(issuer["ticker"])
            try:
                outcome = self._snapshot_issuer(ticker, now, result)
            except Exception as exc:
                result.failed += 1
                result.failed_tickers.append(ticker)
                logger.exception("Consensus snapshot failed ticker=%s: %s", ticker, exc)
                continue
            if outcome == "rate_limited":
                result.rate_limited = True
                break
        return result

    def _snapshot_issuer(
        self,
        ticker: str,
        now: datetime,
        result: SnapshotRoundResult,
    ) -> str:
        latest = self._repository.get_latest_consensus_snapshot(ticker)
        fetch = self._client.fetch_consensus(ticker)
        if fetch.failed:
            if _is_rate_limited(fetch.error_message):
                result.failed += 1
                result.failed_tickers.append(ticker)
                logger.warning(
                    "yfinance rate limited ticker=%s; keeping prior snapshot",
                    ticker,
                )
                return "rate_limited"
            result.failed += 1
            result.failed_tickers.append(ticker)
            logger.warning(
                "yfinance request failed ticker=%s; keeping prior snapshot: %s",
                ticker,
                fetch.error_message,
            )
            return "failed"

        if not self._snapshot_due(latest, now, fetch.next_earnings_date):
            result.skipped += 1
            return "skipped"

        as_of = now.astimezone(timezone.utc).replace(tzinfo=None)
        if fetch.empty:
            self._repository.insert_consensus_snapshot(
                {
                    "ticker": ticker,
                    "as_of": as_of,
                    "period_label": None,
                    "fiscal_period_end": None,
                    "eps_avg": None,
                    "revenue_avg": None,
                    "eps_analysts": None,
                    "revenue_analysts": None,
                    "source": SNAPSHOT_SOURCE,
                }
            )
            result.empty += 1
            result.snapshotted += 1
            result.snapshotted_tickers.append(ticker)
            logger.info("Stored empty consensus snapshot ticker=%s as_of=%s", ticker, as_of)
            return "empty"

        for period in fetch.periods:
            self._repository.insert_consensus_snapshot(
                {
                    "ticker": ticker,
                    "as_of": as_of,
                    "period_label": period.period_label,
                    "fiscal_period_end": period.fiscal_period_end,
                    "eps_avg": period.eps_avg,
                    "revenue_avg": period.revenue_avg,
                    "eps_analysts": period.eps_analysts,
                    "revenue_analysts": period.revenue_analysts,
                    "source": SNAPSHOT_SOURCE,
                }
            )
        result.snapshotted += 1
        result.snapshotted_tickers.append(ticker)
        self._run_nasdaq_check(ticker, fetch, result)
        logger.info(
            "Stored consensus snapshot ticker=%s as_of=%s periods=%s",
            ticker,
            as_of,
            [period.period_label for period in fetch.periods],
        )
        return "ok"

    def _snapshot_due(
        self,
        latest: Optional[Dict[str, Any]],
        now: datetime,
        next_earnings_date: Optional[date],
    ) -> bool:
        if latest is None:
            return True
        latest_as_of = _parse_datetime(latest.get("as_of"))
        if latest_as_of is None:
            return True
        if _in_pre_filing_window(now.date(), next_earnings_date, self._pre_filing_days):
            return latest_as_of < now.replace(tzinfo=None)
        return latest_as_of.date() < now.date()

    def _run_nasdaq_check(
        self,
        ticker: str,
        fetch: ConsensusFetchResult,
        result: SnapshotRoundResult,
    ) -> None:
        if self._nasdaq_checker is None:
            return
        quarterly = next((period for period in fetch.periods if period.period_label == "0q"), None)
        if quarterly is None and fetch.periods:
            quarterly = fetch.periods[0]
        if quarterly is None:
            return
        check = self._nasdaq_checker.check(
            ticker,
            yfinance_eps=quarterly.eps_avg,
            yfinance_revenue=quarterly.revenue_avg,
        )
        if check.mismatch:
            result.nasdaq_mismatches += 1

    def _now(self) -> datetime:
        now = self._now_fn()
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)


def _in_pre_filing_window(
    today: date,
    next_earnings_date: Optional[date],
    window_days: int,
) -> bool:
    if next_earnings_date is None:
        return False
    delta = (next_earnings_date - today).days
    return 0 <= delta <= window_days


def _parse_datetime(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    text = str(value).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _is_rate_limited(message: Optional[str]) -> bool:
    text = str(message or "").lower()
    return "rate limit" in text or "too many requests" in text or "429" in text
