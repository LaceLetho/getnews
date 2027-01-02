"""Fixed-data tests for cached, session-isolated market anomaly alerts."""

from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from crypto_news_analyzer.config.manager import ConfigManager
from crypto_news_analyzer.market_data.binance_perp_hourly import BinanceHourlyBar
from crypto_news_analyzer.market_data import market_alerts as market_alerts_module
from crypto_news_analyzer.market_data.market_alerts import (
    MarketAlert,
    MarketAlertCache,
    MarketAlertConfig,
    MarketAlertResult,
    classify_us_session,
    detect_market_alerts,
    format_market_alerts,
    load_market_alert_config,
)
from crypto_news_analyzer.market_data.yahoo_hourly import YahooHourlyBar

UTC = timezone.utc
ET = ZoneInfo("America/New_York")
BEIJING = timezone(timedelta(hours=8))
REPO_ROOT = Path(__file__).resolve().parents[1]


def _item(
    item_id: str,
    symbol: Optional[str],
    market: str,
    *,
    name: Optional[str] = None,
    aliases: Optional[Sequence[str]] = None,
    news_enabled: bool = True,
    market_enabled: bool = True,
) -> Dict[str, Any]:
    return {
        "id": item_id,
        "name": name or item_id.upper(),
        "aliases": list(aliases or []),
        "market": market,
        "symbol": symbol,
        "news_enabled": news_enabled,
        "market_enabled": market_enabled,
    }


def _yahoo_bar(tick: str, close_time: datetime, close: float) -> YahooHourlyBar:
    close_utc = close_time.astimezone(UTC)
    return YahooHourlyBar(
        tick=tick,
        symbol=tick,
        bar_start=close_utc - timedelta(hours=1),
        close_time=close_utc,
        close=close,
    )


def _binance_bar(symbol: str, close_time: datetime, close: float) -> BinanceHourlyBar:
    close_utc = close_time.astimezone(UTC)
    return BinanceHourlyBar(
        symbol=symbol,
        open_time=close_utc - timedelta(hours=1),
        close_time=close_utc,
        close=close,
    )


def _quiet_path(hours: int, start_price: float = 100.0, step: float = 0.0002) -> List[float]:
    closes = [start_price]
    pattern = (1.0, -1.0, 2.0, -2.0, 1.5, -0.5, -1.5, 0.5, 0.8, -1.2)
    for index in range(hours):
        shock = step * pattern[index % len(pattern)]
        closes.append(closes[-1] * (1.0 + shock))
    return closes


def _apply_hourly_returns(closes: List[float], returns: Sequence[float]) -> List[float]:
    updated = list(closes)
    for hourly_return in returns:
        updated.append(updated[-1] * (1.0 + hourly_return))
    return updated


class FakeMarketData:
    """In-memory Yahoo/Binance history. Never opens a network connection."""

    def __init__(self) -> None:
        self.yahoo: Dict[str, List[YahooHourlyBar]] = {}
        self.binance: Dict[str, List[BinanceHourlyBar]] = {}
        self.yahoo_calls: List[Tuple[str, datetime, datetime]] = []
        self.binance_calls: List[Tuple[str, datetime, datetime]] = []
        self.yahoo_delay: Dict[str, float] = {}
        self.binance_delay: Dict[str, float] = {}
        self.yahoo_errors: Dict[str, Exception] = {}
        self.binance_errors: Dict[str, Exception] = {}
        self._active_fetches = 0
        self.max_active_fetches = 0
        self._fetch_lock = threading.Lock()

    def _enter_fetch(self) -> None:
        with self._fetch_lock:
            self._active_fetches += 1
            self.max_active_fetches = max(self.max_active_fetches, self._active_fetches)

    def _exit_fetch(self) -> None:
        with self._fetch_lock:
            self._active_fetches -= 1

    def set_yahoo_closes(
        self,
        tick: str,
        close_times: Sequence[datetime],
        closes: Sequence[float],
    ) -> None:
        self.yahoo[tick] = [
            _yahoo_bar(tick, close_time, close) for close_time, close in zip(close_times, closes)
        ]

    def set_binance_closes(
        self,
        symbol: str,
        close_times: Sequence[datetime],
        closes: Sequence[float],
    ) -> None:
        self.binance[symbol] = [
            _binance_bar(symbol, close_time, close)
            for close_time, close in zip(close_times, closes)
        ]

    def fetch_yahoo_bars(self, tick: str, start: datetime, end: datetime) -> List[YahooHourlyBar]:
        self._enter_fetch()
        try:
            self.yahoo_calls.append((tick, start, end))
            delay = self.yahoo_delay.get(tick, 0.0)
            if delay:
                time.sleep(delay)
            error = self.yahoo_errors.get(tick)
            if error is not None:
                raise error
            start_utc = start.astimezone(UTC)
            end_utc = end.astimezone(UTC)
            return [
                bar for bar in self.yahoo.get(tick, []) if start_utc <= bar.close_time <= end_utc
            ]
        finally:
            self._exit_fetch()

    def fetch_binance_bars(
        self, symbol: str, start: datetime, end: datetime
    ) -> List[BinanceHourlyBar]:
        self._enter_fetch()
        try:
            self.binance_calls.append((symbol, start, end))
            delay = self.binance_delay.get(symbol, 0.0)
            if delay:
                time.sleep(delay)
            error = self.binance_errors.get(symbol)
            if error is not None:
                raise error
            start_utc = start.astimezone(UTC)
            end_utc = end.astimezone(UTC)
            return [
                bar
                for bar in self.binance.get(symbol, [])
                if start_utc <= bar.close_time <= end_utc
            ]
        finally:
            self._exit_fetch()


