"""Cached, session-isolated 1/3/6 hour own and relative market alerts.

Fetches only market-enabled watchlist symbols and the benchmarks required for
comparison. Source selection uses the watchlist item's explicit market and does
not classify US stocks from Binance listings. Missing data omits the alerts
section and never raises into news analysis.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .binance_perp_hourly import (
    DEFAULT_TIMEOUT_SECONDS as BINANCE_DEFAULT_TIMEOUT_SECONDS,
    BinanceContract,
    BinanceHourlyBar,
    BinancePerpHourlyClient,
    is_binance_session_fill_hour,
    map_tick_to_candidate_symbols,
)
from .yahoo_hourly import (
    DEFAULT_TIMEOUT_SECONDS as YAHOO_DEFAULT_TIMEOUT_SECONDS,
    YahooHourlyBar,
    fetch_yahoo_hourly_bars,
)

logger = logging.getLogger(__name__)

UTC = timezone.utc
US_TZ = ZoneInfo("America/New_York")
BEIJING_TZ = timezone(timedelta(hours=8))
ONE_HOUR = timedelta(hours=1)
MAD_SCALE = 1.4826
YAHOO_SOURCE = "yahoo"
BINANCE_SOURCE = "binance"
US_BENCHMARK_SYMBOL = "QQQ"
CRYPTO_BENCHMARK_SYMBOL = "BTC"
DEFAULT_PERIODS = (1, 3, 6)

YahooBarsFn = Callable[[str, datetime, datetime], Sequence[YahooHourlyBar]]
BinanceBarsFn = Callable[[str, datetime, datetime], Sequence[BinanceHourlyBar]]
_FETCH_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="market-alerts")
_FETCH_SLOT_COND = threading.Condition()
_ACTIVE_FETCHES = 0

_US_SESSION_CONTRACT = BinanceContract(
    symbol="",
    base_asset="",
    quote_asset="USDT",
    contract_type="TRADIFI_PERPETUAL",
    status="TRADING",
    underlying_type="EQUITY",
    underlying_sub_type=(),
)
_HK_SESSION_CONTRACT = BinanceContract(
    symbol="",
    base_asset="",
    quote_asset="USDT",
    contract_type="TRADIFI_PERPETUAL",
    status="TRADING",
    underlying_type="HK_EQUITY",
    underlying_sub_type=(),
)
_KR_SESSION_CONTRACT = BinanceContract(
    symbol="",
    base_asset="",
    quote_asset="USDT",
    contract_type="TRADIFI_PERPETUAL",
    status="TRADING",
    underlying_type="KR_EQUITY",
    underlying_sub_type=(),
)


@dataclass(frozen=True)
class MarketAlertConfig:
    """Tunable anomaly thresholds and fetch limits."""

    lookback_days: int = 30
    extra_lookback_hours: int = 6
    periods_hours: Tuple[int, ...] = DEFAULT_PERIODS
    z_threshold: float = 3.0
    priority_z_threshold: float = 5.0
    magnitude_pct_per_sqrt_hour: float = 0.5
    fallback_magnitude_pct_per_sqrt_hour: float = 2.0
    min_samples: int = 15
    mad_epsilon: float = 1e-12
    max_concurrency: int = 4
    total_timeout_seconds: float = 8.0
    max_alert_lines: int = 10
    us_benchmark_symbol: str = US_BENCHMARK_SYMBOL
    crypto_benchmark_symbol: str = CRYPTO_BENCHMARK_SYMBOL


@dataclass(frozen=True)
class WatchlistAlertItem:
    """Watchlist contract accepted before storage lands."""

    id: str
    name: str
    aliases: Tuple[str, ...]
    market: str
    symbol: Optional[str]
    news_enabled: bool
    market_enabled: bool


@dataclass(frozen=True)
class HourlyClose:
    """One closed hourly price from a single venue."""

    close_time: datetime
    close: float
    source: str


@dataclass(frozen=True)
class MarketAlert:
    """One merged anomaly for a watchlist symbol."""

    item_id: str
    symbol: str
    name: str
    market: str
    source: str
    session: str
    period_hours: int
    direction: str
    own_return_pct: float
    relative_return_pct: Optional[float]
    z_score: float
    priority: bool
    close_time: datetime
    trigger: str
    benchmark_symbol: Optional[str] = None
    score_kind: str = "robust_z"
    score_threshold: Optional[float] = None


@dataclass
class MarketAlertResult:
    """Detected alerts ready for later screening injection."""

    alerts: List[MarketAlert] = field(default_factory=list)
    lines: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class _CachedSeries:
    """Cached closes plus the history range that produced them."""

    bars: Tuple[HourlyClose, ...]
    history_start: datetime
    closed_hour: datetime


class MarketAlertCache:
    """In-memory history cache keyed by market, symbol, source, and closed hour."""

    def __init__(self) -> None:
        self._bars: Dict[Tuple[str, str, str, datetime], _CachedSeries] = {}

    def get(
        self,
        market: str,
        symbol: str,
        source: str,
        closed_hour: datetime,
        history_start: Optional[datetime] = None,
    ) -> Optional[Tuple[HourlyClose, ...]]:
        """Return cached closes when they cover the requested history range."""
        entry = self._bars.get((market, symbol, source, _as_utc(closed_hour)))
        if entry is None:
            return None
        if history_start is not None and entry.history_start > _as_utc(history_start):
            return None
        return entry.bars

    def put(
        self,
        market: str,
        symbol: str,
        source: str,
        closed_hour: datetime,
        bars: Sequence[HourlyClose],
        history_start: Optional[datetime] = None,
    ) -> None:
        """Store closes for one series, closed hour, and fetched history start."""
        closed = _as_utc(closed_hour)
        start = _as_utc(history_start) if history_start is not None else closed
        existing = self._bars.get((market, symbol, source, closed))
        if existing is not None and existing.history_start <= start:
            return
        self._bars[(market, symbol, source, closed)] = _CachedSeries(
            bars=tuple(bars),
            history_start=start,
            closed_hour=closed,
        )


def load_market_alert_config(
    payload: Optional[Mapping[str, Any]] = None,
) -> MarketAlertConfig:
    """Load alert thresholds from a config mapping or ``market_alerts`` section.

    Args:
        payload: Full config dict, a ``market_alerts`` section, or ``None``.

    Returns:
        Config with defaults filled in for omitted keys.
    """
    defaults = MarketAlertConfig()
    if not payload:
        return defaults
    section: Mapping[str, Any]
    nested = payload.get("market_alerts")
    if isinstance(nested, Mapping):
        section = nested
    else:
        section = payload
    periods_raw = section.get("periods_hours", defaults.periods_hours)
    periods = tuple(int(value) for value in periods_raw)
    return MarketAlertConfig(
        lookback_days=int(section.get("lookback_days", defaults.lookback_days)),
        extra_lookback_hours=int(
            section.get("extra_lookback_hours", defaults.extra_lookback_hours)
        ),
        periods_hours=periods or defaults.periods_hours,
        z_threshold=float(section.get("z_threshold", defaults.z_threshold)),
        priority_z_threshold=float(
            section.get("priority_z_threshold", defaults.priority_z_threshold)
        ),
        magnitude_pct_per_sqrt_hour=float(
            section.get(
                "magnitude_pct_per_sqrt_hour",
                defaults.magnitude_pct_per_sqrt_hour,
            )
        ),
        fallback_magnitude_pct_per_sqrt_hour=float(
            section.get(
                "fallback_magnitude_pct_per_sqrt_hour",
                defaults.fallback_magnitude_pct_per_sqrt_hour,
            )
        ),
        min_samples=int(section.get("min_samples", defaults.min_samples)),
        mad_epsilon=float(section.get("mad_epsilon", defaults.mad_epsilon)),
        max_concurrency=int(section.get("max_concurrency", defaults.max_concurrency)),
        total_timeout_seconds=float(
            section.get("total_timeout_seconds", defaults.total_timeout_seconds)
        ),
        max_alert_lines=int(section.get("max_alert_lines", defaults.max_alert_lines)),
        us_benchmark_symbol=str(
            section.get("us_benchmark_symbol", defaults.us_benchmark_symbol)
        ).upper(),
        crypto_benchmark_symbol=str(
            section.get("crypto_benchmark_symbol", defaults.crypto_benchmark_symbol)
        ).upper(),
    )


def classify_us_session(close_time: datetime) -> str:
    """Classify a US clock-hour close into overnight, pre, open, regular, or post.

    Uses America/New_York so daylight-saving transitions stay aligned with the
    cash session. Weekends are overnight.

    Args:
        close_time: Hour close timestamp.

    Returns:
        Session label used for baseline isolation.
    """
    local = _as_utc(close_time).astimezone(US_TZ)
    if local.weekday() >= 5:
        return "overnight"
    minutes = local.hour * 60 + local.minute
    if minutes <= 4 * 60 or minutes > 20 * 60:
        return "overnight"
    if minutes <= 9 * 60:
        return "pre"
    if minutes <= 10 * 60:
        return "open"
    if minutes <= 16 * 60:
        return "regular"
    return "post"


def detect_market_alerts(
    watchlist: Sequence[Any],
    window_start: datetime,
    window_end: datetime,
    *,
    config: Optional[MarketAlertConfig] = None,
    yahoo_bars_fn: Optional[YahooBarsFn] = None,
    binance_bars_fn: Optional[BinanceBarsFn] = None,
    cache: Optional[MarketAlertCache] = None,
    message_times: Optional[Sequence[datetime]] = None,
) -> Optional[MarketAlertResult]:
    """Detect 1/3/6 hour own and relative anomalies for market-enabled items.

    Args:
        watchlist: Items with id, name/aliases, market, optional symbol, and
            independent news/market toggles.
        window_start: Inclusive analysis window start.
        window_end: Inclusive analysis window end.
        config: Optional threshold override.
        yahoo_bars_fn: Yahoo bar fetcher. Defaults to ``fetch_yahoo_hourly_bars``.
        binance_bars_fn: Binance bar fetcher. Defaults to the perpetual client.
        cache: Optional process cache reused across calls.
        message_times: Optional news timestamps used to rank formatted lines.

    Returns:
        Alert result, or ``None`` when the whole section should be omitted.
        Never raises to the caller.
    """
    try:
        settings = config or MarketAlertConfig()
        items = [_coerce_watchlist_item(raw) for raw in watchlist]
        enabled = [item for item in items if item.market_enabled and item.symbol and item.market]
        if not enabled:
            return None

        start = _as_utc(window_start)
        end = _floor_hour(_as_utc(window_end))
        history_start = start - timedelta(
            days=max(1, settings.lookback_days),
            hours=max(0, settings.extra_lookback_hours),
        )
        fetch_plan = _build_fetch_plan(enabled, settings)
        series_map = _fetch_series_map(
            fetch_plan,
            history_start,
            end,
            settings,
            yahoo_bars_fn=yahoo_bars_fn,
            binance_bars_fn=binance_bars_fn,
            cache=cache,
        )
        if not series_map:
            return None

        alerts = _detect_enabled_alerts(enabled, series_map, start, end, settings)
        if not alerts:
            return None
        merged = _merge_symbol_alerts(alerts)
        ranked = _rank_alerts(merged, message_times, settings.max_alert_lines)
        lines = [_format_alert_line(alert, settings) for alert in ranked]
        return MarketAlertResult(alerts=ranked, lines=lines)
    except Exception as exc:
        logger.error(
            "行情异动检测失败: reason=%s",
            str(exc) or exc.__class__.__name__,
        )
        return None


def format_market_alerts(
    result: Optional[MarketAlertResult],
    message_times: Optional[Sequence[datetime]] = None,
    max_lines: int = 10,
    config: Optional[MarketAlertConfig] = None,
) -> Optional[str]:
    """Format alerts with metric, threshold, and Beijing start/end, or ``None``.

    Args:
        result: Detection result.
        message_times: Optional timestamps used to prefer nearby alerts.
        max_lines: Maximum lines to emit.
        config: Optional alert config used to name comparison benchmarks.

    Returns:
        Compact multi-line text, or ``None``.
    """
    if result is None or not result.alerts:
        return None
    ranked = _rank_alerts(result.alerts, message_times, max_lines)
    if not ranked:
        return None
    settings = config or MarketAlertConfig()
    return "\n".join(_format_alert_line(alert, settings) for alert in ranked)


def _coerce_watchlist_item(raw: Any) -> WatchlistAlertItem:
    if isinstance(raw, WatchlistAlertItem):
        return raw
    if isinstance(raw, Mapping):
        aliases_raw = raw.get("aliases") or []
        aliases = tuple(str(alias) for alias in aliases_raw if str(alias).strip())
        symbol = raw.get("symbol")
        symbol_text = str(symbol).strip().upper() if symbol else None
        return WatchlistAlertItem(
            id=str(raw.get("id") or ""),
            name=str(raw.get("name") or symbol_text or ""),
            aliases=aliases,
            market=str(raw.get("market") or "").strip().lower(),
            symbol=symbol_text or None,
            news_enabled=bool(raw.get("news_enabled", True)),
            market_enabled=bool(raw.get("market_enabled", False)),
        )
    aliases_raw = getattr(raw, "aliases", ()) or ()
    symbol = getattr(raw, "symbol", None)
    symbol_text = str(symbol).strip().upper() if symbol else None
    return WatchlistAlertItem(
        id=str(getattr(raw, "id", "") or ""),
        name=str(getattr(raw, "name", "") or symbol_text or ""),
        aliases=tuple(str(alias) for alias in aliases_raw),
        market=str(getattr(raw, "market", "") or "").strip().lower(),
        symbol=symbol_text or None,
        news_enabled=bool(getattr(raw, "news_enabled", True)),
        market_enabled=bool(getattr(raw, "market_enabled", False)),
    )


def _build_fetch_plan(
    enabled: Sequence[WatchlistAlertItem],
    settings: MarketAlertConfig,
) -> List[Tuple[str, str, str, str]]:
    """Return unique (market, tick, venue_symbol, source) fetch jobs."""
    jobs: List[Tuple[str, str, str, str]] = []
    seen = set()

    def add(market: str, tick: str, source: str) -> None:
        venue_symbol = tick if source == YAHOO_SOURCE else _binance_symbol_for_tick(tick)
        key = (market, tick, source)
        if key in seen or not venue_symbol:
            return
        seen.add(key)
        jobs.append((market, tick, venue_symbol, source))

    needs_us_benchmark = False
    needs_crypto_benchmark = False
    for item in enabled:
        tick = item.symbol or ""
        market = item.market
        for source in _sources_for_market(market):
            add(market, tick, source)
        if market == "us" and tick != settings.us_benchmark_symbol:
            needs_us_benchmark = True
        if market == "crypto" and tick != settings.crypto_benchmark_symbol:
            needs_crypto_benchmark = True

    if needs_us_benchmark:
        for source in _sources_for_market("us"):
            add("us", settings.us_benchmark_symbol, source)
    if needs_crypto_benchmark:
        add("crypto", settings.crypto_benchmark_symbol, BINANCE_SOURCE)
    return jobs


def _sources_for_market(market: str) -> Tuple[str, ...]:
    if market == "crypto":
        return (BINANCE_SOURCE,)
    if market in {"us", "hk", "kr"}:
        return (YAHOO_SOURCE, BINANCE_SOURCE)
    return ()


def _binance_symbol_for_tick(tick: str) -> str:
    candidates = map_tick_to_candidate_symbols(tick, None)
    return candidates[0] if candidates else ""


def _fetch_series_map(
    jobs: Sequence[Tuple[str, str, str, str]],
    history_start: datetime,
    window_end: datetime,
    settings: MarketAlertConfig,
    *,
    yahoo_bars_fn: Optional[YahooBarsFn],
    binance_bars_fn: Optional[BinanceBarsFn],
    cache: Optional[MarketAlertCache],
) -> Dict[Tuple[str, str, str], List[HourlyClose]]:
    yahoo_fn = yahoo_bars_fn or _default_yahoo_bars
    binance_fn = binance_bars_fn or _default_binance_bars
    series_map: Dict[Tuple[str, str, str], List[HourlyClose]] = {}
    pending_jobs: List[Tuple[str, str, str, str]] = []

    for market, tick, venue_symbol, source in jobs:
        cached = (
            cache.get(market, tick, source, window_end, history_start)
            if cache is not None
            else None
        )
        if cached is not None:
            series_map[(market, tick, source)] = list(cached)
            continue
        pending_jobs.append((market, tick, venue_symbol, source))

    if not pending_jobs:
        return series_map

    workers = max(1, settings.max_concurrency)
    timeout = max(0.0, settings.total_timeout_seconds)
    deadline = time.monotonic() + timeout
    stop_event = threading.Event()
    future_map: Dict[Future[List[HourlyClose]], Tuple[str, str, str]] = {
        _FETCH_EXECUTOR.submit(
            _fetch_one_series,
            market,
            tick,
            venue_symbol,
            source,
            history_start,
            window_end,
            yahoo_fn,
            binance_fn,
            yahoo_bars_fn is None,
            binance_bars_fn is None,
            deadline,
            stop_event,
            workers,
        ): (market, tick, source)
        for market, tick, venue_symbol, source in pending_jobs
    }
    pending = set(future_map)
    while pending:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        done, pending = wait(pending, timeout=remaining, return_when=FIRST_COMPLETED)
        if not done:
            break
        for future in done:
            market, tick, source = future_map[future]
            try:
                bars = future.result()
            except Exception as exc:
                logger.error(
                    "小时行情获取失败: tick=%s venue=%s symbols=%s reason=%s",
                    tick,
                    source,
                    tick,
                    str(exc) or exc.__class__.__name__,
                )
                bars = []
            series_map[(market, tick, source)] = bars
            if cache is not None and bars:
                cache.put(market, tick, source, window_end, bars, history_start)
    if pending:
        stop_event.set()
        for future in pending:
            future.cancel()
    return series_map


def _fetch_one_series(
    market: str,
    tick: str,
    venue_symbol: str,
    source: str,
    history_start: datetime,
    window_end: datetime,
    yahoo_fn: YahooBarsFn,
    binance_fn: BinanceBarsFn,
    use_default_yahoo: bool,
    use_default_binance: bool,
    deadline: float,
    stop_event: threading.Event,
    max_concurrency: int,
) -> List[HourlyClose]:
    if not _acquire_fetch_slot(max_concurrency, deadline, stop_event):
        return []
    try:
        remaining = deadline - time.monotonic()
        if stop_event.is_set() or remaining <= 0:
            return []
        if source == YAHOO_SOURCE:
            if use_default_yahoo:
                raw_yahoo = list(
                    _default_yahoo_bars(
                        tick,
                        history_start,
                        window_end,
                        timeout=remaining,
                    )
                    or []
                )
            else:
                raw_yahoo = list(yahoo_fn(tick, history_start, window_end) or [])
            closes = [
                HourlyClose(
                    close_time=_as_utc(bar.close_time),
                    close=float(bar.close),
                    source=YAHOO_SOURCE,
                )
                for bar in raw_yahoo
                if _keep_yahoo_hour(market, bar.close_time)
            ]
        else:
            if use_default_binance:
                raw_binance = list(
                    _default_binance_bars(
                        venue_symbol,
                        history_start,
                        window_end,
                        timeout=remaining,
                    )
                    or []
                )
            else:
                raw_binance = list(binance_fn(venue_symbol, history_start, window_end) or [])
            closes = [
                HourlyClose(
                    close_time=_as_utc(bar.close_time),
                    close=float(bar.close),
                    source=BINANCE_SOURCE,
                )
                for bar in raw_binance
                if _keep_binance_hour(market, tick, bar.close_time)
            ]
        closes.sort(key=lambda item: item.close_time)
        return closes
    except Exception as exc:
        logger.error(
            "小时行情获取失败: tick=%s venue=%s symbols=%s reason=%s",
            tick,
            source,
            venue_symbol,
            str(exc) or exc.__class__.__name__,
        )
        return []
    finally:
        _release_fetch_slot()


def _acquire_fetch_slot(
    max_concurrency: int,
    deadline: float,
    stop_event: threading.Event,
) -> bool:
    global _ACTIVE_FETCHES
    limit = max(1, max_concurrency)
    with _FETCH_SLOT_COND:
        while _ACTIVE_FETCHES >= limit:
            if stop_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _FETCH_SLOT_COND.wait(timeout=min(0.05, remaining))
        if stop_event.is_set() or deadline - time.monotonic() <= 0:
            return False
        _ACTIVE_FETCHES += 1
        return True


def _release_fetch_slot() -> None:
    global _ACTIVE_FETCHES
    with _FETCH_SLOT_COND:
        _ACTIVE_FETCHES = max(0, _ACTIVE_FETCHES - 1)
        _FETCH_SLOT_COND.notify_all()


def _keep_yahoo_hour(market: str, close_time: datetime) -> bool:
    if market == "crypto":
        return False
    if market == "us":
        return classify_us_session(close_time) != "overnight"
    contract = _session_contract_for_market(market)
    return not is_binance_session_fill_hour(_session_tick_for_market(market), close_time, contract)


def _keep_binance_hour(market: str, tick: str, close_time: datetime) -> bool:
    if market == "crypto":
        return True
    contract = _session_contract_for_market(market)
    session_tick = tick if market == "us" else _session_tick_for_market(market, tick)
    return is_binance_session_fill_hour(session_tick, close_time, contract)


def _session_contract_for_market(market: str) -> Optional[BinanceContract]:
    if market == "us":
        return _US_SESSION_CONTRACT
    if market == "hk":
        return _HK_SESSION_CONTRACT
    if market == "kr":
        return _KR_SESSION_CONTRACT
    return None


def _session_tick_for_market(market: str, tick: str = "") -> str:
    if market == "hk":
        return tick if tick.endswith(".HK") else "0700.HK"
    if market == "kr":
        return tick if tick.endswith(".KS") or tick.endswith(".KQ") else "005930.KS"
    return tick or "NVDA"


def _default_yahoo_bars(
    tick: str,
    start: datetime,
    end: datetime,
    timeout: Optional[float] = None,
) -> Sequence[YahooHourlyBar]:
    request_timeout = YAHOO_DEFAULT_TIMEOUT_SECONDS
    if timeout is not None:
        request_timeout = max(0.1, min(YAHOO_DEFAULT_TIMEOUT_SECONDS, timeout))
    retries = 1 if timeout is not None and timeout < YAHOO_DEFAULT_TIMEOUT_SECONDS else 3
    return fetch_yahoo_hourly_bars(
        tick,
        start,
        end,
        lookback=timedelta(0),
        timeout=request_timeout,
        max_retries=retries,
    )


def _default_binance_bars(
    symbol: str,
    start: datetime,
    end: datetime,
    timeout: Optional[float] = None,
) -> Sequence[BinanceHourlyBar]:
    request_timeout = BINANCE_DEFAULT_TIMEOUT_SECONDS
    if timeout is not None:
        request_timeout = max(0.1, min(BINANCE_DEFAULT_TIMEOUT_SECONDS, timeout))
    retries = 1 if timeout is not None and timeout < BINANCE_DEFAULT_TIMEOUT_SECONDS else 3
    client = BinancePerpHourlyClient(timeout=request_timeout, max_retries=retries)
    try:
        return client.fetch_hourly_klines(symbol, start, end)
    except Exception as exc:
        logger.error(
            "小时行情获取失败: tick=%s venue=%s symbols=%s reason=%s",
            symbol,
            BINANCE_SOURCE,
            symbol,
            str(exc) or exc.__class__.__name__,
        )
        return []


def _detect_enabled_alerts(
    enabled: Sequence[WatchlistAlertItem],
    series_map: Mapping[Tuple[str, str, str], Sequence[HourlyClose]],
    window_start: datetime,
    window_end: datetime,
    settings: MarketAlertConfig,
) -> List[MarketAlert]:
    alerts: List[MarketAlert] = []
    for item in enabled:
        tick = item.symbol or ""
        for source in _sources_for_market(item.market):
            series = list(series_map.get((item.market, tick, source), ()))
            if not series:
                continue
            benchmark_series = _benchmark_series(item, source, series_map, settings)
            alerts.extend(
                _alerts_for_series(
                    item,
                    series,
                    benchmark_series,
                    source,
                    window_start,
                    window_end,
                    settings,
                    benchmark_symbol=_benchmark_symbol(item, settings),
                )
            )
    return alerts


def _benchmark_symbol(
    item: WatchlistAlertItem,
    settings: MarketAlertConfig,
) -> Optional[str]:
    """Return the configured comparison benchmark for this watchlist item."""
    tick = item.symbol or ""
    if item.market == "us" and tick != settings.us_benchmark_symbol:
        return settings.us_benchmark_symbol
    if item.market == "crypto" and tick != settings.crypto_benchmark_symbol:
        return settings.crypto_benchmark_symbol
    return None


def _benchmark_series(
    item: WatchlistAlertItem,
    source: str,
    series_map: Mapping[Tuple[str, str, str], Sequence[HourlyClose]],
    settings: MarketAlertConfig,
) -> Optional[List[HourlyClose]]:
    benchmark_symbol = _benchmark_symbol(item, settings)
    if benchmark_symbol is None:
        return None
    series = list(series_map.get((item.market, benchmark_symbol, source), ()))
    return series or None


def _alerts_for_series(
    item: WatchlistAlertItem,
    series: Sequence[HourlyClose],
    benchmark_series: Optional[Sequence[HourlyClose]],
    source: str,
    window_start: datetime,
    window_end: datetime,
    settings: MarketAlertConfig,
    benchmark_symbol: Optional[str] = None,
) -> List[MarketAlert]:
    by_time = {bar.close_time: bar for bar in series}
    bench_by_time = {bar.close_time: bar for bar in benchmark_series} if benchmark_series else None
    alerts: List[MarketAlert] = []
    candidate_times = [
        bar.close_time for bar in series if window_start <= bar.close_time <= window_end
    ]
    for close_time in candidate_times:
        session = _session_for_market(item.market, close_time)
        for period in settings.periods_hours:
            own_return = _period_return(by_time, close_time, period, source)
            if own_return is None:
                continue
            relative_return = None
            if bench_by_time is not None:
                bench_return = _period_return(bench_by_time, close_time, period, source)
                if bench_return is not None:
                    relative_return = own_return - bench_return
            history_own = _historical_returns(
                by_time,
                close_time=window_start,
                period=period,
                source=source,
                market=item.market,
                session=session,
                lookback_days=settings.lookback_days,
            )
            history_rel: List[float] = []
            if relative_return is not None and bench_by_time is not None:
                history_rel = _historical_relative_returns(
                    by_time,
                    bench_by_time,
                    close_time=window_start,
                    period=period,
                    source=source,
                    market=item.market,
                    session=session,
                    lookback_days=settings.lookback_days,
                )
            triggered = _evaluate_trigger(
                own_return,
                relative_return,
                history_own,
                history_rel,
                period,
                settings,
            )
            if triggered is None:
                continue
            trigger, z_score, signed_return, priority, score_kind, score_threshold = triggered
            alerts.append(
                MarketAlert(
                    item_id=item.id,
                    symbol=item.symbol or "",
                    name=item.name,
                    market=item.market,
                    source=source,
                    session=session,
                    period_hours=period,
                    direction="up" if signed_return >= 0 else "down",
                    own_return_pct=own_return,
                    relative_return_pct=relative_return,
                    z_score=z_score,
                    priority=priority,
                    close_time=close_time,
                    trigger=trigger,
                    benchmark_symbol=(benchmark_symbol if relative_return is not None else None),
                    score_kind=score_kind,
                    score_threshold=score_threshold,
                )
            )
    return alerts


def _period_return(
    by_time: Mapping[datetime, HourlyClose],
    end_time: datetime,
    period: int,
    source: str,
) -> Optional[float]:
    start_time = end_time - timedelta(hours=period)
    start_bar = by_time.get(start_time)
    end_bar = by_time.get(end_time)
    if start_bar is None or end_bar is None:
        return None
    if start_bar.source != source or end_bar.source != source:
        return None
    cursor = start_time
    while cursor < end_time:
        current = by_time.get(cursor)
        nxt = by_time.get(cursor + ONE_HOUR)
        if current is None or nxt is None:
            return None
        if current.source != source or nxt.source != source:
            return None
        cursor += ONE_HOUR
    if start_bar.close == 0:
        return None
    return (end_bar.close / start_bar.close - 1.0) * 100.0


def _historical_returns(
    by_time: Mapping[datetime, HourlyClose],
    *,
    close_time: datetime,
    period: int,
    source: str,
    market: str,
    session: str,
    lookback_days: int,
) -> List[float]:
    history_start = close_time - timedelta(days=lookback_days)
    values: List[float] = []
    for stamp in sorted(by_time):
        if stamp < history_start or stamp >= close_time:
            continue
        if market == "us" and _session_for_market(market, stamp) != session:
            continue
        period_return = _period_return(by_time, stamp, period, source)
        if period_return is not None:
            values.append(period_return)
    return values


def _historical_relative_returns(
    by_time: Mapping[datetime, HourlyClose],
    bench_by_time: Mapping[datetime, HourlyClose],
    *,
    close_time: datetime,
    period: int,
    source: str,
    market: str,
    session: str,
    lookback_days: int,
) -> List[float]:
    history_start = close_time - timedelta(days=lookback_days)
    values: List[float] = []
    for stamp in sorted(by_time):
        if stamp < history_start or stamp >= close_time:
            continue
        if market == "us" and _session_for_market(market, stamp) != session:
            continue
        own_return = _period_return(by_time, stamp, period, source)
        bench_return = _period_return(bench_by_time, stamp, period, source)
        if own_return is None or bench_return is None:
            continue
        values.append(own_return - bench_return)
    return values


def _evaluate_trigger(
    own_return: float,
    relative_return: Optional[float],
    history_own: Sequence[float],
    history_rel: Sequence[float],
    period: int,
    settings: MarketAlertConfig,
) -> Optional[Tuple[str, float, float, bool, str, float]]:
    own_eval = _score_return(own_return, history_own, period, settings)
    rel_eval = (
        _score_return(relative_return, history_rel, period, settings)
        if relative_return is not None
        else None
    )
    candidates: List[Tuple[str, float, float, bool, str, float]] = []
    if own_eval is not None:
        candidates.append(("own", own_eval[0], own_return, own_eval[1], own_eval[2], own_eval[3]))
    if rel_eval is not None and relative_return is not None:
        candidates.append(
            ("relative", rel_eval[0], relative_return, rel_eval[1], rel_eval[2], rel_eval[3])
        )
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[3], item[1], abs(item[2])), reverse=True)
    return candidates[0]


def _score_return(
    value: float,
    history: Sequence[float],
    period: int,
    settings: MarketAlertConfig,
) -> Optional[Tuple[float, bool, str, float]]:
    magnitude_floor = settings.magnitude_pct_per_sqrt_hour * math.sqrt(period)
    fallback_floor = settings.fallback_magnitude_pct_per_sqrt_hour * math.sqrt(period)
    if len(history) < settings.min_samples:
        if abs(value) >= fallback_floor:
            return (abs(value) / fallback_floor, False, "fallback_ratio", 1.0)
        return None
    center = float(median(history))
    mad = float(median([abs(sample - center) for sample in history]))
    if mad <= settings.mad_epsilon:
        if abs(value) >= fallback_floor:
            return (abs(value) / fallback_floor, False, "fallback_ratio", 1.0)
        return None
    z_score = abs(value - center) / (MAD_SCALE * mad)
    if z_score >= settings.z_threshold and abs(value) >= magnitude_floor:
        priority = z_score >= settings.priority_z_threshold
        threshold = settings.priority_z_threshold if priority else settings.z_threshold
        return (z_score, priority, "robust_z", threshold)
    return None


def _merge_symbol_alerts(alerts: Sequence[MarketAlert]) -> List[MarketAlert]:
    strongest: Dict[str, MarketAlert] = {}
    for alert in alerts:
        current = strongest.get(alert.symbol)
        if current is None or _alert_strength(alert) > _alert_strength(current):
            strongest[alert.symbol] = alert
    return list(strongest.values())


def _alert_strength(alert: MarketAlert) -> Tuple[int, float, float, int]:
    return (
        1 if alert.priority else 0,
        alert.z_score,
        abs(alert.own_return_pct),
        alert.period_hours,
    )


def _rank_alerts(
    alerts: Sequence[MarketAlert],
    message_times: Optional[Sequence[datetime]],
    max_lines: int,
) -> List[MarketAlert]:
    stamps = [_as_utc(moment) for moment in (message_times or [])]

    def sort_key(alert: MarketAlert) -> Tuple[float, int, float]:
        if stamps:
            distance = min(abs((alert.close_time - stamp).total_seconds()) for stamp in stamps)
        else:
            distance = -alert.close_time.timestamp()
        return (distance, 0 if alert.priority else 1, -alert.z_score)

    ranked = sorted(alerts, key=sort_key)
    limit = max(0, max_lines)
    return ranked[:limit]


def _resolved_benchmark_symbol(
    alert: MarketAlert,
    settings: Optional[MarketAlertConfig] = None,
) -> Optional[str]:
    if alert.benchmark_symbol:
        return alert.benchmark_symbol
    resolved = settings or MarketAlertConfig()
    if alert.market == "us" and alert.symbol != resolved.us_benchmark_symbol:
        return resolved.us_benchmark_symbol
    if alert.market == "crypto" and alert.symbol != resolved.crypto_benchmark_symbol:
        return resolved.crypto_benchmark_symbol
    return None


def _format_beijing_range(close_time: datetime, period_hours: int) -> str:
    end = _as_utc(close_time).astimezone(BEIJING_TZ)
    start = end - timedelta(hours=period_hours)
    return f"{start.strftime('%m-%d %H:%M')} 至 {end.strftime('%m-%d %H:%M')}"


def _format_score_clause(
    alert: MarketAlert,
    settings: Optional[MarketAlertConfig] = None,
) -> str:
    if not math.isfinite(alert.z_score):
        return ""
    resolved = settings or MarketAlertConfig()
    kind = alert.score_kind or "robust_z"
    threshold = alert.score_threshold
    if threshold is None or not math.isfinite(threshold):
        if kind == "fallback_ratio":
            threshold = 1.0
        elif alert.priority:
            threshold = resolved.priority_z_threshold
        else:
            threshold = resolved.z_threshold
    if kind == "fallback_ratio":
        return f" 兜底幅度比 {alert.z_score:.2f} 超过门槛 {threshold:.2f}"
    gate = "优先门槛" if alert.priority else "普通门槛"
    return f" 稳健 z-score {alert.z_score:.2f} 超过{gate} {threshold:.2f}"


def _format_alert_line(
    alert: MarketAlert,
    settings: Optional[MarketAlertConfig] = None,
) -> str:
    signed = f"{alert.own_return_pct:+.2f}%"
    relative = ""
    if alert.relative_return_pct is not None:
        signed_relative = f"{alert.relative_return_pct:+.2f}%"
        benchmark_symbol = _resolved_benchmark_symbol(alert, settings)
        if benchmark_symbol:
            relative = f" 相对 {benchmark_symbol} {signed_relative}"
        else:
            relative = f" 相对 {signed_relative}"
    score = _format_score_clause(alert, settings)
    window = _format_beijing_range(alert.close_time, alert.period_hours)
    return f"{alert.symbol} {signed}{relative}{score} 北京时间 {window}"


def _session_for_market(market: str, close_time: datetime) -> str:
    if market == "us":
        return classify_us_session(close_time)
    if market == "crypto":
        return "crypto"
    contract = _session_contract_for_market(market)
    tick = _session_tick_for_market(market)
    if is_binance_session_fill_hour(tick, close_time, contract):
        return "off"
    return "cash"


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _floor_hour(value: datetime) -> datetime:
    utc_value = _as_utc(value)
    return utc_value.replace(minute=0, second=0, microsecond=0)
