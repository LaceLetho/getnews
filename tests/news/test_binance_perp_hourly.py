"""Mocked unit tests for the Binance USD-M perpetual hourly client."""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
import pytest
import requests  # type: ignore[import-untyped]

from crypto_news_analyzer.market_data.binance_perp_hourly import (
    BinancePerpHourlyClient,
    compute_close_to_close_returns,
    fetch_binance_hourly_returns,
    fetch_binance_session_fill_returns,
    filter_perpetual_contracts,
    is_binance_session_fill_hour,
    map_tick_to_candidate_symbols,
    parse_klines,
)

UTC = timezone.utc


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def _kline(open_time: datetime, close: float) -> List[Any]:
    close_time = open_time + timedelta(hours=1) - timedelta(milliseconds=1)
    return [
        _ms(open_time),
        str(close),
        str(close),
        str(close),
        str(close),
        "1",
        _ms(close_time),
        "1",
        1,
        "1",
        "1",
        "0",
    ]


def _contract(
    symbol: str,
    base_asset: str,
    contract_type: str = "PERPETUAL",
    underlying_type: str = "COIN",
    status: str = "TRADING",
    quote_asset: str = "USDT",
) -> Dict[str, Any]:
    return {
        "symbol": symbol,
        "baseAsset": base_asset,
        "quoteAsset": quote_asset,
        "contractType": contract_type,
        "status": status,
        "underlyingType": underlying_type,
        "underlyingSubType": [],
    }


def _exchange_info(*contracts: Dict[str, Any]) -> Dict[str, Any]:
    extras = [
        _contract("BTCUSDT_250328", "BTC", contract_type="CURRENT_QUARTER"),
        _contract("ETHUSD_PERP", "ETH", quote_asset="USD"),
        _contract("OLDUSDT", "OLD", status="SETTLING"),
    ]
    return {"symbols": list(contracts) + extras}


