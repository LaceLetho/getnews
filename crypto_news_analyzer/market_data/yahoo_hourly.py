"""Yahoo Finance 1h chart client for US/HK/KR cash-session bars.

Fetches ``interval=1h`` bars with ``includePrePost=true`` so US pre-market and
after-hours prints are included. Close-to-close returns are computed only from
adjacent Yahoo closes. Fetch failures are logged at ERROR and never raised to
the caller, so a single tick miss cannot break the news report.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests  # type: ignore[import-untyped]

logger = logging.getLogger(__name__)

YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_LOOKBACK = timedelta(days=7)
DEFAULT_RETRY_BACKOFF_SECONDS = 0.5
MAX_SAME_SESSION_GAP_SECONDS = 90 * 60
HK_TIMEZONE = ZoneInfo("Asia/Hong_Kong")
HK_LUNCH_START_HOUR = 12
HK_AFTERNOON_START_HOUR = 13
REQUEST_HEADERS = {
    "User-Agent": "crypto-news-analyzer/1.0",
    "Accept": "application/json",
}


@dataclass(frozen=True)
class YahooHourlyBar:
    """One completed Yahoo 1h bar.

    Attributes:
        tick: Original report tick, such as ``NVDA`` or ``0700.HK``.
        symbol: Yahoo chart symbol, kept identical to the stock tick.
        bar_start: Bar open time in UTC.
        close_time: Bar close time in UTC. Report rows should use this instant.
        close: Bar close price.
    """

    tick: str
    symbol: str
    bar_start: datetime
    close_time: datetime
    close: float


@dataclass(frozen=True)
class YahooHourlyReturn:
    """Close-to-close hourly return computed inside the Yahoo series.

    Attributes:
        tick: Original report tick.
        symbol: Yahoo chart symbol.
        close_time: Close time of the current bar, UTC.
        close: Current Yahoo close.
        previous_close: Previous Yahoo close from the same series.
        return_pct: ``(close / previous_close - 1) * 100``.
        venue: Always ``yahoo``.
    """

    tick: str
    symbol: str
    close_time: datetime
    close: float
    previous_close: float
    return_pct: float
    venue: str = "yahoo"


def to_yahoo_symbol(tick: str) -> str:
    """Return the Yahoo chart symbol for a report tick.

    US/HK/KR stock ticks stay unchanged after strip/uppercase, for example
    ``NVDA``, ``0700.HK``, and ``005930.KS``.

    Args:
        tick: Original tick from analysis output.

    Returns:
        Yahoo symbol string. Empty input stays empty.
    """
    return (tick or "").strip().upper()


def fetch_yahoo_hourly_bars(
    tick: str,
    start: datetime,
    end: datetime,
    *,
    lookback: timedelta = DEFAULT_LOOKBACK,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    session: Optional[requests.Session] = None,
) -> List[YahooHourlyBar]:
    """Fetch completed Yahoo 1h bars covering ``[start - lookback, end]``.

    Args:
        tick: Original report tick.
        start: Window start. Lookback bars before this instant are included so
            the first in-window return can use a prior Yahoo close.
        end: Window end.
        lookback: Extra history requested before ``start``.
        timeout: Per-request timeout in seconds.
        max_retries: Maximum attempts, including the first try.
        session: Optional ``requests.Session`` for tests or connection reuse.

    Returns:
        Parsed bars sorted by ``bar_start``. Empty on miss or error.
    """
    client = YahooHourlyClient(
        timeout=timeout,
        max_retries=max_retries,
        lookback=lookback,
        session=session,
    )
    return client.fetch_bars(tick, start, end)


def compute_yahoo_hourly_returns(
    bars: Sequence[YahooHourlyBar],
    start: datetime,
    end: datetime,
    *,
    tick: Optional[str] = None,
    symbol: Optional[str] = None,
) -> List[YahooHourlyReturn]:
    """Compute Yahoo-only close-to-close returns for bars closing in ``[start, end]``.

    The previous close always comes from the prior bar in ``bars``. Bars before
    ``start`` may supply that previous close and are omitted from the result.

    Args:
        bars: Yahoo bars for one tick, any order.
        start: Inclusive window start, compared against ``close_time``.
        end: Inclusive window end, compared against ``close_time``.
        tick: Original tick used in ERROR logs when a previous close is missing.
        symbol: Yahoo symbol used in ERROR logs.

    Returns:
        Hourly returns whose ``close_time`` falls inside the window.
    """
    window_start = _as_utc(start)
    window_end = _as_utc(end)
    ordered = sorted(bars, key=lambda bar: bar.bar_start)
    resolved_tick = tick or (ordered[0].tick if ordered else "")
    resolved_symbol = symbol or (ordered[0].symbol if ordered else to_yahoo_symbol(resolved_tick))

    returns: List[YahooHourlyReturn] = []
    previous: Optional[YahooHourlyBar] = None
    for bar in ordered:
        in_window = window_start <= bar.close_time <= window_end
        if previous is None:
            if in_window:
                _log_fetch_failure(
                    resolved_tick,
                    [resolved_symbol] if resolved_symbol else [],
                    "missing previous close",
                )
            previous = bar
            continue
        if previous.close == 0:
            if in_window:
                _log_fetch_failure(
                    resolved_tick,
                    [resolved_symbol] if resolved_symbol else [],
                    "missing previous close",
                )
            previous = bar
            continue
        if in_window:
            return_pct = (bar.close / previous.close - 1.0) * 100.0
            returns.append(
                YahooHourlyReturn(
                    tick=bar.tick,
                    symbol=bar.symbol,
                    close_time=bar.close_time,
                    close=bar.close,
                    previous_close=previous.close,
                    return_pct=return_pct,
                )
            )
        previous = bar
    return returns


def get_yahoo_hourly_returns(
    tick: str,
    start: datetime,
    end: datetime,
    *,
    lookback: timedelta = DEFAULT_LOOKBACK,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    session: Optional[requests.Session] = None,
) -> List[YahooHourlyReturn]:
    """Fetch Yahoo 1h bars and return in-window close-to-close hourly returns.

    This is the main entry point for the later report pipeline. Failures are
    logged and produce an empty list.

    Args:
        tick: Original report tick.
        start: Inclusive window start.
        end: Inclusive window end.
        lookback: Extra history requested before ``start``.
        timeout: Per-request timeout in seconds.
        max_retries: Maximum attempts, including the first try.
        session: Optional ``requests.Session``.

    Returns:
        Yahoo hourly returns for ``tick``. Empty on miss or error.
    """
    client = YahooHourlyClient(
        timeout=timeout,
        max_retries=max_retries,
        lookback=lookback,
        session=session,
    )
    return client.get_returns(tick, start, end)


class YahooHourlyClient:
    """HTTP client for Yahoo 1h cash-session bars."""

    def __init__(
        self,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        lookback: timedelta = DEFAULT_LOOKBACK,
        retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
        session: Optional[requests.Session] = None,
    ) -> None:
        """Initialize the Yahoo hourly client.

        Args:
            timeout: Per-request timeout in seconds.
            max_retries: Maximum attempts, including the first try.
            lookback: Extra history requested before the analysis window.
            retry_backoff_seconds: Base delay between retries.
            session: Optional shared ``requests.Session``.
        """
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        self.lookback = lookback
        self.retry_backoff_seconds = retry_backoff_seconds
        self.session = session or requests.Session()
        self.session.headers.update(REQUEST_HEADERS)

    def fetch_bars(self, tick: str, start: datetime, end: datetime) -> List[YahooHourlyBar]:
        """Fetch completed Yahoo 1h bars for ``tick``.

        Args:
            tick: Original report tick.
            start: Window start. Requests also cover ``start - lookback``.
            end: Window end.

        Returns:
            Parsed bars. Empty on miss or error. Never raises.
        """
        symbol = to_yahoo_symbol(tick)
        attempted = [symbol] if symbol else []
        try:
            if not symbol:
                _log_fetch_failure(tick, attempted, "empty tick")
                return []

            window_start = _as_utc(start)
            window_end = _as_utc(end)
            fetch_start = window_start - self.lookback
            payload = self._request_chart(symbol, fetch_start, window_end)
            bars = parse_yahoo_chart_bars(
                payload,
                tick=tick,
                symbol=symbol,
                window_end=window_end,
            )
            if not bars:
                _log_fetch_failure(tick, attempted, "no data")
                return []
            return bars
        except Exception as exc:
            _log_fetch_failure(tick, attempted, _reason_from_exception(exc))
            return []

    def get_returns(self, tick: str, start: datetime, end: datetime) -> List[YahooHourlyReturn]:
        """Fetch bars and compute Yahoo-only hourly returns.

        Args:
            tick: Original report tick.
            start: Inclusive window start.
            end: Inclusive window end.

        Returns:
            In-window hourly returns. Empty on miss or error. Never raises.
        """
        try:
            bars = self.fetch_bars(tick, start, end)
            if not bars:
                return []
            symbol = to_yahoo_symbol(tick)
            return compute_yahoo_hourly_returns(
                bars,
                start,
                end,
                tick=tick,
                symbol=symbol,
            )
        except Exception as exc:
            symbol = to_yahoo_symbol(tick)
            _log_fetch_failure(tick, [symbol] if symbol else [], _reason_from_exception(exc))
            return []

    def _request_chart(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
    ) -> Dict[str, Any]:
        """GET the Yahoo chart payload with timeout and limited retries.

        Args:
            symbol: Yahoo chart symbol.
            start: Inclusive fetch start.
            end: Inclusive fetch end.

        Returns:
            Parsed JSON object.

        Raises:
            YahooHourlyFetchError: After retries are exhausted or the payload is invalid.
        """
        url = YAHOO_CHART_URL.format(symbol=quote(symbol, safe="."))
        params = {
            "interval": "1h",
            "period1": str(int(start.timestamp())),
            "period2": str(int(end.timestamp())),
            "includePrePost": "true",
        }
        last_error: Optional[Exception] = None
        attempts = self.max_retries
        for attempt in range(attempts):
            try:
                response = self.session.get(url, params=params, timeout=self.timeout)
                status = response.status_code
                if status == 429 or status >= 500:
                    last_error = YahooHourlyFetchError(f"HTTP {status}")
                    if attempt < attempts - 1:
                        self._sleep_before_retry(attempt)
                        continue
                    raise last_error
                if status >= 400:
                    raise YahooHourlyFetchError(f"HTTP {status}")
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise YahooHourlyFetchError("invalid JSON") from exc
                if not isinstance(payload, dict):
                    raise YahooHourlyFetchError("invalid JSON")
                chart_error = _chart_error_reason(payload)
                if chart_error:
                    raise YahooHourlyFetchError(chart_error)
                return payload
            except YahooHourlyFetchError:
                raise
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = exc
                if attempt < attempts - 1:
                    self._sleep_before_retry(attempt)
                    continue
                raise YahooHourlyFetchError(_reason_from_exception(exc)) from exc
            except requests.RequestException as exc:
                raise YahooHourlyFetchError(_reason_from_exception(exc)) from exc
        raise YahooHourlyFetchError(_reason_from_exception(last_error) if last_error else "no data")

    def _sleep_before_retry(self, attempt: int) -> None:
        delay = self.retry_backoff_seconds * (2**attempt)
        if delay > 0:
            time.sleep(delay)


class YahooHourlyFetchError(Exception):
    """Internal fetch error carrying a short reason for ERROR logs."""


def parse_yahoo_chart_bars(
    payload: Dict[str, Any],
    *,
    tick: str,
    symbol: str,
    window_end: Optional[datetime] = None,
) -> List[YahooHourlyBar]:
    """Parse a Yahoo v8 chart payload into completed 1h bars.

    Live snapshot timestamps with non-zero seconds are dropped. Null closes are
    skipped. HK lunch bars are omitted. ``close_time`` uses the next bar only
    when that bar is still inside the same trading session; otherwise it uses
    the session end when it falls within 90 minutes, otherwise ``bar_start + 1h``.
    HK morning bars close no later than 12:00 HKT.

    Args:
        payload: Yahoo chart JSON object.
        tick: Original report tick.
        symbol: Yahoo chart symbol.
        window_end: If set, bars whose close is after this instant are omitted.

    Returns:
        Completed bars sorted by start time.
    """
    result = _first_chart_result(payload)
    if result is None:
        return []

    timestamps = result.get("timestamp") or []
    quote = _first_quote(result)
    closes = quote.get("close") or []
    if not timestamps or not closes:
        return []

    session_periods = _extract_session_periods(result.get("meta") or {})
    raw_points: List[Tuple[int, float]] = []
    for index, raw_ts in enumerate(timestamps):
        if index >= len(closes):
            break
        close = closes[index]
        if close is None:
            continue
        try:
            timestamp = int(raw_ts)
            close_price = float(close)
        except (TypeError, ValueError):
            continue
        if timestamp % 60 != 0:
            continue
        if _is_hk_lunch_bar(symbol, timestamp):
            continue
        raw_points.append((timestamp, close_price))

    raw_points.sort(key=lambda item: item[0])
    end_utc = _as_utc(window_end) if window_end is not None else None
    bars: List[YahooHourlyBar] = []
    for index, (timestamp, close_price) in enumerate(raw_points):
        bar_start = datetime.fromtimestamp(timestamp, tz=timezone.utc)
        next_start: Optional[datetime] = None
        if index + 1 < len(raw_points):
            next_start = datetime.fromtimestamp(raw_points[index + 1][0], tz=timezone.utc)
        close_time = _resolve_close_time(bar_start, next_start, session_periods, symbol)
        if end_utc is not None and close_time > end_utc:
            continue
        bars.append(
            YahooHourlyBar(
                tick=tick,
                symbol=symbol,
                bar_start=bar_start,
                close_time=close_time,
                close=close_price,
            )
        )
    return bars


def clip_yahoo_hourly_bars(
    bars: Sequence[YahooHourlyBar],
    start: datetime,
    end: datetime,
) -> List[YahooHourlyBar]:
    """Keep bars whose close time falls inside ``[start, end]``.

    Args:
        bars: Parsed Yahoo bars.
        start: Inclusive window start.
        end: Inclusive window end.

    Returns:
        Windowed bars in close-time order.
    """
    window_start = _as_utc(start)
    window_end = _as_utc(end)
    clipped = [bar for bar in bars if window_start <= bar.close_time <= window_end]
    clipped.sort(key=lambda bar: bar.close_time)
    return clipped


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _log_fetch_failure(tick: str, symbols: Sequence[str], reason: str) -> None:
    symbol_text = ",".join(symbols) if symbols else ""
    logger.error(
        "小时行情获取失败: tick=%s venue=yahoo symbols=%s reason=%s",
        tick,
        symbol_text,
        reason,
    )


def _reason_from_exception(exc: Optional[BaseException]) -> str:
    if exc is None:
        return "unknown error"
    if isinstance(exc, YahooHourlyFetchError):
        return str(exc) or "fetch error"
    if isinstance(exc, requests.Timeout):
        return "timeout"
    if isinstance(exc, requests.ConnectionError):
        return "connection error"
    message = str(exc).strip()
    return message or exc.__class__.__name__


def _chart_error_reason(payload: Dict[str, Any]) -> Optional[str]:
    chart = payload.get("chart")
    if not isinstance(chart, dict):
        return "invalid chart payload"
    error = chart.get("error")
    if not error:
        return None
    if isinstance(error, dict):
        description = error.get("description") or error.get("code")
        if description:
            return str(description)
    return str(error)


def _first_chart_result(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    chart = payload.get("chart")
    if not isinstance(chart, dict):
        return None
    result = chart.get("result")
    if not isinstance(result, list) or not result:
        return None
    first = result[0]
    if not isinstance(first, dict):
        return None
    return first


def _first_quote(result: Dict[str, Any]) -> Dict[str, Any]:
    indicators = result.get("indicators")
    if not isinstance(indicators, dict):
        return {}
    quotes = indicators.get("quote")
    if not isinstance(quotes, list) or not quotes:
        return {}
    quote = quotes[0]
    if not isinstance(quote, dict):
        return {}
    return quote


def _extract_session_periods(meta: Dict[str, Any]) -> List[Tuple[int, int]]:
    periods: List[Tuple[int, int]] = []
    trading_periods = meta.get("tradingPeriods")
    periods.extend(_flatten_trading_periods(trading_periods))
    current = meta.get("currentTradingPeriod")
    periods.extend(_flatten_trading_periods(current))
    unique = sorted(set(periods))
    return unique


def _flatten_trading_periods(node: Any) -> List[Tuple[int, int]]:
    periods: List[Tuple[int, int]] = []
    if isinstance(node, dict):
        if "start" in node and "end" in node:
            parsed = _parse_period(node)
            if parsed is not None:
                periods.append(parsed)
            return periods
        for value in node.values():
            periods.extend(_flatten_trading_periods(value))
        return periods
    if isinstance(node, list):
        for item in node:
            periods.extend(_flatten_trading_periods(item))
    return periods


def _parse_period(node: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    try:
        start = int(node["start"])
        end = int(node["end"])
    except (KeyError, TypeError, ValueError):
        return None
    if end <= start:
        return None
    return start, end


def _resolve_close_time(
    bar_start: datetime,
    next_start: Optional[datetime],
    session_periods: Iterable[Tuple[int, int]],
    symbol: str,
) -> datetime:
    start_ts = int(bar_start.timestamp())
    session_end = _session_end_for_bar(start_ts, session_periods)
    close_time: datetime
    if next_start is not None:
        next_ts = int(next_start.timestamp())
        gap = next_ts - start_ts
        next_in_session = session_end is None or next_ts < session_end
        if 0 < gap <= MAX_SAME_SESSION_GAP_SECONDS and next_in_session:
            close_time = next_start
        elif (
            session_end is not None
            and start_ts < session_end <= start_ts + MAX_SAME_SESSION_GAP_SECONDS
        ):
            close_time = datetime.fromtimestamp(session_end, tz=timezone.utc)
        else:
            close_time = bar_start + timedelta(hours=1)
    elif (
        session_end is not None
        and start_ts < session_end <= start_ts + MAX_SAME_SESSION_GAP_SECONDS
    ):
        close_time = datetime.fromtimestamp(session_end, tz=timezone.utc)
    else:
        close_time = bar_start + timedelta(hours=1)
    return _cap_hk_morning_close(symbol, bar_start, close_time)


def _session_end_for_bar(
    start_ts: int,
    session_periods: Iterable[Tuple[int, int]],
) -> Optional[int]:
    matching_ends = [end for start, end in session_periods if start <= start_ts < end]
    if not matching_ends:
        return None
    return min(matching_ends)


def _is_hk_symbol(symbol: str) -> bool:
    return symbol.upper().endswith(".HK")


def _is_hk_lunch_bar(symbol: str, timestamp: int) -> bool:
    if not _is_hk_symbol(symbol):
        return False
    local = datetime.fromtimestamp(timestamp, tz=HK_TIMEZONE)
    return HK_LUNCH_START_HOUR <= local.hour < HK_AFTERNOON_START_HOUR


def _cap_hk_morning_close(symbol: str, bar_start: datetime, close_time: datetime) -> datetime:
    if not _is_hk_symbol(symbol):
        return close_time
    local_start = bar_start.astimezone(HK_TIMEZONE)
    if local_start.hour >= HK_LUNCH_START_HOUR:
        return close_time
    noon = local_start.replace(
        hour=HK_LUNCH_START_HOUR,
        minute=0,
        second=0,
        microsecond=0,
    )
    noon_utc = noon.astimezone(timezone.utc)
    if bar_start < noon_utc < close_time:
        return noon_utc
    return close_time
