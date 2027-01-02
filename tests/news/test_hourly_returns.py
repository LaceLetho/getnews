"""Mocked tests for hourly-return routing, session fill, and venue stitching."""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Sequence, cast
from unittest.mock import Mock, patch

import pytest

from crypto_news_analyzer.execution_coordinator import MainController
from crypto_news_analyzer.market_data.binance_perp_hourly import (
    BinanceContract,
    BinanceHourlyReturn,
)
from crypto_news_analyzer.market_data.hourly_returns import (
    collect_unique_ticks,
    fetch_hourly_return_series,
    resolve_tick_market,
    stitch_stock_hourly_returns,
)
from crypto_news_analyzer.market_data.yahoo_hourly import YahooHourlyReturn
from crypto_news_analyzer.reporters.report_generator import HourlyReturnSeries

UTC = timezone.utc

NVDA_CONTRACT = BinanceContract(
    symbol="NVDAUSDT",
    base_asset="NVDA",
    quote_asset="USDT",
    contract_type="TRADIFI_PERPETUAL",
    status="TRADING",
    underlying_type="EQUITY",
    underlying_sub_type=(),
)
HK_CONTRACT = BinanceContract(
    symbol="HK0700USDT",
    base_asset="HK0700",
    quote_asset="USDT",
    contract_type="TRADIFI_PERPETUAL",
    status="TRADING",
    underlying_type="HK_EQUITY",
    underlying_sub_type=(),
)
KR_CONTRACT = BinanceContract(
    symbol="SAMSUNGUSDT",
    base_asset="SAMSUNG",
    quote_asset="USDT",
    contract_type="TRADIFI_PERPETUAL",
    status="TRADING",
    underlying_type="KR_EQUITY",
    underlying_sub_type=(),
)
BTC_CONTRACT = BinanceContract(
    symbol="BTCUSDT",
    base_asset="BTC",
    quote_asset="USDT",
    contract_type="PERPETUAL",
    status="TRADING",
    underlying_type="COIN",
    underlying_sub_type=(),
)

CONTRACTS = {
    "BTC": BTC_CONTRACT,
    "NVDA": NVDA_CONTRACT,
    "0700.HK": HK_CONTRACT,
    "005930.KS": KR_CONTRACT,
}

MARKETS = {
    "BTC": "crypto",
    "NVDA": "us",
    "0700.HK": "hk",
    "005930.KS": "kr",
}


def _yahoo_return(
    tick: str,
    close_time: datetime,
    close: float,
    previous_close: float,
) -> YahooHourlyReturn:
    return YahooHourlyReturn(
        tick=tick,
        symbol=tick,
        close_time=close_time,
        close=close,
        previous_close=previous_close,
        return_pct=(close / previous_close - 1.0) * 100.0,
    )


def _binance_return(
    tick: str,
    symbol: str,
    close_time: datetime,
    close: float,
    previous_close: float,
) -> BinanceHourlyReturn:
    return BinanceHourlyReturn(
        tick=tick,
        symbol=symbol,
        venue="binance",
        close_time=close_time,
        close=close,
        previous_close=previous_close,
        pct_change=(close / previous_close - 1.0) * 100.0,
    )


def _pct_by_close(series: HourlyReturnSeries, tick: str) -> Dict[datetime, float]:
    return {point.close_time: point.return_pct for point in series.points if point.tick == tick}


class TestCollectUniqueTicks:
    def test_preserves_first_seen_order_and_dedupes(self) -> None:
        analysis_results = {
            "a": SimpleNamespace(tick=["BTC", "ETH"]),
            "b": SimpleNamespace(tick=["ETH", "NVDA"]),
            "c": SimpleNamespace(tick=["BTC", "0700.HK"]),
        }
        assert collect_unique_ticks(analysis_results) == ["BTC", "ETH", "NVDA", "0700.HK"]

    def test_ignores_mock_ticks(self) -> None:
        assert collect_unique_ticks({"item1": Mock()}) == []


