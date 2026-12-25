"""Fetch analyst consensus from yfinance without treating failures as empty tables.

Unit tests inject a ticker factory so they never call live Yahoo Finance.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Protocol

from .edgar_client import RateLimiter

logger = logging.getLogger(__name__)

DEFAULT_YFINANCE_REQUESTS_PER_SECOND = 1.0
PERIOD_LABELS = ("0q", "+1q", "0y", "+1y")


class YFinanceTicker(Protocol):
    """Subset of the yfinance Ticker API used by consensus snapshots."""

    def get_earnings_estimate(
        self, as_dict: bool = False, methodology: Optional[str] = None
    ) -> Any: ...

    def get_revenue_estimate(self, as_dict: bool = False) -> Any: ...

    def get_calendar(self) -> Dict[str, Any]: ...


@dataclass
class ConsensusPeriod:
    """One consensus period extracted from yfinance estimate tables."""

    period_label: str
    eps_avg: Optional[float] = None
    revenue_avg: Optional[float] = None
    eps_analysts: Optional[int] = None
    revenue_analysts: Optional[int] = None
    fiscal_period_end: Optional[date] = None


@dataclass
class ConsensusFetchResult:
    """Outcome of one yfinance consensus fetch.

    `ok` means at least one estimate was returned. `empty` means Yahoo
    answered with no usable consensus table. `failed` means the request
    itself failed and callers must keep any older snapshot.
    """

    ticker: str
    status: str
    periods: List[ConsensusPeriod] = field(default_factory=list)
    next_earnings_date: Optional[date] = None
    error_message: Optional[str] = None

    @property
    def failed(self) -> bool:
        return self.status == "failed"

    @property
    def empty(self) -> bool:
        return self.status == "empty"


class YFinanceConsensusClient:
    """Rate-limited yfinance adapter for EPS and revenue consensus."""

    def __init__(
        self,
        *,
        ticker_factory: Optional[Callable[[str], YFinanceTicker]] = None,
        sleeper: Optional[Callable[[float], None]] = None,
        clock: Optional[Callable[[], float]] = None,
        max_requests_per_second: float = DEFAULT_YFINANCE_REQUESTS_PER_SECOND,
    ):
        self._ticker_factory = ticker_factory or _default_ticker_factory
        limiter_kwargs: Dict[str, Any] = {"max_per_second": max_requests_per_second}
        if sleeper is not None:
            limiter_kwargs["sleeper"] = sleeper
        if clock is not None:
            limiter_kwargs["clock"] = clock
        self._rate_limiter = RateLimiter(**limiter_kwargs)

    def fetch_consensus(self, ticker: str) -> ConsensusFetchResult:
        """Fetch consensus estimates and the next earnings date for one ticker."""
        symbol = str(ticker).upper()
        self._rate_limiter.wait()
        try:
            handle = self._ticker_factory(symbol)
            earnings = handle.get_earnings_estimate(as_dict=True)
            revenue = handle.get_revenue_estimate(as_dict=True)
            calendar = handle.get_calendar() or {}
        except Exception as exc:
            logger.warning("yfinance consensus fetch failed ticker=%s: %s", symbol, exc)
            return ConsensusFetchResult(
                ticker=symbol,
                status="failed",
                error_message=str(exc),
            )

        periods = _periods_from_tables(earnings, revenue, calendar)
        next_earnings = _next_earnings_date(calendar)
        if not periods:
            return ConsensusFetchResult(
                ticker=symbol,
                status="empty",
                next_earnings_date=next_earnings,
            )
        return ConsensusFetchResult(
            ticker=symbol,
            status="ok",
            periods=periods,
            next_earnings_date=next_earnings,
        )


def _default_ticker_factory(ticker: str) -> YFinanceTicker:
    import yfinance as yf  # type: ignore[import-untyped]

    handle: YFinanceTicker = yf.Ticker(ticker)
    return handle


def _periods_from_tables(
    earnings: Any,
    revenue: Any,
    calendar: Dict[str, Any],
) -> List[ConsensusPeriod]:
    earnings_map = _table_as_period_map(earnings)
    revenue_map = _table_as_period_map(revenue)
    labels = [label for label in PERIOD_LABELS if label in earnings_map or label in revenue_map]
    extra = [label for label in list(earnings_map) + list(revenue_map) if label not in labels]
    periods: List[ConsensusPeriod] = []
    for label in labels + extra:
        eps_row = earnings_map.get(label) or {}
        rev_row = revenue_map.get(label) or {}
        period = ConsensusPeriod(
            period_label=str(label),
            eps_avg=_as_float(eps_row.get("avg")),
            revenue_avg=_as_float(rev_row.get("avg")),
            eps_analysts=_as_int(eps_row.get("numberOfAnalysts")),
            revenue_analysts=_as_int(rev_row.get("numberOfAnalysts")),
        )
        if period.eps_avg is None and period.revenue_avg is None:
            continue
        periods.append(period)

    if periods:
        return periods

    calendar_eps = _as_float(calendar.get("Earnings Average"))
    calendar_revenue = _as_float(calendar.get("Revenue Average"))
    if calendar_eps is None and calendar_revenue is None:
        return []
    return [
        ConsensusPeriod(
            period_label="0q",
            eps_avg=calendar_eps,
            revenue_avg=calendar_revenue,
        )
    ]


def _table_as_period_map(table: Any) -> Dict[str, Dict[str, Any]]:
    if table is None:
        return {}
    if hasattr(table, "empty") and bool(table.empty):
        return {}
    if hasattr(table, "to_dict") and not isinstance(table, dict):
        table = table.to_dict()
    if not isinstance(table, dict) or not table:
        return {}

    first_value = next(iter(table.values()))
    period_map: Dict[str, Dict[str, Any]] = {}
    if isinstance(first_value, dict):
        # yfinance as_dict=True is column -> {period: value}
        columns = table
        labels: set[str] = set()
        for column_values in columns.values():
            if isinstance(column_values, dict):
                labels.update(str(key) for key in column_values)
        for label in labels:
            period_map[label] = {
                str(column): values.get(label) if isinstance(values, dict) else None
                for column, values in columns.items()
            }
        return period_map

    # Row-oriented fixture: {period: {avg: ..., numberOfAnalysts: ...}}
    for label, row in table.items():
        if isinstance(row, dict):
            period_map[str(label)] = row
    return period_map


def _next_earnings_date(calendar: Dict[str, Any]) -> Optional[date]:
    raw = calendar.get("Earnings Date")
    values: List[Any]
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        values = list(raw)
    else:
        values = [raw]
    dates = [_as_date(value) for value in values]
    upcoming = [item for item in dates if item is not None]
    if not upcoming:
        return None
    return min(upcoming)


def _as_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number):
        return None
    return number


def _as_int(value: Any) -> Optional[int]:
    number = _as_float(value)
    if number is None:
        return None
    return int(number)


def _as_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).date()
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value)
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None
