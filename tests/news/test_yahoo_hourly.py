"""Yahoo 30m chart client aggregated to clock-hour unit tests."""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence
from unittest.mock import Mock, patch

import pytest
import requests  # type: ignore[import-untyped]

from crypto_news_analyzer.market_data.yahoo_hourly import (
    YahooHourlyBar,
    YahooHourlyClient,
    clip_yahoo_hourly_bars,
    compute_yahoo_hourly_returns,
    fetch_yahoo_hourly_bars,
    get_yahoo_hourly_returns,
    parse_yahoo_chart_bars,
    to_yahoo_symbol,
)

UTC = timezone.utc


def _ts(year: int, month: int, day: int, hour: int, minute: int = 0, second: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, second, tzinfo=UTC).timestamp())


def _chart_payload(
    timestamps: List[int],
    closes: Sequence[Optional[float]],
    *,
    trading_periods: Optional[Any] = None,
    current_trading_period: Optional[Any] = None,
    error: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    if error is not None:
        return {"chart": {"result": None, "error": error}}
    meta: Dict[str, Any] = {}
    if trading_periods is not None:
        meta["tradingPeriods"] = trading_periods
    if current_trading_period is not None:
        meta["currentTradingPeriod"] = current_trading_period
    return {
        "chart": {
            "result": [
                {
                    "meta": meta,
                    "timestamp": timestamps,
                    "indicators": {"quote": [{"close": closes}]},
                }
            ],
            "error": None,
        }
    }


def _response(status_code: int = 200, payload: Optional[Dict[str, Any]] = None) -> Mock:
    response = Mock()
    response.status_code = status_code
    response.json.return_value = payload if payload is not None else {}
    return response


class TestToYahooSymbol:
    def test_stock_ticks_stay_unchanged(self) -> None:
        assert to_yahoo_symbol("NVDA") == "NVDA"
        assert to_yahoo_symbol("0700.HK") == "0700.HK"
        assert to_yahoo_symbol("005930.KS") == "005930.KS"
        assert to_yahoo_symbol(" nvda ") == "NVDA"


class TestParseYahooChartBars:
    def test_aggregates_us_30m_bars_onto_clock_hours(self) -> None:
        # 2026-12-29 America/New_York EST: 09:00 pre, 09:30 regular, 16:00 post
        timestamps = [
            _ts(2026, 12, 29, 14, 0),  # 09:00 ET pre
            _ts(2026, 12, 29, 14, 30),  # 09:30 ET regular
            _ts(2026, 12, 29, 15, 0),  # 10:00 ET
            _ts(2026, 12, 29, 15, 30),  # 10:30 ET
            _ts(2026, 12, 29, 20, 30),  # 15:30 ET regular
            _ts(2026, 12, 29, 21, 0),  # 16:00 ET post
            _ts(2026, 12, 30, 0, 30),  # 19:30 ET post
            _ts(2026, 12, 30, 0, 59, 59),  # live snapshot, dropped
        ]
        closes = [141.84, 141.56, 142.16, 141.26, 140.10, 139.90, 139.84, 139.84]
        payload = _chart_payload(timestamps, closes)

        bars = parse_yahoo_chart_bars(
            payload,
            tick="NVDA",
            symbol="NVDA",
            window_end=datetime(2026, 12, 30, 1, 0, tzinfo=UTC),
        )

        assert [bar.close_time for bar in bars] == [
            datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
            datetime(2026, 12, 29, 16, 0, tzinfo=UTC),
            datetime(2026, 12, 29, 21, 0, tzinfo=UTC),
            datetime(2026, 12, 29, 22, 0, tzinfo=UTC),
            datetime(2026, 12, 30, 1, 0, tzinfo=UTC),
        ]
        # 09:00-10:00 ET mixes the last pre-market half hour with the open.
        assert bars[0].close == 141.56
        assert bars[1].close == 141.26
        assert bars[2].close == 140.10
        assert bars[3].close == 139.90
        assert bars[4].close == 139.84
        assert all(bar.close_time.minute == 0 for bar in bars)

    def test_hk_open_lunch_and_closing_auction_map_to_clock_hours(self) -> None:
        payload = _chart_payload(
            [
                _ts(2026, 12, 29, 1, 30),  # 09:30 HKT open
                _ts(2026, 12, 29, 2, 0),  # 10:00 HKT
                _ts(2026, 12, 29, 2, 30),  # 10:30 HKT
                _ts(2026, 12, 29, 3, 0),  # 11:00 HKT
                _ts(2026, 12, 29, 3, 30),  # 11:30 HKT
                _ts(2026, 12, 29, 4, 0),  # 12:00 HKT lunch, null
                _ts(2026, 12, 29, 4, 30),  # 12:30 HKT lunch, null
                _ts(2026, 12, 29, 5, 0),  # 13:00 HKT
                _ts(2026, 12, 29, 5, 30),  # 13:30 HKT
                _ts(2026, 12, 29, 7, 0),  # 15:00 HKT
                _ts(2026, 12, 29, 7, 30),  # 15:30 HKT
                _ts(2026, 12, 29, 8, 0),  # 16:00 HKT closing auction
            ],
            [350.6, 351.6, 351.4, 351.5, 351.2, None, None, 350.8, 350.4, 348.8, 348.2, 348.4],
        )

        bars = parse_yahoo_chart_bars(
            payload,
            tick="0700.HK",
            symbol="0700.HK",
            window_end=datetime(2026, 12, 29, 8, 10, tzinfo=UTC),
        )

        assert [bar.close_time for bar in bars] == [
            datetime(2026, 12, 29, 2, 0, tzinfo=UTC),  # 10:00 HKT
            datetime(2026, 12, 29, 3, 0, tzinfo=UTC),  # 11:00 HKT
            datetime(2026, 12, 29, 4, 0, tzinfo=UTC),  # 12:00 HKT
            datetime(2026, 12, 29, 6, 0, tzinfo=UTC),  # 14:00 HKT
            datetime(2026, 12, 29, 8, 0, tzinfo=UTC),  # 16:00 HKT
        ]
        assert bars[0].close == 350.6
        assert bars[1].close == 351.4
        assert bars[2].close == 351.2
        assert bars[3].close == 350.4
        assert bars[4].close == 348.4

    def test_hk_half_day_close_print_folds_into_noon(self) -> None:
        payload = _chart_payload(
            [
                _ts(2026, 12, 24, 3, 30),  # 11:30 HKT
                _ts(2026, 12, 24, 4, 6),  # 12:06 HKT half-day close
            ],
            [358.8, 359.0],
        )

        bars = parse_yahoo_chart_bars(
            payload,
            tick="0700.HK",
            symbol="0700.HK",
            window_end=datetime(2026, 12, 24, 4, 10, tzinfo=UTC),
        )

        assert len(bars) == 1
        assert bars[0].close_time == datetime(2026, 12, 24, 4, 0, tzinfo=UTC)
        assert bars[0].close == 359.0

    def test_kr_1530_close_lands_on_1600_kst_row(self) -> None:
        payload = _chart_payload(
            [
                _ts(2026, 12, 30, 0, 0),  # 09:00 KST
                _ts(2026, 12, 30, 0, 30),  # 09:30 KST
                _ts(2026, 12, 30, 5, 0),  # 14:00 KST
                _ts(2026, 12, 30, 5, 30),  # 14:30 KST
                _ts(2026, 12, 30, 6, 0),  # 15:00 KST, covers 15:00-15:30
            ],
            [175650.0, 177300.0, 175800.0, 175800.0, 176100.0],
        )

        bars = parse_yahoo_chart_bars(
            payload,
            tick="005930.KS",
            symbol="005930.KS",
            window_end=datetime(2026, 12, 30, 7, 0, tzinfo=UTC),
        )

        assert [bar.close_time for bar in bars] == [
            datetime(2026, 12, 30, 1, 0, tzinfo=UTC),  # 10:00 KST
            datetime(2026, 12, 30, 6, 0, tzinfo=UTC),  # 15:00 KST
            datetime(2026, 12, 30, 7, 0, tzinfo=UTC),  # 16:00 KST
        ]
        assert bars[0].close == 177300.0
        assert bars[-1].close == 176100.0

    def test_incomplete_clock_hour_is_omitted(self) -> None:
        payload = _chart_payload(
            [
                _ts(2026, 12, 29, 14, 0),
                _ts(2026, 12, 29, 14, 30),
                _ts(2026, 12, 29, 15, 0),
            ],
            [141.84, 141.56, 142.16],
        )

        bars = parse_yahoo_chart_bars(
            payload,
            tick="NVDA",
            symbol="NVDA",
            window_end=datetime(2026, 12, 29, 15, 20, tzinfo=UTC),
        )

        assert [bar.close_time for bar in bars] == [datetime(2026, 12, 29, 15, 0, tzinfo=UTC)]
        assert bars[0].close == 141.56

    def test_skips_null_closes(self) -> None:
        payload = _chart_payload(
            [_ts(2026, 12, 29, 1, 30), _ts(2026, 12, 29, 2, 0), _ts(2026, 12, 29, 2, 30)],
            [350.6, None, 351.2],
        )

        bars = parse_yahoo_chart_bars(
            payload,
            tick="0700.HK",
            symbol="0700.HK",
            window_end=datetime(2026, 12, 29, 3, 0, tzinfo=UTC),
        )

        assert [bar.close for bar in bars] == [350.6, 351.2]
        assert [bar.close_time for bar in bars] == [
            datetime(2026, 12, 29, 2, 0, tzinfo=UTC),
            datetime(2026, 12, 29, 3, 0, tzinfo=UTC),
        ]


class TestWindowClipping:
    def test_clip_keeps_bars_whose_close_is_inside_window(self) -> None:
        bars = [
            YahooHourlyBar(
                tick="NVDA",
                symbol="NVDA",
                bar_start=datetime(2026, 12, 29, 14, 0, tzinfo=UTC),
                close_time=datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
                close=141.84,
            ),
            YahooHourlyBar(
                tick="NVDA",
                symbol="NVDA",
                bar_start=datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
                close_time=datetime(2026, 12, 29, 16, 0, tzinfo=UTC),
                close=142.16,
            ),
            YahooHourlyBar(
                tick="NVDA",
                symbol="NVDA",
                bar_start=datetime(2026, 12, 29, 16, 0, tzinfo=UTC),
                close_time=datetime(2026, 12, 29, 17, 0, tzinfo=UTC),
                close=141.07,
            ),
        ]

        clipped = clip_yahoo_hourly_bars(
            bars,
            datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
            datetime(2026, 12, 29, 16, 0, tzinfo=UTC),
        )

        assert [bar.close for bar in clipped] == [141.84, 142.16]


class TestYahooHourlyReturns:
    def test_close_to_close_uses_previous_yahoo_bar_only(self) -> None:
        bars = [
            YahooHourlyBar(
                tick="NVDA",
                symbol="NVDA",
                bar_start=datetime(2026, 12, 29, 13, 0, tzinfo=UTC),
                close_time=datetime(2026, 12, 29, 14, 0, tzinfo=UTC),
                close=100.0,
            ),
            YahooHourlyBar(
                tick="NVDA",
                symbol="NVDA",
                bar_start=datetime(2026, 12, 29, 14, 0, tzinfo=UTC),
                close_time=datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
                close=101.0,
            ),
            YahooHourlyBar(
                tick="NVDA",
                symbol="NVDA",
                bar_start=datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
                close_time=datetime(2026, 12, 29, 16, 0, tzinfo=UTC),
                close=99.99,
            ),
        ]

        returns = compute_yahoo_hourly_returns(
            bars,
            datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
            datetime(2026, 12, 29, 16, 0, tzinfo=UTC),
        )

        assert len(returns) == 2
        assert returns[0].previous_close == 100.0
        assert returns[0].close == 101.0
        assert returns[0].return_pct == pytest.approx(1.0)
        assert returns[1].previous_close == 101.0
        assert returns[1].return_pct == pytest.approx(-1.0)
        assert all(item.venue == "yahoo" for item in returns)

    def test_missing_previous_close_logs_error_and_skips_hour(self) -> None:
        bars = [
            YahooHourlyBar(
                tick="NVDA",
                symbol="NVDA",
                bar_start=datetime(2026, 12, 29, 14, 0, tzinfo=UTC),
                close_time=datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
                close=101.0,
            )
        ]

        with patch("crypto_news_analyzer.market_data.yahoo_hourly.logger") as mock_logger:
            returns = compute_yahoo_hourly_returns(
                bars,
                datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
                datetime(2026, 12, 29, 16, 0, tzinfo=UTC),
                tick="NVDA",
                symbol="NVDA",
            )

        assert returns == []
        mock_logger.error.assert_called_once()
        message = mock_logger.error.call_args[0][0] % mock_logger.error.call_args[0][1:]
        assert "tick=NVDA" in message
        assert "venue=yahoo" in message
        assert "symbols=NVDA" in message
        assert "missing previous close" in message


class TestYahooHourlyClient:
    def test_request_uses_timeout_and_include_pre_post(self) -> None:
        session = Mock()
        session.headers = {}
        session.get.return_value = _response(
            payload=_chart_payload(
                [_ts(2026, 12, 29, 14, 0), _ts(2026, 12, 29, 14, 30), _ts(2026, 12, 29, 15, 0)],
                [100.0, 100.5, 101.0],
            )
        )
        client = YahooHourlyClient(timeout=7.5, max_retries=1, session=session)

        bars = client.fetch_bars(
            "NVDA",
            datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
            datetime(2026, 12, 29, 16, 0, tzinfo=UTC),
        )

        assert len(bars) == 2
        session.get.assert_called_once()
        args, kwargs = session.get.call_args
        assert args[0] == "https://query1.finance.yahoo.com/v8/finance/chart/NVDA"
        assert kwargs["timeout"] == 7.5
        assert kwargs["params"]["interval"] == "30m"
        assert kwargs["params"]["includePrePost"] == "true"
        assert "period1" in kwargs["params"]
        assert "period2" in kwargs["params"]

    def test_hk_and_kr_symbols_are_requested_as_is(self) -> None:
        session = Mock()
        session.headers = {}
        session.get.return_value = _response(
            payload=_chart_payload([_ts(2026, 12, 29, 1, 30)], [350.6])
        )
        client = YahooHourlyClient(max_retries=1, session=session)
        start = datetime(2026, 12, 29, 2, 0, tzinfo=UTC)
        end = datetime(2026, 12, 29, 4, 0, tzinfo=UTC)

        client.fetch_bars("0700.HK", start, end)
        client.fetch_bars("005930.KS", start, end)

        requested = [call.args[0] for call in session.get.call_args_list]
        assert requested == [
            "https://query1.finance.yahoo.com/v8/finance/chart/0700.HK",
            "https://query1.finance.yahoo.com/v8/finance/chart/005930.KS",
        ]

    def test_http_429_logs_error_and_returns_empty(self) -> None:
        session = Mock()
        session.headers = {}
        session.get.return_value = _response(status_code=429)
        client = YahooHourlyClient(max_retries=1, session=session)

        with patch("crypto_news_analyzer.market_data.yahoo_hourly.logger") as mock_logger:
            bars = client.fetch_bars(
                "NVDA",
                datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
                datetime(2026, 12, 29, 16, 0, tzinfo=UTC),
            )

        assert bars == []
        mock_logger.error.assert_called()
        message = mock_logger.error.call_args[0][0] % mock_logger.error.call_args[0][1:]
        assert message == "小时行情获取失败: tick=NVDA venue=yahoo symbols=NVDA reason=HTTP 429"

    def test_timeout_logs_error_and_does_not_raise(self) -> None:
        session = Mock()
        session.headers = {}
        session.get.side_effect = requests.Timeout("timed out")
        client = YahooHourlyClient(max_retries=1, session=session)

        with patch("crypto_news_analyzer.market_data.yahoo_hourly.logger") as mock_logger:
            returns = client.get_returns(
                "NVDA",
                datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
                datetime(2026, 12, 29, 16, 0, tzinfo=UTC),
            )

        assert returns == []
        message = mock_logger.error.call_args[0][0] % mock_logger.error.call_args[0][1:]
        assert "tick=NVDA" in message
        assert "venue=yahoo" in message
        assert "symbols=NVDA" in message
        assert "timeout" in message

    def test_retries_server_error_then_succeeds(self) -> None:
        session = Mock()
        session.headers = {}
        session.get.side_effect = [
            _response(status_code=503),
            _response(
                payload=_chart_payload(
                    [
                        _ts(2026, 12, 29, 13, 30),
                        _ts(2026, 12, 29, 14, 0),
                        _ts(2026, 12, 29, 14, 30),
                    ],
                    [100.0, 101.0, 102.0],
                )
            ),
        ]
        client = YahooHourlyClient(
            max_retries=3,
            retry_backoff_seconds=0,
            session=session,
        )

        with patch("crypto_news_analyzer.market_data.yahoo_hourly.time.sleep") as mock_sleep:
            returns = client.get_returns(
                "NVDA",
                datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
                datetime(2026, 12, 29, 16, 0, tzinfo=UTC),
            )

        assert session.get.call_count == 2
        mock_sleep.assert_not_called()
        assert len(returns) == 1
        assert returns[0].close_time == datetime(2026, 12, 29, 15, 0, tzinfo=UTC)
        assert returns[0].return_pct == pytest.approx(2.0)

    def test_lookback_period1_is_before_window_start(self) -> None:
        session = Mock()
        session.headers = {}
        session.get.return_value = _response(
            payload=_chart_payload(
                [_ts(2026, 12, 28, 21, 0), _ts(2026, 12, 29, 14, 0)],
                [100.0, 101.0],
            )
        )
        start = datetime(2026, 12, 29, 14, 0, tzinfo=UTC)
        end = datetime(2026, 12, 29, 16, 0, tzinfo=UTC)
        client = YahooHourlyClient(max_retries=1, lookback=timedelta(days=7), session=session)

        client.fetch_bars("NVDA", start, end)

        params = session.get.call_args.kwargs["params"]
        assert int(params["period1"]) == int((start - timedelta(days=7)).timestamp())
        assert int(params["period2"]) == int(end.timestamp())

    def test_module_helpers_do_not_raise_on_failure(self) -> None:
        session = Mock()
        session.headers = {}
        session.get.side_effect = requests.ConnectionError("boom")

        bars = fetch_yahoo_hourly_bars(
            "NVDA",
            datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
            datetime(2026, 12, 29, 16, 0, tzinfo=UTC),
            max_retries=1,
            session=session,
        )
        returns = get_yahoo_hourly_returns(
            "NVDA",
            datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
            datetime(2026, 12, 29, 16, 0, tzinfo=UTC),
            max_retries=1,
            session=session,
        )

        assert bars == []
        assert returns == []
