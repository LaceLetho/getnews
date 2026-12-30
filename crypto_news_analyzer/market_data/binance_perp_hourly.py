"""
Binance USD-M perpetual 1h kline client.

Fetches public ``GET /fapi/v1/klines`` bars, maps news ticks onto USDT
perpetual contracts, and computes close-to-close returns inside the Binance
series. Stock ticks can also request overnight and off-hours session fill.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import requests  # type: ignore[import-untyped]

logger = logging.getLogger(__name__)

BINANCE_FAPI_BASE_URL = "https://fapi.binance.com"
KLINES_PATH = "/fapi/v1/klines"
EXCHANGE_INFO_PATH = "/fapi/v1/exchangeInfo"
KLINE_INTERVAL = "1h"
KLINE_LIMIT = 1500
ALLOWED_CONTRACT_TYPES = frozenset({"PERPETUAL", "TRADIFI_PERPETUAL"})
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_LOOKBACK_HOURS = 72
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
VENUE = "binance"

US_TZ = ZoneInfo("America/New_York")
HK_TZ = ZoneInfo("Asia/Hong_Kong")
KR_TZ = ZoneInfo("Asia/Seoul")

# HK name contracts used when the quanto HK{code}USDT listing is absent.
HK_NAME_ALIASES = {
    "0700": "TENCENTUSDT",
}

# KR cash codes do not match Binance name contracts.
KR_NAME_ALIASES = {
    "005930.KS": "SAMSUNGUSDT",
    "000660.KS": "SKHYNIXUSDT",
}

SleepFn = Callable[[float], None]


@dataclass(frozen=True)
class BinanceContract:
    """Filtered USD-M perpetual contract from exchangeInfo."""

    symbol: str
    base_asset: str
    quote_asset: str
    contract_type: str
    status: str
    underlying_type: str
    underlying_sub_type: Tuple[str, ...]


@dataclass(frozen=True)
class BinanceHourlyBar:
    """One Binance 1h kline. ``close_time`` is the UTC hour close."""

    symbol: str
    open_time: datetime
    close_time: datetime
    close: float


@dataclass(frozen=True)
class BinanceHourlyReturn:
    """Close-to-close hourly return computed only from Binance bars."""

    tick: str
    symbol: str
    venue: str
    close_time: datetime
    close: float
    previous_close: float
    pct_change: float


class BinanceRequestError(Exception):
    """Raised when a Binance public request fails after retries."""

    def __init__(self, reason: str, status_code: Optional[int] = None):
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _ms_to_utc(timestamp_ms: int) -> datetime:
    return datetime.fromtimestamp(timestamp_ms / 1000.0, tz=timezone.utc)


def _to_millis(value: datetime) -> int:
    return int(_ensure_utc(value).timestamp() * 1000)


def _hour_close_from_open(open_time: datetime) -> datetime:
    return open_time + timedelta(hours=1)


def _dedupe_preserve_order(values: Iterable[str]) -> List[str]:
    seen = set()
    ordered: List[str] = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            ordered.append(value)
    return ordered


def _normalize_tick(tick: str) -> str:
    return tick.strip().upper()


def _crypto_base_asset(tick: str) -> str:
    base = _normalize_tick(tick)
    if base.endswith("-USDT"):
        base = base[: -len("-USDT")]
    elif base.endswith("USDT") and len(base) > 4:
        base = base[: -len("USDT")]
    elif base.endswith("-USD"):
        base = base[: -len("-USD")]
    return base


def _hk_code(tick: str) -> Optional[str]:
    normalized = _normalize_tick(tick)
    if not normalized.endswith(".HK"):
        return None
    code = normalized[: -len(".HK")]
    if code.isdigit():
        return code.zfill(4)
    return code


def _kr_alias_key(tick: str) -> Optional[str]:
    normalized = _normalize_tick(tick)
    if normalized.endswith(".KS") or normalized.endswith(".KQ"):
        return normalized[:-3] + ".KS"
    return None


def classify_tick_market(tick: str, contract: Optional[BinanceContract] = None) -> str:
    """Classify a tick as crypto, us, hk, or kr.

    Args:
        tick: Original news tick.
        contract: Resolved Binance contract, if known.

    Returns:
        Market label used for session fill.
    """
    normalized = _normalize_tick(tick)
    if normalized.endswith(".HK"):
        return "hk"
    if normalized.endswith(".KS") or normalized.endswith(".KQ"):
        return "kr"
    if contract is not None:
        underlying = (contract.underlying_type or "").upper()
        if underlying == "HK_EQUITY":
            return "hk"
        if underlying == "KR_EQUITY":
            return "kr"
        if underlying in {"EQUITY", "PREMARKET"}:
            return "us"
        if contract.contract_type == "TRADIFI_PERPETUAL" and underlying not in {
            "COMMODITY",
            "FX",
            "INDEX",
        }:
            return "us"
        return "crypto"
    # Bare ticks stay crypto until exchangeInfo marks them as TradFi equity.
    return "crypto"


def is_binance_session_fill_hour(
    tick: str,
    close_time: datetime,
    contract: Optional[BinanceContract] = None,
) -> bool:
    """Return True when this hour should be filled from Binance.

    Crypto uses Binance for every hour. US stocks use Binance overnight
    (20:00-04:00 ET) and on weekends. HK and KR stocks use Binance outside
    the cash session, including lunch, after close, and weekends. Close
    times are clock hours: HK cash rows run 10:00-12:00 and 14:00-16:00
    HKT, and KR cash rows run 10:00-16:00 KST so the 15:30 close stays on
    the 16:00 row.

    Args:
        tick: Original news tick.
        close_time: Hour close timestamp.
        contract: Resolved Binance contract, if known.

    Returns:
        Whether Binance should supply this hour.
    """
    close_utc = _ensure_utc(close_time)
    market = classify_tick_market(tick, contract)
    if market == "crypto":
        return True
    if market == "us":
        local = close_utc.astimezone(US_TZ)
        if local.weekday() >= 5:
            return True
        minutes = local.hour * 60 + local.minute
        return minutes <= 4 * 60 or minutes > 20 * 60
    if market == "hk":
        local = close_utc.astimezone(HK_TZ)
        if local.weekday() >= 5:
            return True
        minutes = local.hour * 60 + local.minute
        morning_cash = 9 * 60 + 30 < minutes <= 12 * 60
        afternoon_cash = 13 * 60 < minutes <= 16 * 60
        return not (morning_cash or afternoon_cash)
    if market == "kr":
        local = close_utc.astimezone(KR_TZ)
        if local.weekday() >= 5:
            return True
        minutes = local.hour * 60 + local.minute
        cash = 9 * 60 < minutes <= 16 * 60
        return not cash
    return True


def filter_perpetual_contracts(payload: Dict[str, Any]) -> Dict[str, BinanceContract]:
    """Keep USDT ``PERPETUAL`` and ``TRADIFI_PERPETUAL`` contracts.

    Args:
        payload: Raw ``/fapi/v1/exchangeInfo`` JSON.

    Returns:
        Mapping of symbol to contract metadata.
    """
    contracts: Dict[str, BinanceContract] = {}
    for item in payload.get("symbols") or []:
        if not isinstance(item, dict):
            continue
        contract_type = str(item.get("contractType") or "")
        quote_asset = str(item.get("quoteAsset") or "")
        status = str(item.get("status") or "")
        symbol = str(item.get("symbol") or "").upper()
        if contract_type not in ALLOWED_CONTRACT_TYPES:
            continue
        if quote_asset != "USDT" or not symbol:
            continue
        if status and status != "TRADING":
            continue
        subtype_raw = item.get("underlyingSubType") or []
        if isinstance(subtype_raw, str):
            subtypes: Tuple[str, ...] = (subtype_raw,)
        else:
            subtypes = tuple(str(part) for part in subtype_raw)
        contracts[symbol] = BinanceContract(
            symbol=symbol,
            base_asset=str(item.get("baseAsset") or "").upper(),
            quote_asset=quote_asset,
            contract_type=contract_type,
            status=status or "TRADING",
            underlying_type=str(item.get("underlyingType") or "").upper(),
            underlying_sub_type=subtypes,
        )
    return contracts


def map_tick_to_candidate_symbols(
    tick: str, contracts: Optional[Dict[str, BinanceContract]] = None
) -> List[str]:
    """Map a news tick onto candidate Binance USDT perpetual symbols.

    Args:
        tick: Original news tick such as ``BTC``, ``NVDA``, ``0700.HK``.
        contracts: Optional filtered exchangeInfo index.

    Returns:
        Candidate symbols in preference order.
    """
    normalized = _normalize_tick(tick)
    candidates: List[str] = []

    hk_code = _hk_code(normalized)
    kr_key = _kr_alias_key(normalized)
    if hk_code:
        candidates.append(f"HK{hk_code}USDT")
        alias = HK_NAME_ALIASES.get(hk_code)
        if alias:
            candidates.append(alias)
        if contracts:
            candidates.extend(_match_contracts_by_base(contracts, f"HK{hk_code}", "HK_EQUITY"))
            if alias:
                candidates.extend(_match_contracts_by_symbol_or_base(contracts, alias))
    elif kr_key:
        if contracts:
            candidates.extend(_match_kr_contracts(normalized, kr_key, contracts))
        alias = KR_NAME_ALIASES.get(kr_key)
        if alias:
            candidates.append(alias)
        candidates.append(f"{kr_key[:-3]}USDT")
    else:
        base = _crypto_base_asset(normalized)
        candidates.append(f"{base}USDT")
        if not base.startswith("1000"):
            candidates.append(f"1000{base}USDT")
        if contracts:
            candidates.extend(_match_contracts_by_symbol_or_base(contracts, f"{base}USDT"))
            candidates.extend(_match_contracts_by_base(contracts, base, None))

    ordered = _dedupe_preserve_order(candidates)
    if contracts is None:
        return ordered
    listed = [symbol for symbol in ordered if symbol in contracts]
    return listed or ordered


def _match_contracts_by_base(
    contracts: Dict[str, BinanceContract],
    base_asset: str,
    underlying_type: Optional[str],
) -> List[str]:
    matches: List[str] = []
    wanted = base_asset.upper()
    for contract in contracts.values():
        if contract.base_asset != wanted:
            continue
        if underlying_type and contract.underlying_type != underlying_type:
            continue
        matches.append(contract.symbol)
    return matches


def _match_contracts_by_symbol_or_base(
    contracts: Dict[str, BinanceContract], symbol_or_base: str
) -> List[str]:
    wanted = symbol_or_base.upper()
    matches: List[str] = []
    if wanted in contracts:
        matches.append(wanted)
    base = wanted[:-4] if wanted.endswith("USDT") else wanted
    matches.extend(_match_contracts_by_base(contracts, base, None))
    return matches


def _match_kr_contracts(tick: str, kr_key: str, contracts: Dict[str, BinanceContract]) -> List[str]:
    matches: List[str] = []
    code = kr_key[:-3]
    for contract in contracts.values():
        if contract.underlying_type != "KR_EQUITY":
            continue
        haystacks = (
            contract.symbol,
            contract.base_asset,
            *contract.underlying_sub_type,
        )
        if any(code in part or tick in part or kr_key in part for part in haystacks):
            matches.append(contract.symbol)
    alias = KR_NAME_ALIASES.get(kr_key)
    if alias and alias in contracts:
        matches.append(alias)
    return matches


def parse_klines(payload: Any, symbol: str) -> List[BinanceHourlyBar]:
    """Parse a Binance kline payload into hourly bars.

    Args:
        payload: JSON array returned by ``/fapi/v1/klines``.
        symbol: Contract symbol.

    Returns:
        Bars sorted by close time.

    Raises:
        ValueError: If the payload is not a kline array.
    """
    if not isinstance(payload, list):
        raise ValueError("kline payload is not a list")
    bars: List[BinanceHourlyBar] = []
    for row in payload:
        if not isinstance(row, (list, tuple)) or len(row) < 7:
            raise ValueError("kline row is incomplete")
        open_time = _ms_to_utc(int(row[0]))
        close_price = float(row[4])
        close_time = _hour_close_from_open(open_time)
        bars.append(
            BinanceHourlyBar(
                symbol=symbol,
                open_time=open_time,
                close_time=close_time,
                close=close_price,
            )
        )
    bars.sort(key=lambda bar: bar.close_time)
    return bars


def compute_close_to_close_returns(
    bars: Sequence[BinanceHourlyBar],
    tick: str,
    window_start: datetime,
    window_end: datetime,
) -> List[BinanceHourlyReturn]:
    """Compute close-to-close returns using only neighboring Binance bars.

    The first in-window hour uses the previous Binance close, including a
    lookback bar that may fall outside ``window_start``. A return is computed
    only when that previous bar closed exactly one hour earlier. Hours without
    a consecutive previous Binance close are skipped.

    Args:
        bars: Binance hourly bars for one contract.
        tick: Original news tick.
        window_start: Inclusive window start.
        window_end: Inclusive window end.

    Returns:
        In-window hourly returns.
    """
    start = _ensure_utc(window_start)
    end = _ensure_utc(window_end)
    ordered = sorted(bars, key=lambda bar: bar.close_time)
    results: List[BinanceHourlyReturn] = []
    for index, bar in enumerate(ordered):
        if bar.close_time < start or bar.close_time > end:
            continue
        if index == 0:
            _log_fetch_failure(tick, [bar.symbol], "missing previous close")
            continue
        previous = ordered[index - 1]
        if bar.close_time - previous.close_time != timedelta(hours=1):
            _log_fetch_failure(tick, [bar.symbol], "missing hourly bar")
            continue
        if previous.close == 0:
            _log_fetch_failure(tick, [bar.symbol], "previous close is zero")
            continue
        pct_change = (bar.close / previous.close - 1.0) * 100.0
        results.append(
            BinanceHourlyReturn(
                tick=tick,
                symbol=bar.symbol,
                venue=VENUE,
                close_time=bar.close_time,
                close=bar.close,
                previous_close=previous.close,
                pct_change=pct_change,
            )
        )
    return results


def _log_fetch_failure(tick: str, symbols: Sequence[str], reason: str) -> None:
    symbol_text = ",".join(symbols) if symbols else "-"
    logger.error(
        "小时行情获取失败: tick=%s venue=%s symbols=%s reason=%s",
        tick,
        VENUE,
        symbol_text,
        reason,
    )


class BinancePerpHourlyClient:
    """Public Binance USD-M client for 1h perpetual klines."""

    def __init__(
        self,
        session: Optional[Any] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        base_url: str = BINANCE_FAPI_BASE_URL,
        sleep_fn: Optional[SleepFn] = None,
    ):
        """Initialize the client.

        Args:
            session: Optional ``requests`` session for tests.
            timeout: Per-request timeout in seconds.
            max_retries: Attempts per request, including the first try.
            base_url: Binance USD-M REST base URL.
            sleep_fn: Sleep callback used between retries.
        """
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "crypto-news-analyzer/1.0",
                "Accept": "application/json",
            }
        )
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        self.base_url = base_url.rstrip("/")
        self.sleep_fn = sleep_fn or time.sleep
        self._contracts: Optional[Dict[str, BinanceContract]] = None

    def load_exchange_info(self, force: bool = False) -> Dict[str, BinanceContract]:
        """Fetch and cache filtered perpetual contracts.

        Args:
            force: Reload even if a cache is present.

        Returns:
            Filtered contract index. Empty if the request fails.
            Failures are not cached, so a later call can retry.
        """
        if self._contracts is not None and not force:
            return self._contracts
        try:
            payload = self._request_json(EXCHANGE_INFO_PATH)
            if not isinstance(payload, dict):
                raise BinanceRequestError("exchangeInfo payload is not an object")
            self._contracts = filter_perpetual_contracts(payload)
            return self._contracts
        except (BinanceRequestError, ValueError, TypeError) as exc:
            logger.error(
                "小时行情获取失败: tick=%s venue=%s symbols=%s reason=%s",
                "-",
                VENUE,
                "exchangeInfo",
                str(exc),
            )
            return {}

    def exchange_info_available(self) -> bool:
        """Return True after a successful exchangeInfo load."""
        return self._contracts is not None

    def candidate_symbols(self, tick: str) -> List[str]:
        """Return candidate contracts for ``tick`` using cached exchangeInfo."""
        contracts = self._contracts
        return map_tick_to_candidate_symbols(tick, contracts)

    def resolve_symbol(self, tick: str) -> Optional[str]:
        """Resolve ``tick`` to the preferred listed perpetual symbol."""
        contracts = self.load_exchange_info()
        candidates = map_tick_to_candidate_symbols(tick, contracts or None)
        if contracts:
            for symbol in candidates:
                if symbol in contracts:
                    return symbol
            return None
        return candidates[0] if candidates else None

    def fetch_hourly_klines(
        self, symbol: str, start: datetime, end: datetime
    ) -> List[BinanceHourlyBar]:
        """Fetch 1h klines for ``symbol`` covering ``[start, end]``.

        Args:
            symbol: Binance contract symbol.
            start: Inclusive start time.
            end: Inclusive end time.

        Returns:
            Closed hourly bars.

        Raises:
            BinanceRequestError: If the request fails after retries.
        """
        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)
        cursor = start_utc
        bars: List[BinanceHourlyBar] = []
        seen_opens = set()
        while cursor <= end_utc:
            params = {
                "symbol": symbol,
                "interval": KLINE_INTERVAL,
                "startTime": _to_millis(cursor),
                "endTime": _to_millis(end_utc),
                "limit": KLINE_LIMIT,
            }
            payload = self._request_json(KLINES_PATH, params=params)
            page = parse_klines(payload, symbol)
            if not page:
                break
            for bar in page:
                if bar.open_time in seen_opens:
                    continue
                seen_opens.add(bar.open_time)
                if bar.close_time <= end_utc:
                    bars.append(bar)
            last_open = page[-1].open_time
            next_cursor = last_open + timedelta(hours=1)
            if next_cursor <= cursor:
                break
            cursor = next_cursor
            if len(page) < KLINE_LIMIT:
                break
        bars.sort(key=lambda bar: bar.close_time)
        return bars

    def fetch_tick_hourly_returns(
        self,
        tick: str,
        start: datetime,
        end: datetime,
        lookback_hours: int = DEFAULT_LOOKBACK_HOURS,
    ) -> List[BinanceHourlyReturn]:
        """Fetch Binance hourly returns for one tick.

        Args:
            tick: Original news tick.
            start: Inclusive window start.
            end: Inclusive window end.
            lookback_hours: Extra hours fetched so the first return has a
                previous Binance close.

        Returns:
            In-window returns. Empty on miss or error.
        """
        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)
        contracts = self.load_exchange_info()
        candidates = map_tick_to_candidate_symbols(tick, contracts or None)
        if not candidates:
            _log_fetch_failure(tick, [], "no candidate symbols")
            return []

        if contracts:
            attempt_symbols = [symbol for symbol in candidates if symbol in contracts]
            if not attempt_symbols:
                _log_fetch_failure(tick, candidates, "invalid symbol")
                return []
        else:
            attempt_symbols = candidates
        last_reason = "invalid symbol"
        fetch_start = start_utc - timedelta(hours=max(1, lookback_hours))

        for symbol in attempt_symbols:
            try:
                bars = self.fetch_hourly_klines(symbol, fetch_start, end_utc)
            except BinanceRequestError as exc:
                last_reason = exc.reason
                if exc.status_code == 400:
                    continue
                _log_fetch_failure(tick, candidates, last_reason)
                return []
            except (ValueError, TypeError) as exc:
                last_reason = str(exc)
                _log_fetch_failure(tick, candidates, last_reason)
                return []
            if not bars:
                last_reason = "empty klines"
                continue
            returns = compute_close_to_close_returns(bars, tick, start_utc, end_utc)
            if not returns:
                last_reason = "missing previous close"
                _log_fetch_failure(tick, candidates, last_reason)
                return []
            return returns

        _log_fetch_failure(tick, candidates, last_reason)
        return []

    def fetch_session_fill_hourly_returns(
        self,
        tick: str,
        start: datetime,
        end: datetime,
        lookback_hours: int = DEFAULT_LOOKBACK_HOURS,
    ) -> List[BinanceHourlyReturn]:
        """Return Binance hourly returns for overnight and off-hours.

        Returns stay inside the Binance series: each fill hour uses the
        previous Binance close, including a cash-session lookback bar.

        Args:
            tick: Original news tick.
            start: Inclusive window start.
            end: Inclusive window end.
            lookback_hours: Extra Binance hours fetched before ``start``.

        Returns:
            Fill-hour returns for stocks, or all hours for crypto.
        """
        returns = self.fetch_tick_hourly_returns(tick, start, end, lookback_hours=lookback_hours)
        if not returns:
            return []
        contract = None
        if self._contracts:
            contract = self._contracts.get(returns[0].symbol)
        return [
            item
            for item in returns
            if is_binance_session_fill_hour(tick, item.close_time, contract)
        ]

    def _request_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        url = f"{self.base_url}{path}"
        last_error = "request failed"
        last_status: Optional[int] = None
        for attempt in range(self.max_retries):
            try:
                response = self.session.get(url, params=params, timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = str(exc) or exc.__class__.__name__
                last_status = None
                if attempt + 1 >= self.max_retries:
                    break
                self.sleep_fn(2**attempt)
                continue

            last_status = response.status_code
            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError as exc:
                    raise BinanceRequestError("invalid JSON response") from exc

            reason = _response_reason(response)
            last_error = reason
            if response.status_code == 400:
                raise BinanceRequestError(reason, status_code=400)
            if (
                response.status_code not in RETRYABLE_STATUS_CODES
                or attempt + 1 >= self.max_retries
            ):
                raise BinanceRequestError(reason, status_code=response.status_code)
            self.sleep_fn(2**attempt)

        raise BinanceRequestError(last_error, status_code=last_status)


def _response_reason(response: Any) -> str:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        message = payload.get("msg") or payload.get("message")
        if message:
            return str(message)
    text = (response.text or "").strip()
    if text:
        return f"HTTP {response.status_code}: {text[:200]}"
    return f"HTTP {response.status_code}"


_DEFAULT_CLIENT: Optional[BinancePerpHourlyClient] = None


def get_default_client() -> BinancePerpHourlyClient:
    """Return a process-wide client for pipeline callers."""
    global _DEFAULT_CLIENT
    if _DEFAULT_CLIENT is None:
        _DEFAULT_CLIENT = BinancePerpHourlyClient()
    return _DEFAULT_CLIENT


def resolve_binance_symbol(
    tick: str, client: Optional[BinancePerpHourlyClient] = None
) -> Optional[str]:
    """Resolve a news tick to a Binance USDT perpetual symbol."""
    return (client or get_default_client()).resolve_symbol(tick)


def fetch_binance_hourly_returns(
    tick: str,
    start: datetime,
    end: datetime,
    lookback_hours: int = DEFAULT_LOOKBACK_HOURS,
    client: Optional[BinancePerpHourlyClient] = None,
) -> List[BinanceHourlyReturn]:
    """Fetch close-to-close Binance hourly returns for one tick."""
    return (client or get_default_client()).fetch_tick_hourly_returns(
        tick, start, end, lookback_hours=lookback_hours
    )


def fetch_binance_session_fill_returns(
    tick: str,
    start: datetime,
    end: datetime,
    lookback_hours: int = DEFAULT_LOOKBACK_HOURS,
    client: Optional[BinancePerpHourlyClient] = None,
) -> List[BinanceHourlyReturn]:
    """Fetch Binance returns for overnight and off-hours session fill."""
    return (client or get_default_client()).fetch_session_fill_hourly_returns(
        tick, start, end, lookback_hours=lookback_hours
    )