DEFAULT_CONTRACTS = _exchange_info(
    _contract("BTCUSDT", "BTC"),
    _contract("HYPEUSDT", "HYPE"),
    _contract("1000PEPEUSDT", "1000PEPE"),
    _contract("NVDAUSDT", "NVDA", "TRADIFI_PERPETUAL", "EQUITY"),
    _contract("HK0700USDT", "HK0700", "TRADIFI_PERPETUAL", "HK_EQUITY"),
    _contract("TENCENTUSDT", "TENCENT", "TRADIFI_PERPETUAL", "HK_EQUITY"),
    _contract("SAMSUNGUSDT", "SAMSUNG", "TRADIFI_PERPETUAL", "KR_EQUITY"),
    _contract("SKHYNIXUSDT", "SKHYNIX", "TRADIFI_PERPETUAL", "KR_EQUITY"),
)


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        payload: Any = None,
        text: str = "",
    ):
        self.status_code = status_code
        self._payload = payload
        self.text = text or ("" if payload is None else str(payload))

    def json(self) -> Any:
        if isinstance(self._payload, Exception):
            raise self._payload
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    def __init__(self) -> None:
        self.headers: Dict[str, str] = {}
        self.calls: List[Dict[str, Any]] = []
        self._handlers: List[Any] = []

    def queue(self, handler: Any) -> None:
        self._handlers.append(handler)

    def get(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> FakeResponse:
        self.calls.append({"url": url, "params": params or {}, "timeout": timeout})
        if not self._handlers:
            raise AssertionError(f"unexpected request: {url} {params}")
        handler = self._handlers.pop(0)
        if isinstance(handler, Exception):
            raise handler
        if callable(handler):
            result = handler(url, params or {}, timeout)
            if not isinstance(result, FakeResponse):
                raise AssertionError("handler must return FakeResponse")
            return result
        if not isinstance(handler, FakeResponse):
            raise AssertionError("queued handler must be a FakeResponse")
        return handler


def _client(session: FakeSession, **kwargs: Any) -> BinancePerpHourlyClient:
    sleeps: List[float] = []
    kwargs.setdefault("sleep_fn", sleeps.append)
    kwargs.setdefault("timeout", 7.5)
    kwargs.setdefault("max_retries", 3)
    client = BinancePerpHourlyClient(session=session, **kwargs)
    client._test_sleeps = sleeps  # type: ignore[attr-defined]
    return client


def _queue_exchange_info(session: FakeSession, payload: Optional[Dict[str, Any]] = None) -> None:
    session.queue(FakeResponse(payload=payload or DEFAULT_CONTRACTS))


def _queue_klines(session: FakeSession, rows: List[List[Any]]) -> None:
    session.queue(FakeResponse(payload=rows))


class TestExchangeInfoFilter:
    def test_keeps_perpetual_and_tradifi_usdt_trading(self):
        contracts = filter_perpetual_contracts(DEFAULT_CONTRACTS)
        assert "BTCUSDT" in contracts
        assert "NVDAUSDT" in contracts
        assert "HK0700USDT" in contracts
        assert contracts["NVDAUSDT"].contract_type == "TRADIFI_PERPETUAL"
        assert "BTCUSDT_250328" not in contracts
        assert "ETHUSD_PERP" not in contracts
        assert "OLDUSDT" not in contracts


class TestTickMapping:
    def test_maps_crypto_and_stock_ticks(self):
        contracts = filter_perpetual_contracts(DEFAULT_CONTRACTS)
        assert map_tick_to_candidate_symbols("BTC", contracts)[0] == "BTCUSDT"
        assert map_tick_to_candidate_symbols("btc-usd", contracts)[0] == "BTCUSDT"
        assert map_tick_to_candidate_symbols("BTCUSDT", contracts)[0] == "BTCUSDT"
        assert map_tick_to_candidate_symbols("HYPE", contracts)[0] == "HYPEUSDT"
        assert map_tick_to_candidate_symbols("NVDA", contracts)[0] == "NVDAUSDT"
        assert map_tick_to_candidate_symbols("0700.HK", contracts)[0] == "HK0700USDT"
        assert map_tick_to_candidate_symbols("700.HK", contracts)[0] == "HK0700USDT"
        assert map_tick_to_candidate_symbols("005930.KS", contracts)[0] == "SAMSUNGUSDT"
        assert map_tick_to_candidate_symbols("000660.KS", contracts)[0] == "SKHYNIXUSDT"

    def test_falls_back_to_1000_prefix(self):
        contracts = filter_perpetual_contracts(DEFAULT_CONTRACTS)
        mapped = map_tick_to_candidate_symbols("PEPE", contracts)
        assert mapped[0] == "1000PEPEUSDT"

    def test_hk_falls_back_to_name_contract(self):
        payload = _exchange_info(
            _contract("TENCENTUSDT", "TENCENT", "TRADIFI_PERPETUAL", "HK_EQUITY")
        )
        contracts = filter_perpetual_contracts(payload)
        mapped = map_tick_to_candidate_symbols("0700.HK", contracts)
        assert mapped[0] == "TENCENTUSDT"

    def test_unlisted_tick_keeps_attempted_symbols(self):
        contracts = filter_perpetual_contracts(DEFAULT_CONTRACTS)
        mapped = map_tick_to_candidate_symbols("NOPE", contracts)
        assert mapped == ["NOPEUSDT", "1000NOPEUSDT"]


class TestKlineParsingAndReturns:
    def test_parse_klines_uses_hour_close(self):
        open_time = datetime(2026, 12, 30, 4, 0, tzinfo=UTC)
        bars = parse_klines([_kline(open_time, 101.5)], "BTCUSDT")
        assert len(bars) == 1
        assert bars[0].close == 101.5
        assert bars[0].open_time == open_time
        assert bars[0].close_time == datetime(2026, 12, 30, 5, 0, tzinfo=UTC)

    def test_close_to_close_returns_stay_inside_binance_series(self):
        bars = parse_klines(
            [
                _kline(datetime(2026, 12, 30, 3, 0, tzinfo=UTC), 100.0),
                _kline(datetime(2026, 12, 30, 4, 0, tzinfo=UTC), 110.0),
                _kline(datetime(2026, 12, 30, 5, 0, tzinfo=UTC), 99.0),
            ],
            "NVDAUSDT",
        )
        returns = compute_close_to_close_returns(
            bars,
            "NVDA",
            datetime(2026, 12, 30, 5, 0, tzinfo=UTC),
            datetime(2026, 12, 30, 6, 0, tzinfo=UTC),
        )
        assert len(returns) == 2
        assert returns[0].previous_close == 100.0
        assert returns[0].close == 110.0
        assert returns[0].pct_change == pytest.approx(10.0)
        assert returns[1].previous_close == 110.0
        assert returns[1].pct_change == pytest.approx(-10.0)
        # A Yahoo cash close of 50 must never enter this Binance series.
        yahoo_mixed = (110.0 / 50.0 - 1.0) * 100.0
        assert returns[0].pct_change != pytest.approx(yahoo_mixed)

    def test_missing_previous_close_logs_error(self, caplog):
        bars = parse_klines(
            [_kline(datetime(2026, 12, 30, 4, 0, tzinfo=UTC), 110.0)],
            "BTCUSDT",
        )
        with caplog.at_level("ERROR"):
            returns = compute_close_to_close_returns(
                bars,
                "BTC",
                datetime(2026, 12, 30, 5, 0, tzinfo=UTC),
                datetime(2026, 12, 30, 5, 0, tzinfo=UTC),
            )
        assert returns == []
        assert "tick=BTC" in caplog.text
        assert "venue=binance" in caplog.text
        assert "missing previous close" in caplog.text

    def test_skips_return_when_previous_bar_is_not_one_hour_earlier(self, caplog):
        bars = parse_klines(
            [
                _kline(datetime(2026, 12, 30, 3, 0, tzinfo=UTC), 100.0),
                _kline(datetime(2026, 12, 30, 5, 0, tzinfo=UTC), 120.0),
                _kline(datetime(2026, 12, 30, 6, 0, tzinfo=UTC), 126.0),
            ],
            "BTCUSDT",
        )
        with caplog.at_level("ERROR"):
            returns = compute_close_to_close_returns(
                bars,
                "BTC",
                datetime(2026, 12, 30, 5, 0, tzinfo=UTC),
                datetime(2026, 12, 30, 7, 0, tzinfo=UTC),
            )
        assert len(returns) == 1
        assert returns[0].close_time == datetime(2026, 12, 30, 7, 0, tzinfo=UTC)
        assert returns[0].previous_close == 120.0
        assert returns[0].pct_change == pytest.approx(5.0)
        assert "tick=BTC" in caplog.text
        assert "venue=binance" in caplog.text
        assert "missing hourly bar" in caplog.text
        spanned = (120.0 / 100.0 - 1.0) * 100.0
        assert returns[0].pct_change != pytest.approx(spanned)


class TestSessionFill:
    def test_us_overnight_and_weekend_are_fill_hours(self):
        overnight = datetime(2026, 12, 31, 2, 0, tzinfo=UTC)  # 21:00 ET
        cash = datetime(2026, 12, 30, 15, 0, tzinfo=UTC)  # 10:00 ET
        weekend = datetime(2026, 1, 3, 15, 0, tzinfo=UTC)  # Saturday 10:00 ET
        nvda = filter_perpetual_contracts(DEFAULT_CONTRACTS)["NVDAUSDT"]
        assert is_binance_session_fill_hour("NVDA", overnight, nvda) is True
        assert is_binance_session_fill_hour("NVDA", cash, nvda) is False
        assert is_binance_session_fill_hour("NVDA", weekend, nvda) is True

    def test_hk_and_kr_off_hours_are_fill_hours(self):
        hk_lunch = datetime(2026, 12, 30, 5, 0, tzinfo=UTC)  # 13:00 HKT
        hk_cash = datetime(2026, 12, 30, 3, 0, tzinfo=UTC)  # 11:00 HKT
        hk_close = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)  # 16:00 HKT
        hk_after = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)  # 17:00 HKT
        kr_close = datetime(2026, 12, 30, 7, 0, tzinfo=UTC)  # 16:00 KST
        kr_after = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)  # 17:00 KST
        kr_cash = datetime(2026, 12, 30, 2, 0, tzinfo=UTC)  # 11:00 KST
        assert is_binance_session_fill_hour("0700.HK", hk_lunch) is True
        assert is_binance_session_fill_hour("0700.HK", hk_cash) is False
        assert is_binance_session_fill_hour("0700.HK", hk_close) is False
        assert is_binance_session_fill_hour("0700.HK", hk_after) is True
        assert is_binance_session_fill_hour("005930.KS", kr_close) is False
        assert is_binance_session_fill_hour("005930.KS", kr_after) is True
        assert is_binance_session_fill_hour("005930.KS", kr_cash) is False

    def test_crypto_uses_binance_every_hour(self):
        cash_like = datetime(2026, 12, 30, 15, 0, tzinfo=UTC)
        assert is_binance_session_fill_hour("BTC", cash_like) is True


