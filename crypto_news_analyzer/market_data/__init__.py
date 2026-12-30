"""Market data clients for hourly cash-session and perpetual bars."""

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
    "classify_tick_market",
    "compute_close_to_close_returns",
    "compute_yahoo_hourly_returns",
    "fetch_binance_hourly_returns",
    "fetch_binance_session_fill_returns",
    "fetch_yahoo_hourly_bars",
    "get_yahoo_hourly_returns",
    "is_binance_session_fill_hour",
    "map_tick_to_candidate_symbols",
    "resolve_binance_symbol",
    "to_yahoo_symbol",
]
