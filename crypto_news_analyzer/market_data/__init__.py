"""Market data clients for clock-hour cash-session and perpetual bars."""

from .binance_perp_hourly import (
    BinanceContract,
    BinanceHourlyBar,
    BinanceHourlyReturn,
    BinancePerpHourlyClient,
    classify_tick_market,
    compute_close_to_close_returns,
    fetch_binance_hourly_returns,
    fetch_binance_session_fill_returns,
    is_binance_session_fill_hour,
    map_tick_to_candidate_symbols,
    resolve_binance_symbol,
)
from .hourly_returns import (
    collect_unique_ticks,
    fetch_hourly_return_series,
    resolve_tick_contract,
    resolve_tick_market,
    stitch_stock_hourly_returns,
)
from .yahoo_hourly import (
    YahooHourlyBar,
    YahooHourlyClient,
    YahooHourlyReturn,
    compute_yahoo_hourly_returns,
    fetch_yahoo_hourly_bars,
    get_yahoo_hourly_returns,
    to_yahoo_symbol,
)

__all__ = [
    "BinanceContract",
    "BinanceHourlyBar",
    "BinanceHourlyReturn",
    "BinancePerpHourlyClient",
    "YahooHourlyBar",
    "YahooHourlyClient",
    "YahooHourlyReturn",
    "collect_unique_ticks",
    "classify_tick_market",
    "compute_close_to_close_returns",
    "compute_yahoo_hourly_returns",
    "fetch_binance_hourly_returns",
    "fetch_binance_session_fill_returns",
    "fetch_hourly_return_series",
    "fetch_yahoo_hourly_bars",
    "get_yahoo_hourly_returns",
    "is_binance_session_fill_hour",
    "map_tick_to_candidate_symbols",
    "resolve_binance_symbol",
    "resolve_tick_contract",
    "resolve_tick_market",
    "stitch_stock_hourly_returns",
    "to_yahoo_symbol",
]