class TestClientFetch:
    def test_fetch_uses_timeout_and_interval(self):
        session = FakeSession()
        _queue_exchange_info(session)
        start = datetime(2026, 12, 30, 4, 0, tzinfo=UTC)
        rows = [
            _kline(datetime(2026, 12, 30, 2, 0, tzinfo=UTC), 100.0),
            _kline(datetime(2026, 12, 30, 3, 0, tzinfo=UTC), 101.0),
            _kline(datetime(2026, 12, 30, 4, 0, tzinfo=UTC), 102.0),
        ]
        _queue_klines(session, rows)
        client = _client(session)
        returns = client.fetch_tick_hourly_returns(
            "BTC",
            start,
            datetime(2026, 12, 30, 5, 0, tzinfo=UTC),
            lookback_hours=2,
        )
        assert [item.symbol for item in returns] == ["BTCUSDT", "BTCUSDT"]
        kline_call = session.calls[1]
        assert kline_call["url"].endswith("/fapi/v1/klines")
        assert kline_call["timeout"] == 7.5
        assert kline_call["params"]["interval"] == "1h"
        assert kline_call["params"]["symbol"] == "BTCUSDT"
        assert returns[0].pct_change == pytest.approx(1.0)

    def test_exchange_info_failure_is_not_cached(self):
        session = FakeSession()
        session.queue(FakeResponse(status_code=451, payload={"msg": "restricted"}))
        client = _client(session, max_retries=1)
        first = client.load_exchange_info()
        assert first == {}
        assert client.exchange_info_available() is False

        _queue_exchange_info(session)
        second = client.load_exchange_info()
        assert "NVDAUSDT" in second
        assert client.exchange_info_available() is True
        assert len(session.calls) == 2

    def test_retries_then_succeeds(self):
        session = FakeSession()
        session.queue(requests.ConnectionError("connection reset"))
        _queue_exchange_info(session)
        client = _client(session)
        contracts = client.load_exchange_info()
        assert "BTCUSDT" in contracts
        assert client._test_sleeps == [1]  # type: ignore[attr-defined]
        assert session.calls[0]["timeout"] == 7.5

    def test_invalid_symbol_tries_next_candidate_and_logs(self, caplog):
        session = FakeSession()
        payload = _exchange_info(_contract("1000PEPEUSDT", "1000PEPE"))
        _queue_exchange_info(session, payload)
        _queue_klines(
            session,
            [
                _kline(datetime(2026, 12, 30, 2, 0, tzinfo=UTC), 1.0),
                _kline(datetime(2026, 12, 30, 3, 0, tzinfo=UTC), 1.1),
            ],
        )
        client = _client(session)
        returns = client.fetch_tick_hourly_returns(
            "PEPE",
            datetime(2026, 12, 30, 4, 0, tzinfo=UTC),
            datetime(2026, 12, 30, 4, 0, tzinfo=UTC),
            lookback_hours=2,
        )
        assert returns[0].symbol == "1000PEPEUSDT"
        assert session.calls[1]["params"]["symbol"] == "1000PEPEUSDT"

        fallback_session = FakeSession()
        fallback_session.queue(FakeResponse(status_code=451, payload={"msg": "no info"}))
        fallback_session.queue(
            FakeResponse(status_code=400, payload={"code": -1121, "msg": "Invalid symbol."})
        )
        _queue_klines(
            fallback_session,
            [
                _kline(datetime(2026, 12, 30, 2, 0, tzinfo=UTC), 1.0),
                _kline(datetime(2026, 12, 30, 3, 0, tzinfo=UTC), 1.1),
            ],
        )
        fallback_client = _client(fallback_session)
        fallback_returns = fallback_client.fetch_tick_hourly_returns(
            "PEPE",
            datetime(2026, 12, 30, 4, 0, tzinfo=UTC),
            datetime(2026, 12, 30, 4, 0, tzinfo=UTC),
            lookback_hours=2,
        )
        assert fallback_returns[0].symbol == "1000PEPEUSDT"
        assert fallback_session.calls[1]["params"]["symbol"] == "PEPEUSDT"
        assert fallback_session.calls[2]["params"]["symbol"] == "1000PEPEUSDT"

        miss_session = FakeSession()
        _queue_exchange_info(miss_session, _exchange_info(_contract("BTCUSDT", "BTC")))
        miss_client = _client(miss_session)
        with caplog.at_level("ERROR"):
            missed = miss_client.fetch_tick_hourly_returns(
                "HYPE",
                datetime(2026, 12, 30, 4, 0, tzinfo=UTC),
                datetime(2026, 12, 30, 5, 0, tzinfo=UTC),
            )
        assert missed == []
        assert "tick=HYPE" in caplog.text
        assert "venue=binance" in caplog.text
        assert "HYPEUSDT" in caplog.text
        assert "1000HYPEUSDT" in caplog.text

    def test_http_error_logs_tick_symbols_and_reason(self, caplog):
        session = FakeSession()
        _queue_exchange_info(session)
        session.queue(
            FakeResponse(status_code=451, payload={"msg": "restricted"}, text="restricted")
        )
        client = _client(session)
        with caplog.at_level("ERROR"):
            returns = client.fetch_tick_hourly_returns(
                "NVDA",
                datetime(2026, 12, 30, 4, 0, tzinfo=UTC),
                datetime(2026, 12, 30, 5, 0, tzinfo=UTC),
            )
        assert returns == []
        assert "tick=NVDA" in caplog.text
        assert "NVDAUSDT" in caplog.text
        assert "restricted" in caplog.text

    def test_session_fill_keeps_overnight_binance_return(self):
        session = FakeSession()
        _queue_exchange_info(session)
        rows = [
            _kline(datetime(2026, 12, 30, 23, 0, tzinfo=UTC), 200.0),  # 19:00 ET close
            _kline(datetime(2026, 12, 31, 0, 0, tzinfo=UTC), 202.0),  # 20:00 ET close
            _kline(datetime(2026, 12, 31, 1, 0, tzinfo=UTC), 198.0),  # 21:00 ET close
        ]
        _queue_klines(session, rows)
        client = _client(session)
        filled = client.fetch_session_fill_hourly_returns(
            "NVDA",
            datetime(2026, 12, 31, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 31, 2, 0, tzinfo=UTC),
            lookback_hours=2,
        )
        assert len(filled) == 1
        assert filled[0].close_time == datetime(2026, 12, 31, 2, 0, tzinfo=UTC)
        assert filled[0].previous_close == 202.0
        assert filled[0].pct_change == pytest.approx((198.0 / 202.0 - 1.0) * 100.0)

    def test_module_helpers_use_injected_client(self):
        session = FakeSession()
        _queue_exchange_info(session)
        _queue_klines(
            session,
            [
                _kline(datetime(2026, 12, 30, 2, 0, tzinfo=UTC), 10.0),
                _kline(datetime(2026, 12, 30, 3, 0, tzinfo=UTC), 11.0),
            ],
        )
        client = _client(session)
        returns = fetch_binance_hourly_returns(
            "HYPE",
            datetime(2026, 12, 30, 4, 0, tzinfo=UTC),
            datetime(2026, 12, 30, 4, 0, tzinfo=UTC),
            lookback_hours=2,
            client=client,
        )
        assert returns[0].tick == "HYPE"
        fill_session = FakeSession()
        _queue_exchange_info(fill_session)
        _queue_klines(
            fill_session,
            [
                _kline(datetime(2026, 12, 30, 2, 0, tzinfo=UTC), 10.0),
                _kline(datetime(2026, 12, 30, 3, 0, tzinfo=UTC), 11.0),
            ],
        )
        filled = fetch_binance_session_fill_returns(
            "BTC",
            datetime(2026, 12, 30, 4, 0, tzinfo=UTC),
            datetime(2026, 12, 30, 4, 0, tzinfo=UTC),
            lookback_hours=2,
            client=_client(fill_session),
        )
        assert len(filled) == 1


def test_client_sets_user_agent():
    session = FakeSession()
    BinancePerpHourlyClient(session=session)
    assert session.headers["User-Agent"] == "crypto-news-analyzer/1.0"
