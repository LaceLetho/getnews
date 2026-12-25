"""Optional Nasdaq unofficial JSON check for EPS and revenue consensus.

Nasdaq is never the snapshot source of truth. A failed or mismatched check
is logged and ignored so yfinance remains the stored consensus.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional

import httpx

logger = logging.getLogger(__name__)

NASDAQ_FORECAST_URL = "https://api.nasdaq.com/api/analyst/{ticker}/earnings-forecast"
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; crypto-news-analyzer/consensus-check)"
DEFAULT_MISMATCH_PCT = 5.0


@dataclass
class NasdaqCheckResult:
    """Result of comparing yfinance consensus with Nasdaq unofficial JSON."""

    ticker: str
    status: str
    nasdaq_eps: Optional[float] = None
    nasdaq_revenue: Optional[float] = None
    yfinance_eps: Optional[float] = None
    yfinance_revenue: Optional[float] = None
    mismatch: bool = False
    error_message: Optional[str] = None


class NasdaqConsensusChecker:
    """Fetch Nasdaq forecast JSON and compare it with a yfinance snapshot."""

    def __init__(
        self,
        *,
        transport: Optional[httpx.BaseTransport] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        user_agent: str = DEFAULT_USER_AGENT,
        mismatch_pct: float = DEFAULT_MISMATCH_PCT,
    ):
        self._transport = transport
        self._timeout = timeout
        self._user_agent = user_agent
        self._mismatch_pct = mismatch_pct

    def check(
        self,
        ticker: str,
        *,
        yfinance_eps: Optional[float],
        yfinance_revenue: Optional[float] = None,
    ) -> NasdaqCheckResult:
        """Compare yfinance EPS/revenue with Nasdaq. Failures do not raise."""
        symbol = str(ticker).upper()
        try:
            payload = self._get_json(NASDAQ_FORECAST_URL.format(ticker=symbol.lower()))
        except Exception as exc:
            logger.info("Nasdaq consensus check skipped ticker=%s: %s", symbol, exc)
            return NasdaqCheckResult(
                ticker=symbol,
                status="failed",
                yfinance_eps=yfinance_eps,
                yfinance_revenue=yfinance_revenue,
                error_message=str(exc),
            )

        nasdaq_eps = _first_forecast_eps(payload)
        nasdaq_revenue = _first_forecast_revenue(payload)
        mismatch = _is_mismatch(yfinance_eps, nasdaq_eps, self._mismatch_pct) or _is_mismatch(
            yfinance_revenue,
            nasdaq_revenue,
            self._mismatch_pct,
        )
        if mismatch:
            logger.warning(
                "Nasdaq consensus check mismatch ticker=%s yfinance_eps=%s nasdaq_eps=%s "
                "yfinance_revenue=%s nasdaq_revenue=%s",
                symbol,
                yfinance_eps,
                nasdaq_eps,
                yfinance_revenue,
                nasdaq_revenue,
            )
        return NasdaqCheckResult(
            ticker=symbol,
            status="ok",
            nasdaq_eps=nasdaq_eps,
            nasdaq_revenue=nasdaq_revenue,
            yfinance_eps=yfinance_eps,
            yfinance_revenue=yfinance_revenue,
            mismatch=mismatch,
        )

    def _get_json(self, url: str) -> Dict[str, Any]:
        headers = {
            "User-Agent": self._user_agent,
            "Accept": "application/json",
        }
        with httpx.Client(
            timeout=self._timeout,
            transport=self._transport,
            headers=headers,
        ) as client:
            response = client.get(url)
        if response.status_code >= 400:
            raise RuntimeError(f"Nasdaq HTTP {response.status_code} for {url}")
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("Nasdaq response was not a JSON object")
        return payload


def _first_forecast_eps(payload: Dict[str, Any]) -> Optional[float]:
    data = payload.get("data") or {}
    quarterly = data.get("quarterlyForecast") or {}
    rows = quarterly.get("rows") or []
    if not rows:
        yearly = data.get("yearlyForecast") or {}
        rows = yearly.get("rows") or []
    if not rows:
        return None
    return _as_float(rows[0].get("consensusEPSForecast"))


def _first_forecast_revenue(payload: Dict[str, Any]) -> Optional[float]:
    data = payload.get("data") or {}
    for key in ("quarterlyForecast", "yearlyForecast"):
        rows = (data.get(key) or {}).get("rows") or []
        if not rows:
            continue
        row = rows[0]
        for field in ("consensusRevenueForecast", "revenueForecast", "consensusRevenue"):
            value = _as_float(row.get(field))
            if value is not None:
                return value
    return None


def _is_mismatch(
    left: Optional[float],
    right: Optional[float],
    threshold_pct: float,
) -> bool:
    if left is None or right is None:
        return False
    if left == 0 and right == 0:
        return False
    baseline = abs(left) if left != 0 else abs(right)
    if baseline == 0:
        return False
    return abs(left - right) / baseline * 100.0 >= threshold_pct


def _as_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        value = value.replace("$", "").replace(",", "").strip()
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