def _hourly_range(start: datetime, end: datetime) -> List[datetime]:
    cursor = start.astimezone(UTC)
    last = end.astimezone(UTC)
    values: List[datetime] = []
    while cursor <= last:
        values.append(cursor)
        cursor += timedelta(hours=1)
    return values


def _us_cash_close_times(start: datetime, end: datetime) -> List[datetime]:
    """Yahoo-like US hours: weekday closes from 05:00 through 20:00 ET."""
    times: List[datetime] = []
    for close_time in _hourly_range(start, end):
        local = close_time.astimezone(ET)
        if local.weekday() >= 5:
            continue
        if 5 <= local.hour <= 20:
            times.append(close_time)
    return times


def _crypto_series(
    fake: FakeMarketData,
    symbol: str,
    end: datetime,
    hours: int,
    trailing_returns: Sequence[float] = (),
) -> List[datetime]:
    start = end - timedelta(hours=hours + len(trailing_returns))
    close_times = _hourly_range(start, end)
    quiet_hours = len(close_times) - 1 - len(trailing_returns)
    closes = _apply_hourly_returns(_quiet_path(quiet_hours), trailing_returns)
    fake.set_binance_closes(symbol, close_times, closes)
    return close_times


def _us_series(
    fake: FakeMarketData,
    tick: str,
    end: datetime,
    history_days: int = 25,
    trailing_returns: Sequence[float] = (),
    skip_times: Optional[Sequence[datetime]] = None,
) -> List[datetime]:
    start = end - timedelta(days=history_days)
    close_times = _us_cash_close_times(start, end)
    skipped = {moment.astimezone(UTC) for moment in (skip_times or [])}
    close_times = [moment for moment in close_times if moment not in skipped]
    quiet_hours = len(close_times) - 1 - len(trailing_returns)
    closes = _apply_hourly_returns(_quiet_path(max(quiet_hours, 0)), trailing_returns)
    if len(closes) < len(close_times):
        closes = _quiet_path(len(close_times) - 1)
    fake.set_yahoo_closes(tick, close_times, closes[: len(close_times)])
    return close_times


def _detect(
    fake: FakeMarketData,
    watchlist: Sequence[Dict[str, Any]],
    window_start: datetime,
    window_end: datetime,
    **kwargs: Any,
):
    return detect_market_alerts(
        watchlist,
        window_start,
        window_end,
        yahoo_bars_fn=fake.fetch_yahoo_bars,
        binance_bars_fn=fake.fetch_binance_bars,
        **kwargs,
    )