class TestHourlyReturnRouting:
    def test_crypto_uses_binance_only(self) -> None:
        start = datetime(2026, 12, 30, 4, 0, tzinfo=UTC)
        end = datetime(2026, 12, 30, 6, 0, tzinfo=UTC)
        yahoo = Mock(return_value=[])
        binance = Mock(
            return_value=[
                _binance_return("BTC", "BTCUSDT", end, 101.0, 100.0),
            ]
        )
        fill = Mock(return_value=[])

        series = fetch_hourly_return_series(
            ["BTC"],
            start,
            end,
            yahoo_returns_fn=yahoo,
            binance_returns_fn=binance,
            binance_fill_fn=fill,
            market_fn=lambda tick: MARKETS[tick],
            contract_fn=lambda tick: CONTRACTS.get(tick),
        )

        yahoo.assert_not_called()
        fill.assert_not_called()
        binance.assert_called_once_with("BTC", start, end)
        assert series.tick_order == ["BTC"]
        assert series.tick_markets == {"BTC": "crypto"}
        assert len(series.points) == 1
        assert series.points[0].return_pct == pytest.approx(1.0)

    def test_us_cash_session_uses_yahoo_and_overnight_uses_binance(self) -> None:
        cash_close = datetime(2026, 12, 30, 16, 0, tzinfo=UTC)  # 11:00 ET
        overnight_close = datetime(2026, 12, 31, 2, 0, tzinfo=UTC)  # 21:00 ET
        start = datetime(2026, 12, 30, 14, 0, tzinfo=UTC)
        end = datetime(2026, 12, 31, 3, 0, tzinfo=UTC)

        yahoo = Mock(return_value=[_yahoo_return("NVDA", cash_close, 101.0, 100.0)])
        binance = Mock(
            return_value=[
                _binance_return("NVDA", "NVDAUSDT", cash_close, 201.0, 200.0),
                _binance_return("NVDA", "NVDAUSDT", overnight_close, 202.0, 200.0),
            ]
        )
        fill = Mock(
            return_value=[
                _binance_return("NVDA", "NVDAUSDT", overnight_close, 202.0, 200.0),
            ]
        )

        series = fetch_hourly_return_series(
            ["NVDA"],
            start,
            end,
            yahoo_returns_fn=yahoo,
            binance_returns_fn=binance,
            binance_fill_fn=fill,
            market_fn=lambda tick: MARKETS[tick],
            contract_fn=lambda tick: CONTRACTS.get(tick),
        )

        yahoo.assert_called_once()
        binance.assert_called_once()
        fill.assert_called_once()
        pcts = _pct_by_close(series, "NVDA")
        assert pcts[cash_close] == pytest.approx(1.0)
        assert pcts[overnight_close] == pytest.approx(1.0)
        assert all(close_time.minute == 0 for close_time in pcts)

    def test_hk_lunch_and_kr_after_close_use_binance(self) -> None:
        hk_cash = datetime(2026, 12, 30, 3, 0, tzinfo=UTC)  # 11:00 HKT
        hk_lunch = datetime(2026, 12, 30, 5, 0, tzinfo=UTC)  # 13:00 HKT
        kr_cash = datetime(2026, 12, 30, 2, 0, tzinfo=UTC)  # 11:00 KST
        kr_after = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)  # 17:00 KST
        start = datetime(2026, 12, 30, 1, 0, tzinfo=UTC)
        end = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)

        def yahoo(
            tick: str, window_start: datetime, window_end: datetime
        ) -> List[YahooHourlyReturn]:
            if tick == "0700.HK":
                return [_yahoo_return(tick, hk_cash, 50.5, 50.0)]
            return [_yahoo_return(tick, kr_cash, 70.7, 70.0)]

        def binance(
            tick: str, window_start: datetime, window_end: datetime
        ) -> List[BinanceHourlyReturn]:
            symbol = "HK0700USDT" if tick == "0700.HK" else "SAMSUNGUSDT"
            cash = hk_cash if tick == "0700.HK" else kr_cash
            fill_hour = hk_lunch if tick == "0700.HK" else kr_after
            return [
                _binance_return(tick, symbol, cash, 80.8, 80.0),
                _binance_return(tick, symbol, fill_hour, 81.6, 80.8),
            ]

        def fill(
            tick: str, window_start: datetime, window_end: datetime
        ) -> List[BinanceHourlyReturn]:
            symbol = "HK0700USDT" if tick == "0700.HK" else "SAMSUNGUSDT"
            fill_hour = hk_lunch if tick == "0700.HK" else kr_after
            previous = 80.8
            close = 81.6
            return [_binance_return(tick, symbol, fill_hour, close, previous)]

        series = fetch_hourly_return_series(
            ["0700.HK", "005930.KS"],
            start,
            end,
            yahoo_returns_fn=yahoo,
            binance_returns_fn=binance,
            binance_fill_fn=fill,
            market_fn=lambda tick: MARKETS[tick],
            contract_fn=lambda tick: CONTRACTS.get(tick),
        )

        hk_pcts = _pct_by_close(series, "0700.HK")
        kr_pcts = _pct_by_close(series, "005930.KS")
        assert series.tick_markets == {"0700.HK": "hk", "005930.KS": "kr"}
        assert hk_pcts[hk_cash] == pytest.approx(1.0)
        assert hk_pcts[hk_lunch] == pytest.approx((81.6 / 80.8 - 1.0) * 100.0)
        assert kr_pcts[kr_cash] == pytest.approx(1.0)
        assert kr_pcts[kr_after] == pytest.approx((81.6 / 80.8 - 1.0) * 100.0)

    def test_missing_yahoo_cash_bar_is_filled_from_binance(self) -> None:
        cash_close = datetime(2026, 12, 30, 16, 0, tzinfo=UTC)  # 11:00 ET
        start = datetime(2026, 12, 30, 14, 0, tzinfo=UTC)
        end = datetime(2026, 12, 30, 17, 0, tzinfo=UTC)
        yahoo = Mock(return_value=[])
        binance_cash = _binance_return("NVDA", "NVDAUSDT", cash_close, 210.0, 200.0)
        binance = Mock(return_value=[binance_cash])
        fill = Mock(return_value=[])

        series = fetch_hourly_return_series(
            ["NVDA"],
            start,
            end,
            yahoo_returns_fn=yahoo,
            binance_returns_fn=binance,
            binance_fill_fn=fill,
            market_fn=lambda tick: MARKETS[tick],
            contract_fn=lambda tick: CONTRACTS.get(tick),
        )

        pcts = _pct_by_close(series, "NVDA")
        assert pcts[cash_close] == pytest.approx(5.0)

    def test_stock_session_fill_reuses_one_binance_series(self) -> None:
        cash_close = datetime(2026, 12, 30, 16, 0, tzinfo=UTC)  # 11:00 ET
        overnight_close = datetime(2026, 12, 31, 2, 0, tzinfo=UTC)  # 21:00 ET
        start = datetime(2026, 12, 30, 14, 0, tzinfo=UTC)
        end = datetime(2026, 12, 31, 3, 0, tzinfo=UTC)
        yahoo = Mock(return_value=[_yahoo_return("NVDA", cash_close, 101.0, 100.0)])
        binance = Mock(
            return_value=[
                _binance_return("NVDA", "NVDAUSDT", cash_close, 201.0, 200.0),
                _binance_return("NVDA", "NVDAUSDT", overnight_close, 202.0, 200.0),
            ]
        )

        series = fetch_hourly_return_series(
            ["NVDA"],
            start,
            end,
            yahoo_returns_fn=yahoo,
            binance_returns_fn=binance,
            market_fn=lambda tick: MARKETS[tick],
            contract_fn=lambda tick: CONTRACTS.get(tick),
        )

        binance.assert_called_once_with("NVDA", start, end)
        pcts = _pct_by_close(series, "NVDA")
        assert pcts[cash_close] == pytest.approx(1.0)
        assert pcts[overnight_close] == pytest.approx(1.0)
        assert all(close_time.minute == 0 for close_time in pcts)

    def test_single_tick_failure_does_not_block_other_ticks(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        start = datetime(2026, 12, 30, 4, 0, tzinfo=UTC)
        end = datetime(2026, 12, 30, 6, 0, tzinfo=UTC)

        def binance(
            tick: str, window_start: datetime, window_end: datetime
        ) -> Sequence[BinanceHourlyReturn]:
            if tick == "HYPE":
                raise RuntimeError("invalid symbol")
            return [_binance_return(tick, "BTCUSDT", end, 101.0, 100.0)]

        with caplog.at_level("ERROR"):
            series = fetch_hourly_return_series(
                ["HYPE", "BTC"],
                start,
                end,
                yahoo_returns_fn=Mock(return_value=[]),
                binance_returns_fn=binance,
                binance_fill_fn=Mock(return_value=[]),
                market_fn=lambda tick: "crypto",
                contract_fn=lambda tick: None,
            )

        assert [point.tick for point in series.points] == ["BTC"]
        assert "tick=HYPE" in caplog.text
        assert "invalid symbol" in caplog.text

    def test_nvda_reaches_yahoo_when_exchange_info_unavailable(self) -> None:
        cash_close = datetime(2026, 12, 30, 16, 0, tzinfo=UTC)  # 11:00 ET
        start = datetime(2026, 12, 30, 14, 0, tzinfo=UTC)
        end = datetime(2026, 12, 30, 16, 0, tzinfo=UTC)
        client = Mock()
        client.load_exchange_info.return_value = {}
        client.resolve_symbol.return_value = "NVDAUSDT"
        client.exchange_info_available.return_value = False
        yahoo = Mock(return_value=[_yahoo_return("NVDA", cash_close, 101.0, 100.0)])
        binance = Mock(
            return_value=[
                _binance_return("NVDA", "NVDAUSDT", cash_close, 201.0, 200.0),
            ]
        )

        assert resolve_tick_market("NVDA", client) == "us"

        series = fetch_hourly_return_series(
            ["NVDA"],
            start,
            end,
            yahoo_returns_fn=yahoo,
            binance_returns_fn=binance,
            binance_client=client,
        )

        yahoo.assert_called_once()
        pcts = _pct_by_close(series, "NVDA")
        assert pcts[cash_close] == pytest.approx(1.0)
        assert all(close_time.minute == 0 for close_time in pcts)

    def test_listed_crypto_stays_crypto_when_exchange_info_loaded(self) -> None:
        client = Mock()
        client.load_exchange_info.return_value = {"BTCUSDT": BTC_CONTRACT}
        client.resolve_symbol.return_value = "BTCUSDT"
        client.exchange_info_available.return_value = True

        assert resolve_tick_market("BTC", client) == "crypto"


class TestNoCrossVenueDivision:
    def test_yahoo_to_binance_and_back_use_same_venue_previous_close(self) -> None:
        yahoo_cash = datetime(2026, 12, 30, 20, 0, tzinfo=UTC)  # 15:00 ET post
        binance_overnight = datetime(2026, 12, 31, 1, 0, tzinfo=UTC)  # 20:00 ET
        yahoo_next_pre = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)  # 05:00 ET next day

        yahoo_prev_close = 100.0
        yahoo_cash_close = 101.0
        yahoo_next_close = 102.0
        binance_prev_close = 200.0
        binance_overnight_close = 202.0

        yahoo_returns = [
            _yahoo_return("NVDA", yahoo_cash, yahoo_cash_close, yahoo_prev_close),
            _yahoo_return("NVDA", yahoo_next_pre, yahoo_next_close, yahoo_cash_close),
        ]
        binance_returns = [
            _binance_return(
                "NVDA",
                "NVDAUSDT",
                binance_overnight,
                binance_overnight_close,
                binance_prev_close,
            )
        ]
        fill_returns = list(binance_returns)

        points = stitch_stock_hourly_returns(
            "NVDA",
            yahoo_returns,
            binance_returns,
            fill_returns,
            contract=NVDA_CONTRACT,
        )
        pcts = {point.close_time: point.return_pct for point in points}

        yahoo_cash_pct = (yahoo_cash_close / yahoo_prev_close - 1.0) * 100.0
        binance_overnight_pct = (binance_overnight_close / binance_prev_close - 1.0) * 100.0
        yahoo_next_pct = (yahoo_next_close / yahoo_cash_close - 1.0) * 100.0
        mixed_yahoo_to_binance = (binance_overnight_close / yahoo_cash_close - 1.0) * 100.0
        mixed_binance_to_yahoo = (yahoo_next_close / binance_overnight_close - 1.0) * 100.0

        assert pcts[yahoo_cash] == pytest.approx(yahoo_cash_pct)
        assert pcts[binance_overnight] == pytest.approx(binance_overnight_pct)
        assert pcts[yahoo_next_pre] == pytest.approx(yahoo_next_pct)
        assert pcts[binance_overnight] != pytest.approx(mixed_yahoo_to_binance)
        assert pcts[yahoo_next_pre] != pytest.approx(mixed_binance_to_yahoo)
        assert abs(mixed_yahoo_to_binance) > 50.0
        assert abs(mixed_binance_to_yahoo) > 40.0

    def test_hk_close_and_kr_close_keep_yahoo_on_clock_hour(self) -> None:
        hk_close = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)  # 16:00 HKT
        hk_after = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)  # 17:00 HKT
        kr_close = datetime(2026, 12, 30, 7, 0, tzinfo=UTC)  # 16:00 KST
        kr_after = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)  # 17:00 KST

        hk_points = stitch_stock_hourly_returns(
            "0700.HK",
            [_yahoo_return("0700.HK", hk_close, 50.5, 50.0)],
            [
                _binance_return("0700.HK", "HK0700USDT", hk_close, 80.8, 80.0),
                _binance_return("0700.HK", "HK0700USDT", hk_after, 81.6, 80.8),
            ],
            [_binance_return("0700.HK", "HK0700USDT", hk_after, 81.6, 80.8)],
            contract=HK_CONTRACT,
        )
        kr_points = stitch_stock_hourly_returns(
            "005930.KS",
            [_yahoo_return("005930.KS", kr_close, 70.7, 70.0)],
            [
                _binance_return("005930.KS", "SAMSUNGUSDT", kr_close, 90.9, 90.0),
                _binance_return("005930.KS", "SAMSUNGUSDT", kr_after, 91.8, 90.9),
            ],
            [_binance_return("005930.KS", "SAMSUNGUSDT", kr_after, 91.8, 90.9)],
            contract=KR_CONTRACT,
        )

        hk_pcts = {point.close_time: point.return_pct for point in hk_points}
        kr_pcts = {point.close_time: point.return_pct for point in kr_points}
        assert hk_pcts[hk_close] == pytest.approx(1.0)
        assert hk_pcts[hk_after] == pytest.approx((81.6 / 80.8 - 1.0) * 100.0)
        assert kr_pcts[kr_close] == pytest.approx(1.0)
        assert kr_pcts[kr_after] == pytest.approx((91.8 / 90.9 - 1.0) * 100.0)
        mixed_hk = (80.8 / 50.0 - 1.0) * 100.0
        mixed_kr = (90.9 / 70.0 - 1.0) * 100.0
        assert hk_pcts[hk_close] != pytest.approx(mixed_hk)
        assert kr_pcts[kr_close] != pytest.approx(mixed_kr)

    def test_half_hour_yahoo_rows_are_dropped(self) -> None:
        half_hour = datetime(2026, 12, 30, 15, 30, tzinfo=UTC)
        clock_hour = datetime(2026, 12, 30, 16, 0, tzinfo=UTC)
        points = stitch_stock_hourly_returns(
            "NVDA",
            [_yahoo_return("NVDA", half_hour, 101.0, 100.0)],
            [_binance_return("NVDA", "NVDAUSDT", clock_hour, 201.0, 200.0)],
            [],
            contract=NVDA_CONTRACT,
        )
        pcts = {point.close_time: point.return_pct for point in points}
        assert half_hour not in pcts
        assert pcts[clock_hour] == pytest.approx(0.5)


