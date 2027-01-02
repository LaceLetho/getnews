"""Route ticks to Yahoo or Binance and stitch venue-local hourly returns.

Crypto always uses Binance perpetuals. US stocks use Yahoo for pre-market,
regular, and post-market hours, and Binance for overnight, weekends, and cash
hours with no Yahoo bar. HK and KR stocks use Yahoo in the cash session and
Binance outside it, including lunch, after close, and weekends.

Each venue computes close-to-close returns inside its own series. Stitching
only selects those already-computed returns and never divides a Binance close
by a Yahoo close, or the reverse. Yahoo cash-session returns are aggregated
from 30-minute bars onto clock-hour closes so every tick shares the same
HH:00 rows as Binance.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

from ..reporters.report_generator import HourlyReturnSeries, HourlyTickReturn
from .binance_perp_hourly import (
    BinanceContract,
    BinanceHourlyReturn,
    BinancePerpHourlyClient,
    classify_tick_market,
    fetch_binance_hourly_returns,
    get_default_client,
    is_binance_session_fill_hour,
)
from .yahoo_hourly import YahooHourlyReturn, get_yahoo_hourly_returns

logger = logging.getLogger(__name__)

YahooReturnsFn = Callable[[str, datetime, datetime], Sequence[YahooHourlyReturn]]
BinanceReturnsFn = Callable[[str, datetime, datetime], Sequence[BinanceHourlyReturn]]
MarketFn = Callable[[str], str]
ContractFn = Callable[[str], Optional[BinanceContract]]

_YAHOO_BAR = timedelta(hours=1)
_US_SESSION_FALLBACK = BinanceContract(
    symbol="",
    base_asset="",
    quote_asset="USDT",
    contract_type="TRADIFI_PERPETUAL",
    status="TRADING",
    underlying_type="EQUITY",
    underlying_sub_type=(),
)


def collect_unique_ticks(
    analysis_results: Any,
    categorized_items: Optional[Mapping[str, Sequence[Any]]] = None,
) -> List[str]:
    """Collect unique ticks in first-seen order from filtered analysis results.

    Args:
        analysis_results: Filtered results keyed by item id, or a sequence of
            analysis objects. Dict insertion order is treated as first-seen.
        categorized_items: Fallback source when ``analysis_results`` is empty.

    Returns:
        Unique non-empty ticks, preserving the original spelling of the first
        occurrence.
    """
    sources: List[Any] = []
    if isinstance(analysis_results, dict):
        sources.extend(analysis_results.values())
    elif isinstance(analysis_results, (list, tuple)):
        sources.extend(analysis_results)

    if not sources and categorized_items:
        for items in categorized_items.values():
            sources.extend(items)

    ordered: List[str] = []
    seen = set()
    for analysis in sources:
        for tick in _iter_tick_values(getattr(analysis, "tick", None)):
            if tick not in seen:
                seen.add(tick)
                ordered.append(tick)
    return ordered


def fetch_hourly_return_series(
    ticks: Sequence[str],
    start: datetime,
    end: datetime,
    *,
    yahoo_returns_fn: Optional[YahooReturnsFn] = None,
    binance_returns_fn: Optional[BinanceReturnsFn] = None,
    binance_fill_fn: Optional[BinanceReturnsFn] = None,
    market_fn: Optional[MarketFn] = None,
    contract_fn: Optional[ContractFn] = None,
    binance_client: Optional[BinancePerpHourlyClient] = None,
) -> HourlyReturnSeries:
    """Fetch and stitch hourly returns for unique ticks.

    A single tick failure is logged at ERROR and skipped. The returned series
    keeps ``tick_order`` even when some ticks produced no points.

    Args:
        ticks: Unique ticks in first-seen order.
        start: Inclusive window start.
        end: Inclusive window end.
        yahoo_returns_fn: Yahoo entry point. Defaults to ``get_yahoo_hourly_returns``.
        binance_returns_fn: Full Binance series entry. Defaults to
            ``fetch_binance_hourly_returns``. Session-fill hours are derived
            from this series so each stock tick fetches Binance once.
        binance_fill_fn: Optional session-fill override for tests. When omitted,
            fill hours are filtered from ``binance_returns_fn``.
        market_fn: Optional market classifier for tests.
        contract_fn: Optional contract resolver for session-fill checks.
        binance_client: Optional Binance client used by the default resolvers.

    Returns:
        ``HourlyReturnSeries`` with ``tick_order``, stitched points, and
        ``tick_markets`` for each resolved tick.
    """
    tick_order = [tick.strip() for tick in ticks if isinstance(tick, str) and tick.strip()]
    yahoo_fn = yahoo_returns_fn or get_yahoo_hourly_returns
    binance_fn = binance_returns_fn or (
        lambda tick, window_start, window_end: fetch_binance_hourly_returns(
            tick, window_start, window_end, client=binance_client
        )
    )
    fill_fn = binance_fill_fn
    resolve_market = market_fn or (lambda tick: resolve_tick_market(tick, binance_client))
    resolve_contract = contract_fn or (lambda tick: resolve_tick_contract(tick, binance_client))

    points: List[HourlyTickReturn] = []
    tick_markets: Dict[str, str] = {}
    for tick in tick_order:
        try:
            market = resolve_market(tick)
            tick_markets[tick] = market
            points.extend(
                _fetch_tick_points(
                    tick,
                    start,
                    end,
                    yahoo_fn=yahoo_fn,
                    binance_fn=binance_fn,
                    fill_fn=fill_fn,
                    market=market,
                    contract=resolve_contract(tick),
                )
            )
        except Exception as exc:
            logger.error(
                "小时行情获取失败: tick=%s venue=%s symbols=%s reason=%s",
                tick,
                "pipeline",
                "-",
                str(exc) or exc.__class__.__name__,
            )
    return HourlyReturnSeries(tick_order=tick_order, points=points, tick_markets=tick_markets)


def resolve_tick_market(tick: str, client: Optional[BinancePerpHourlyClient] = None) -> str:
    """Classify ``tick`` as crypto, us, hk, or kr.

    Suffixes identify HK and KR stocks. Bare ticks use the resolved Binance
    contract when exchangeInfo is available. If exchangeInfo is unavailable,
    unknown bare ticks are treated as US stocks so Yahoo cash-session bars
    still load. After a successful listing load, unknown bare ticks stay
    crypto, matching ``classify_tick_market``.
    """
    normalized = (tick or "").strip().upper()
    if normalized.endswith(".HK"):
        return "hk"
    if normalized.endswith(".KS") or normalized.endswith(".KQ"):
        return "kr"
    resolver = client or get_default_client()
    contract = resolve_tick_contract(tick, resolver)
    if contract is not None:
        return classify_tick_market(tick, contract)
    # Without exchangeInfo, bare US ticks such as NVDA cannot be told apart
    # from crypto. Route them through Yahoo so cash-session bars still load
    # when fapi.binance.com is unavailable, including HTTP 451.
    if not resolver.exchange_info_available():
        return "us"
    return classify_tick_market(tick, None)


def resolve_tick_contract(
    tick: str, client: Optional[BinancePerpHourlyClient] = None
) -> Optional[BinanceContract]:
    """Return the resolved Binance contract for ``tick``, if listed."""
    resolver = client or get_default_client()
    try:
        contracts = resolver.load_exchange_info()
        symbol = resolver.resolve_symbol(tick)
        if symbol and contracts:
            return contracts.get(symbol)
    except Exception as exc:
        logger.error(
            "小时行情获取失败: tick=%s venue=%s symbols=%s reason=%s",
            tick,
            "binance",
            "exchangeInfo",
            str(exc) or exc.__class__.__name__,
        )
    return None


def stitch_stock_hourly_returns(
    tick: str,
    yahoo_returns: Sequence[YahooHourlyReturn],
    binance_returns: Sequence[BinanceHourlyReturn],
    binance_fill_returns: Sequence[BinanceHourlyReturn],
    contract: Optional[BinanceContract] = None,
    market: Optional[str] = None,
) -> List[HourlyTickReturn]:
    """Stitch already-computed Yahoo and Binance returns for one stock tick.

    Cash-session hours keep Yahoo returns. Overnight, weekend, lunch, and
    after-close hours keep Binance session-fill returns. Cash-session hours
    with no overlapping Yahoo bar are filled from the Binance series. Returns
    are copied from each venue; closes are never mixed.
    """
    session_contract = _session_contract(tick, contract, market)
    yahoo_cash = [
        item
        for item in yahoo_returns
        if _is_clock_hour_close(item.close_time)
        and not is_binance_session_fill_hour(tick, item.close_time, session_contract)
    ]
    fill_returns = list(binance_fill_returns)
    if not fill_returns:
        fill_returns = [
            item
            for item in binance_returns
            if is_binance_session_fill_hour(tick, item.close_time, session_contract)
        ]

    points: List[HourlyTickReturn] = []
    seen_closes = set()
    for yahoo_item in yahoo_cash:
        close_time = _as_utc(yahoo_item.close_time)
        if not _is_clock_hour_close(close_time):
            continue
        points.append(
            HourlyTickReturn(close_time=close_time, tick=tick, return_pct=yahoo_item.return_pct)
        )
        seen_closes.add(close_time)

    yahoo_closes = [_as_utc(yahoo_item.close_time) for yahoo_item in yahoo_cash]
    for fill_item in fill_returns:
        close_time = _as_utc(fill_item.close_time)
        if close_time in seen_closes or not _is_clock_hour_close(close_time):
            continue
        points.append(
            HourlyTickReturn(close_time=close_time, tick=tick, return_pct=fill_item.pct_change)
        )
        seen_closes.add(close_time)

    for binance_item in binance_returns:
        close_time = _as_utc(binance_item.close_time)
        if close_time in seen_closes or not _is_clock_hour_close(close_time):
            continue
        if is_binance_session_fill_hour(tick, close_time, session_contract):
            continue
        if _yahoo_covers_hour(close_time, yahoo_closes):
            continue
        points.append(
            HourlyTickReturn(close_time=close_time, tick=tick, return_pct=binance_item.pct_change)
        )
        seen_closes.add(close_time)

    points.sort(key=lambda point: point.close_time)
    return points


def _fetch_tick_points(
    tick: str,
    start: datetime,
    end: datetime,
    *,
    yahoo_fn: YahooReturnsFn,
    binance_fn: BinanceReturnsFn,
    fill_fn: Optional[BinanceReturnsFn],
    market: str,
    contract: Optional[BinanceContract],
) -> List[HourlyTickReturn]:
    if market == "crypto":
        binance_returns = list(binance_fn(tick, start, end) or [])
        return [
            HourlyTickReturn(
                close_time=_as_utc(item.close_time),
                tick=tick,
                return_pct=item.pct_change,
            )
            for item in binance_returns
            if _is_clock_hour_close(item.close_time)
        ]

    yahoo_returns = list(yahoo_fn(tick, start, end) or [])
    binance_returns = list(binance_fn(tick, start, end) or [])
    if fill_fn is not None:
        fill_returns = list(fill_fn(tick, start, end) or [])
    else:
        session_contract = _session_contract(tick, contract, market)
        fill_returns = [
            item
            for item in binance_returns
            if is_binance_session_fill_hour(tick, item.close_time, session_contract)
        ]
    return stitch_stock_hourly_returns(
        tick,
        yahoo_returns,
        binance_returns,
        fill_returns,
        contract=contract,
        market=market,
    )


def _session_contract(
    tick: str,
    contract: Optional[BinanceContract],
    market: Optional[str],
) -> Optional[BinanceContract]:
    """Use US cash-session rules for bare stock ticks when exchangeInfo is down."""
    if contract is not None:
        return contract
    resolved = market or classify_tick_market(tick, None)
    if resolved == "us":
        return _US_SESSION_FALLBACK
    return None


def _iter_tick_values(raw: Any) -> Iterable[str]:
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned:
            yield cleaned
        return
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, str):
                cleaned = item.strip()
                if cleaned:
                    yield cleaned


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _is_clock_hour_close(value: datetime) -> bool:
    close_time = _as_utc(value)
    return close_time.minute == 0 and close_time.second == 0 and close_time.microsecond == 0


def _yahoo_covers_hour(binance_close: datetime, yahoo_closes: Sequence[datetime]) -> bool:
    """Return True when a Yahoo bar overlaps the Binance hour ending at close."""
    hour_end = _as_utc(binance_close)
    hour_start = hour_end - _YAHOO_BAR
    for yahoo_close in yahoo_closes:
        yahoo_end = _as_utc(yahoo_close)
        yahoo_start = yahoo_end - _YAHOO_BAR
        if yahoo_start < hour_end and hour_start < yahoo_end:
            return True
    return False