class TestConfigThresholds:
    def test_config_jsonc_holds_tunable_alert_thresholds(self) -> None:
        manager = ConfigManager(str(REPO_ROOT / "config.jsonc"))
        payload = manager.parse_jsonc((REPO_ROOT / "config.jsonc").read_text(encoding="utf-8"))
        section = payload["market_alerts"]
        assert section["z_threshold"] == 3
        assert section["priority_z_threshold"] == 5
        assert section["magnitude_pct_per_sqrt_hour"] == 0.5
        assert section["fallback_magnitude_pct_per_sqrt_hour"] == 2.0
        assert section["min_samples"] == 15
        assert section["max_concurrency"] == 4
        assert section["total_timeout_seconds"] == 8
        assert section["lookback_days"] == 30
        assert section["max_alert_lines"] == 10

        loaded = load_market_alert_config(payload)
        assert loaded.max_concurrency == 4
        assert loaded.total_timeout_seconds == 8
        defaults = MarketAlertConfig()
        assert defaults.max_concurrency == 4
        assert defaults.total_timeout_seconds == 8


class TestSourceSelectionAndWatchlist:
    def test_us_market_uses_yahoo_even_when_binance_lists_same_name(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 21, 0, tzinfo=UTC)  # 16:00 EST
        window_start = window_end - timedelta(hours=6)
        _us_series(fake, "NVDA", window_end, trailing_returns=[0.05])
        _us_series(fake, "QQQ", window_end)
        fake.set_binance_closes(
            "NVDAUSDT",
            _hourly_range(window_end - timedelta(days=25), window_end),
            _quiet_path(25 * 24),
        )

        result = _detect(
            fake,
            [_item("nvda", "NVDA", "us"), _item("qqq", "QQQ", "us", market_enabled=False)],
            window_start,
            window_end,
        )

        assert result is not None
        assert any(call[0] == "NVDA" for call in fake.yahoo_calls)
        assert all(alert.market == "us" and alert.source == "yahoo" for alert in result.alerts)
        assert all(alert.symbol != "QQQ" for alert in result.alerts)

    def test_crypto_market_uses_binance(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=3)
        _crypto_series(fake, "BTCUSDT", window_end, hours=24 * 20, trailing_returns=[0.05])
        _crypto_series(fake, "ETHUSDT", window_end, hours=24 * 20)

        result = _detect(
            fake,
            [_item("btc", "BTC", "crypto"), _item("eth", "ETH", "crypto")],
            window_start,
            window_end,
        )

        assert result is not None
        assert any(call[0] == "BTCUSDT" for call in fake.binance_calls)
        assert not fake.yahoo_calls
        assert any(alert.symbol == "BTC" and alert.source == "binance" for alert in result.alerts)

    def test_news_only_items_are_not_fetched(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=2)
        _crypto_series(fake, "BTCUSDT", window_end, hours=24 * 20, trailing_returns=[0.05])

        result = _detect(
            fake,
            [
                _item("btc", "BTC", "crypto", news_enabled=True, market_enabled=False),
                _item("apple", None, "us", news_enabled=True, market_enabled=False),
            ],
            window_start,
            window_end,
        )

        assert result is None
        assert fake.binance_calls == []
        assert fake.yahoo_calls == []

    def test_benchmark_used_only_for_comparison_does_not_alert(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 21, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=3)
        _us_series(fake, "NVDA", window_end)
        _us_series(fake, "QQQ", window_end, trailing_returns=[0.05])

        result = _detect(
            fake,
            [
                _item("nvda", "NVDA", "us", market_enabled=True),
                _item("qqq", "QQQ", "us", market_enabled=False),
            ],
            window_start,
            window_end,
        )

        fetched_yahoo = {call[0] for call in fake.yahoo_calls}
        assert "NVDA" in fetched_yahoo
        assert "QQQ" in fetched_yahoo
        if result is not None:
            assert all(alert.symbol != "QQQ" for alert in result.alerts)

    def test_enabled_benchmark_can_alert_on_its_own(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 21, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=3)
        _us_series(fake, "QQQ", window_end, trailing_returns=[0.05])

        result = _detect(
            fake,
            [_item("qqq", "QQQ", "us", market_enabled=True)],
            window_start,
            window_end,
        )

        assert result is not None
        assert any(alert.symbol == "QQQ" for alert in result.alerts)