class TestReportingStageWiring:
    def test_reporting_stage_passes_hourly_returns_into_document(self) -> None:
        controller = MainController.__new__(MainController)
        controller.logger = Mock()
        controller.llm_analyzer = Mock()
        controller.llm_analyzer.get_model_info.return_value = "test-model"
        controller.report_generator = Mock()
        controller.report_generator.generate_telegram_report.return_value = "chat"
        controller.report_generator.generate_document_report.return_value = "doc"

        analysis = SimpleNamespace(tick=["BTC", "NVDA"])
        categorized_items = {"大户动向": [analysis]}
        analysis_results = {"item1": analysis}
        hourly = HourlyReturnSeries(tick_order=["BTC", "NVDA"], points=[])

        with patch(
            "crypto_news_analyzer.execution_coordinator.fetch_hourly_return_series",
            return_value=hourly,
        ) as fetch_mock:
            result = controller._execute_reporting_stage(
                cast(Any, categorized_items), cast(Any, analysis_results), Mock(), 24
            )

        assert result["success"] is True
        fetch_mock.assert_called_once()
        assert fetch_mock.call_args[0][0] == ["BTC", "NVDA"]
        analyzed_data = controller.report_generator.generate_document_report.call_args[0][0]
        assert analyzed_data.hourly_returns is hourly

    def test_uncaught_market_data_error_still_builds_news_document(self) -> None:
        controller = MainController.__new__(MainController)
        controller.logger = Mock()
        controller.llm_analyzer = Mock()
        controller.llm_analyzer.get_model_info.return_value = "test-model"
        controller.report_generator = Mock()
        controller.report_generator.generate_telegram_report.return_value = "chat"
        controller.report_generator.generate_document_report.return_value = "news-only"

        analysis = SimpleNamespace(tick=["BTC"])
        with patch(
            "crypto_news_analyzer.execution_coordinator.fetch_hourly_return_series",
            side_effect=RuntimeError("market data exploded"),
        ):
            result = controller._execute_reporting_stage(
                cast(Any, {"大户动向": [analysis]}),
                cast(Any, {"item1": analysis}),
                Mock(),
                24,
            )

        assert result["success"] is True
        assert result["document_content"] == "news-only"
        controller.logger.error.assert_called()
        error_text = " ".join(str(arg) for arg in controller.logger.error.call_args[0])
        assert "小时行情获取失败" in error_text
        assert "market data exploded" in error_text
        analyzed_data = controller.report_generator.generate_document_report.call_args[0][0]
        assert analyzed_data.hourly_returns is None