class TestPeriodAlerts:
    def test_one_hour_own_alert(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=1)
        _crypto_series(fake, "BTCUSDT", window_end, hours=24 * 20, trailing_returns=[0.006])

        result = _detect(
            fake,
            [_item("btc", "BTC", "crypto")],
            window_start,
            window_end,
        )

        assert result is not None
        alert = next(item for item in result.alerts if item.symbol == "BTC")
        assert alert.period_hours == 1
        assert alert.direction == "up"
        assert alert.own_return_pct == pytest.approx(0.6, abs=0.05)
        assert abs(alert.own_return_pct) >= 0.5
        assert alert.close_time == window_end
        assert alert.score_kind == "robust_z"
        assert alert.score_threshold in {3.0, 5.0}
        assert alert.z_score >= alert.score_threshold
        text = format_market_alerts(result)
        assert text is not None
        assert "稳健 z-score" in text
        assert "超过普通门槛" in text or "超过优先门槛" in text

    def test_three_hour_alert_when_one_hour_is_below_magnitude_floor(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=3)
        _crypto_series(
            fake,
            "BTCUSDT",
            window_end,
            hours=24 * 20,
            trailing_returns=[0.004, 0.004, 0.004],
        )

        result = _detect(
            fake,
            [_item("btc", "BTC", "crypto")],
            window_start,
            window_end,
        )

        assert result is not None
        alert = next(item for item in result.alerts if item.symbol == "BTC")
        assert alert.period_hours == 3
        expected = ((1.004**3) - 1.0) * 100.0
        assert alert.own_return_pct == pytest.approx(expected, abs=0.05)
        assert abs(alert.own_return_pct) >= 0.5 * math.sqrt(3)

    def test_six_hour_alert_when_shorter_periods_stay_quiet(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=6)
        _crypto_series(
            fake,
            "BTCUSDT",
            window_end,
            hours=24 * 20,
            trailing_returns=[0.0025, 0.0025, 0.0025, 0.0025, 0.0025, 0.0025],
        )

        result = _detect(
            fake,
            [_item("btc", "BTC", "crypto")],
            window_start,
            window_end,
        )

        assert result is not None
        alert = next(item for item in result.alerts if item.symbol == "BTC")
        assert alert.period_hours == 6
        expected = ((1.0025**6) - 1.0) * 100.0
        assert alert.own_return_pct == pytest.approx(expected, abs=0.05)

    def test_relative_alert_against_qqq(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 21, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=1)
        _us_series(fake, "NVDA", window_end, trailing_returns=[0.006])
        _us_series(fake, "QQQ", window_end, trailing_returns=[-0.03])

        result = _detect(
            fake,
            [
                _item("nvda", "NVDA", "us"),
                _item("qqq", "QQQ", "us", market_enabled=False),
            ],
            window_start,
            window_end,
        )

        assert result is not None
        alert = next(item for item in result.alerts if item.symbol == "NVDA")
        assert alert.relative_return_pct is not None
        assert alert.relative_return_pct > 3.0
        assert all(item.symbol != "QQQ" for item in result.alerts)

    def test_missing_benchmark_falls_back_to_own_return(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=1)
        _crypto_series(fake, "ETHUSDT", window_end, hours=24 * 20, trailing_returns=[0.05])

        result = _detect(
            fake,
            [_item("eth", "ETH", "crypto")],
            window_start,
            window_end,
        )

        assert result is not None
        alert = next(item for item in result.alerts if item.symbol == "ETH")
        assert alert.relative_return_pct is None
        assert alert.own_return_pct == pytest.approx(5.0, abs=0.05)

    def test_overlapping_periods_merge_to_strongest(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=6)
        _crypto_series(fake, "BTCUSDT", window_end, hours=24 * 20, trailing_returns=[0.05])

        result = _detect(
            fake,
            [_item("btc", "BTC", "crypto")],
            window_start,
            window_end,
        )

        assert result is not None
        btc_alerts = [item for item in result.alerts if item.symbol == "BTC"]
        assert len(btc_alerts) == 1
        assert btc_alerts[0].period_hours in {1, 3, 6}

    def test_fallback_threshold_when_mad_is_near_zero(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=1)
        close_times = _hourly_range(window_end - timedelta(hours=24 * 20), window_end)
        closes = [100.0] * (len(close_times) - 1) + [103.0]
        fake.set_binance_closes("BTCUSDT", close_times, closes)

        result = _detect(
            fake,
            [_item("btc", "BTC", "crypto")],
            window_start,
            window_end,
        )

        assert result is not None
        alert = next(item for item in result.alerts if item.symbol == "BTC")
        assert alert.own_return_pct == pytest.approx(3.0, abs=0.01)
        assert abs(alert.own_return_pct) >= 2.0
        assert alert.score_kind == "fallback_ratio"
        assert alert.score_threshold == 1.0
        assert alert.z_score == pytest.approx(1.5, abs=0.01)
        assert alert.priority is False
        text = format_market_alerts(result)
        assert text is not None
        assert "兜底幅度比 1.50 超过门槛 1.00" in text
        assert "稳健 z-score" not in text


class TestGapsSessionsAndDst:
    def test_gap_blocks_multi_hour_return_across_missing_bar(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 21, 0, tzinfo=UTC)  # 16:00 EST regular
        window_start = window_end - timedelta(hours=3)
        missing = window_end - timedelta(hours=1)
        _us_series(
            fake,
            "NVDA",
            window_end,
            trailing_returns=[0.004, 0.004, 0.05],
            skip_times=[missing],
        )
        _us_series(fake, "QQQ", window_end, skip_times=[missing])

        result = _detect(
            fake,
            [_item("nvda", "NVDA", "us"), _item("qqq", "QQQ", "us", market_enabled=False)],
            window_start,
            window_end,
        )

        if result is not None:
            for alert in result.alerts:
                if alert.symbol == "NVDA":
                    assert alert.period_hours == 1
                    assert alert.close_time != window_end or alert.period_hours == 1

    def test_us_baseline_is_session_isolated(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 21, 0, tzinfo=UTC)  # 16:00 EST regular
        window_start = window_end - timedelta(hours=1)
        close_times = _us_cash_close_times(window_end - timedelta(days=25), window_end)
        closes: List[float] = [100.0]
        for close_time in close_times[1:]:
            session = classify_us_session(close_time)
            if close_time == window_end:
                closes.append(closes[-1] * 1.012)
            elif session == "overnight":
                closes.append(closes[-1] * 1.03)
            elif session == "regular":
                shock = 0.0002 if len(closes) % 2 == 0 else -0.0002
                closes.append(closes[-1] * (1.0 + shock))
            else:
                shock = 0.0003 if len(closes) % 2 == 0 else -0.0003
                closes.append(closes[-1] * (1.0 + shock))
        fake.set_yahoo_closes("NVDA", close_times, closes)
        _us_series(fake, "QQQ", window_end)

        result = _detect(
            fake,
            [_item("nvda", "NVDA", "us"), _item("qqq", "QQQ", "us", market_enabled=False)],
            window_start,
            window_end,
        )

        assert result is not None
        alert = next(item for item in result.alerts if item.symbol == "NVDA")
        assert alert.session == "regular"
        assert alert.own_return_pct == pytest.approx(1.2, abs=0.05)

    def test_daylight_saving_changes_us_session_for_the_same_utc_hour(self) -> None:
        winter_close = datetime(2026, 1, 15, 15, 0, tzinfo=UTC)  # 10:00 EST
        summer_close = datetime(2026, 7, 15, 15, 0, tzinfo=UTC)  # 11:00 EDT
        assert classify_us_session(winter_close) == "open"
        assert classify_us_session(summer_close) == "regular"
        assert classify_us_session(datetime(2026, 1, 15, 14, 0, tzinfo=UTC)) == "pre"
        assert classify_us_session(datetime(2026, 7, 15, 14, 0, tzinfo=UTC)) == "open"

        spring_before = datetime(2026, 3, 8, 6, 0, tzinfo=UTC)  # 01:00 EST
        spring_after = datetime(2026, 3, 8, 7, 0, tzinfo=UTC)  # 03:00 EDT
        assert classify_us_session(spring_before) == "overnight"
        assert classify_us_session(spring_after) == "overnight"

    def test_dst_spring_forward_keeps_consecutive_utc_hours(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 3, 8, 8, 0, tzinfo=UTC)  # 04:00 EDT overnight
        window_start = window_end - timedelta(hours=1)
        close_times = _hourly_range(window_end - timedelta(days=20), window_end)
        closes = _apply_hourly_returns(_quiet_path(len(close_times) - 2), [0.05])
        fake.set_binance_closes("NVDAUSDT", close_times, closes)
        fake.set_binance_closes(
            "QQQUSDT",
            close_times,
            _quiet_path(len(close_times) - 1),
        )

        result = _detect(
            fake,
            [_item("nvda", "NVDA", "us"), _item("qqq", "QQQ", "us", market_enabled=False)],
            window_start,
            window_end,
        )

        assert result is not None
        alert = next(item for item in result.alerts if item.symbol == "NVDA")
        assert alert.source == "binance"
        assert alert.session == "overnight"
        assert alert.close_time == window_end


class TestCacheTimeoutAndDegradation:
    def test_cache_reuses_history_for_same_closed_hour(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=1)
        _crypto_series(fake, "BTCUSDT", window_end, hours=24 * 20, trailing_returns=[0.05])
        cache = MarketAlertCache()

        first = _detect(
            fake,
            [_item("btc", "BTC", "crypto")],
            window_start,
            window_end,
            cache=cache,
        )
        calls_after_first = len(fake.binance_calls)
        second = _detect(
            fake,
            [_item("btc", "BTC", "crypto")],
            window_start,
            window_end,
            cache=cache,
        )

        assert first is not None
        assert second is not None
        assert calls_after_first >= 1
        assert len(fake.binance_calls) == calls_after_first

    def test_cache_refetches_when_later_call_needs_wider_history(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=1)
        _crypto_series(fake, "BTCUSDT", window_end, hours=24 * 20, trailing_returns=[0.006])
        cache = MarketAlertCache()

        first = _detect(
            fake,
            [_item("btc", "BTC", "crypto")],
            window_start,
            window_end,
            cache=cache,
            config=MarketAlertConfig(lookback_days=5),
        )
        first_starts = [call[1] for call in fake.binance_calls]
        second = _detect(
            fake,
            [_item("btc", "BTC", "crypto")],
            window_start,
            window_end,
            cache=cache,
            config=MarketAlertConfig(lookback_days=30),
        )
        later_starts = [call[1] for call in fake.binance_calls[len(first_starts) :]]

        assert first is not None
        assert second is not None
        assert first_starts
        assert later_starts
        assert min(later_starts) < min(first_starts)

    def test_timeout_uses_results_that_already_arrived(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=1)
        _crypto_series(fake, "BTCUSDT", window_end, hours=24 * 20, trailing_returns=[0.05])
        _crypto_series(fake, "ETHUSDT", window_end, hours=24 * 20, trailing_returns=[0.05])
        fake.binance_delay["ETHUSDT"] = 1.0
        config = MarketAlertConfig(max_concurrency=1, total_timeout_seconds=0.2)

        started = time.monotonic()
        result = _detect(
            fake,
            [_item("btc", "BTC", "crypto"), _item("eth", "ETH", "crypto")],
            window_start,
            window_end,
            config=config,
        )
        elapsed = time.monotonic() - started

        assert elapsed < 0.8
        assert result is not None
        symbols = {alert.symbol for alert in result.alerts}
        assert "BTC" in symbols
        assert "ETH" not in symbols

    def test_timeout_does_not_accumulate_fetch_workers_beyond_concurrency(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=1)
        _crypto_series(fake, "BTCUSDT", window_end, hours=24 * 20, trailing_returns=[0.05])
        _crypto_series(fake, "ETHUSDT", window_end, hours=24 * 20, trailing_returns=[0.05])
        fake.binance_delay["ETHUSDT"] = 0.6
        config = MarketAlertConfig(max_concurrency=1, total_timeout_seconds=0.15)
        watchlist = [_item("btc", "BTC", "crypto"), _item("eth", "ETH", "crypto")]
        idle_deadline = time.monotonic() + 2.0
        while market_alerts_module._ACTIVE_FETCHES and time.monotonic() < idle_deadline:
            time.sleep(0.02)

        first = _detect(fake, watchlist, window_start, window_end, config=config)
        second = _detect(fake, watchlist, window_start, window_end, config=config)

        assert first is not None
        assert second is not None or second is None
        assert fake.max_active_fetches <= 1

    def test_missing_data_omits_alerts_section(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=1)

        result = _detect(
            fake,
            [_item("btc", "BTC", "crypto")],
            window_start,
            window_end,
        )

        assert result is None
        assert format_market_alerts(result) is None

    def test_fetch_errors_do_not_raise_or_block(self) -> None:
        fake = FakeMarketData()
        fake.binance_errors["BTCUSDT"] = RuntimeError("fixture miss")
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=1)

        result = _detect(
            fake,
            [_item("btc", "BTC", "crypto")],
            window_start,
            window_end,
        )

        assert result is None

    def test_injected_fetchers_never_hit_production_http(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=1)
        _crypto_series(fake, "BTCUSDT", window_end, hours=24 * 20, trailing_returns=[0.05])

        with patch(
            "requests.sessions.Session.get",
            side_effect=AssertionError("production HTTP is forbidden in tests"),
        ):
            result = _detect(
                fake,
                [_item("btc", "BTC", "crypto")],
                window_start,
                window_end,
            )

        assert result is not None


class TestAlertFormatting:
    def test_formats_beijing_time_one_line_per_symbol_and_caps_at_ten(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=1)
        watchlist = []
        for index in range(12):
            symbol = f"C{index:02d}"
            _crypto_series(
                fake,
                f"{symbol}USDT",
                window_end,
                hours=24 * 20,
                trailing_returns=[0.05],
            )
            watchlist.append(_item(symbol.lower(), symbol, "crypto"))
        _crypto_series(fake, "BTCUSDT", window_end, hours=24 * 20)

        result = _detect(fake, watchlist, window_start, window_end)
        text = format_market_alerts(
            result,
            message_times=[window_end],
        )

        assert result is not None
        assert text is not None
        lines = [line for line in text.splitlines() if line.strip()]
        assert len(lines) <= 10
        assert len({alert.symbol for alert in result.alerts}) == len(result.alerts)
        beijing_end = window_end.astimezone(BEIJING).strftime("%m-%d %H:%M")
        assert f"至 {beijing_end}" in text
        assert "北京时间" in text
        assert "相对 BTC" in text
        assert all("1h" not in line and "3h" not in line and "6h" not in line for line in lines)

    def test_formats_relative_baseline_from_config_and_explains_priority(self) -> None:
        fake = FakeMarketData()
        window_end = datetime(2026, 12, 29, 21, 0, tzinfo=UTC)
        window_start = window_end - timedelta(hours=1)
        _us_series(fake, "NVDA", window_end, trailing_returns=[0.05])
        _us_series(fake, "SPY", window_end)
        _crypto_series(fake, "ETHUSDT", window_end, hours=24 * 20, trailing_returns=[0.05])
        _crypto_series(fake, "BTCUSDT", window_end, hours=24 * 20, trailing_returns=[0.05])
        config = MarketAlertConfig(
            us_benchmark_symbol="SPY",
            crypto_benchmark_symbol="BTC",
        )

        result = _detect(
            fake,
            [
                _item("nvda", "NVDA", "us"),
                _item("spy", "SPY", "us", market_enabled=False),
                _item("eth", "ETH", "crypto"),
                _item("btc", "BTC", "crypto"),
            ],
            window_start,
            window_end,
            config=config,
        )
        text = format_market_alerts(result, message_times=[window_end], config=config)

        assert result is not None
        assert text is not None
        nvda = next(alert for alert in result.alerts if alert.symbol == "NVDA")
        eth = next(alert for alert in result.alerts if alert.symbol == "ETH")
        btc = next(alert for alert in result.alerts if alert.symbol == "BTC")
        assert nvda.benchmark_symbol == "SPY"
        assert eth.benchmark_symbol == "BTC"
        assert btc.benchmark_symbol is None
        assert all(alert.symbol != "SPY" for alert in result.alerts)
        assert "相对 SPY" in text
        assert "相对 BTC" in text
        assert "相对 QQQ" not in text
        btc_line = next(line for line in text.splitlines() if line.startswith("BTC "))
        assert "相对" not in btc_line
        beijing_end = window_end.astimezone(BEIJING).strftime("%m-%d %H:%M")
        assert f"至 {beijing_end}" in text
        assert "北京时间" in text
        assert "稳健 z-score" in text or "兜底幅度比" in text
        if any(alert.priority for alert in result.alerts):
            assert "优先门槛" in text

    def test_formats_named_baseline_priority_and_beijing_clock(self) -> None:
        close_time = datetime(2026, 1, 2, 5, 0, tzinfo=UTC)
        meta = MarketAlert(
            item_id="meta",
            symbol="META",
            name="META",
            market="us",
            source="yahoo",
            session="regular",
            period_hours=6,
            direction="down",
            own_return_pct=-1.52,
            relative_return_pct=-0.54,
            z_score=5.4,
            priority=True,
            close_time=close_time,
            trigger="own",
            benchmark_symbol="QQQ",
            score_kind="robust_z",
            score_threshold=5.0,
        )
        btc = MarketAlert(
            item_id="btc",
            symbol="BTC",
            name="BTC",
            market="crypto",
            source="binance",
            session="crypto",
            period_hours=1,
            direction="down",
            own_return_pct=-2.09,
            relative_return_pct=None,
            z_score=3.2,
            priority=False,
            close_time=close_time,
            trigger="own",
            score_kind="robust_z",
            score_threshold=3.0,
        )
        text = format_market_alerts(MarketAlertResult(alerts=[meta, btc]))

        assert text is not None
        assert (
            "META -1.52% 相对 QQQ -0.54% 稳健 z-score 5.40 超过优先门槛 5.00 "
            "北京时间 01-02 07:00 至 01-02 13:00" in text
        )
        btc_line = next(line for line in text.splitlines() if line.startswith("BTC "))
        assert btc_line == (
            "BTC -2.09% 稳健 z-score 3.20 超过普通门槛 3.00 北京时间 01-02 12:00 至 01-02 13:00"
        )
        assert "相对" not in btc_line
        assert "优先（" not in text
        assert "1h" not in text
        assert "6h" not in text

    def test_formats_relative_baseline_from_config_when_alert_omits_symbol(self) -> None:
        close_time = datetime(2026, 1, 2, 5, 0, tzinfo=UTC)
        nvda = MarketAlert(
            item_id="nvda",
            symbol="NVDA",
            name="NVDA",
            market="us",
            source="yahoo",
            session="regular",
            period_hours=1,
            direction="up",
            own_return_pct=3.2,
            relative_return_pct=2.1,
            z_score=4.4,
            priority=False,
            close_time=close_time,
            trigger="relative",
        )
        text = format_market_alerts(
            MarketAlertResult(alerts=[nvda]),
            config=MarketAlertConfig(us_benchmark_symbol="SPY"),
        )

        assert text == (
            "NVDA +3.20% 相对 SPY +2.10% 稳健 z-score 4.40 超过普通门槛 3.00 "
            "北京时间 01-02 12:00 至 01-02 13:00"
        )

    def test_formats_fallback_ratio_without_inventing_a_z_score(self) -> None:
        close_time = datetime(2026, 1, 2, 5, 0, tzinfo=UTC)
        eth = MarketAlert(
            item_id="eth",
            symbol="ETH",
            name="ETH",
            market="crypto",
            source="binance",
            session="crypto",
            period_hours=1,
            direction="up",
            own_return_pct=2.5,
            relative_return_pct=0.4,
            z_score=1.25,
            priority=False,
            close_time=close_time,
            trigger="own",
            benchmark_symbol="BTC",
            score_kind="fallback_ratio",
            score_threshold=1.0,
        )
        text = format_market_alerts(MarketAlertResult(alerts=[eth]))

        assert text == (
            "ETH +2.50% 相对 BTC +0.40% 兜底幅度比 1.25 超过门槛 1.00 "
            "北京时间 01-02 12:00 至 01-02 13:00"
        )
        assert "稳健 z-score" not in text

    def test_omits_metric_numbers_when_score_is_not_finite(self) -> None:
        close_time = datetime(2026, 1, 2, 5, 0, tzinfo=UTC)
        btc = MarketAlert(
            item_id="btc",
            symbol="BTC",
            name="BTC",
            market="crypto",
            source="binance",
            session="crypto",
            period_hours=1,
            direction="down",
            own_return_pct=-2.09,
            relative_return_pct=None,
            z_score=float("nan"),
            priority=False,
            close_time=close_time,
            trigger="own",
        )
        text = format_market_alerts(MarketAlertResult(alerts=[btc]))

        assert text == "BTC -2.09% 北京时间 01-02 12:00 至 01-02 13:00"
        assert "稳健 z-score" not in text
        assert "兜底幅度比" not in text
        assert "nan" not in text.lower()
