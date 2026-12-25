"""Extract 8-K / 6-K earnings-release metrics from exhibit tables."""

from __future__ import annotations

import logging
import re
from datetime import date
from typing import Any, Dict, List, Optional

from edgar.attachments import Attachment
from edgar.earnings import EarningsRelease

from .sections import html_to_text, looks_like_earnings_release

logger = logging.getLogger(__name__)

ADJUSTED_EPS_PATTERN = re.compile(
    r"(?:non[-\s]?gaap|adjusted)\s+(?:diluted\s+)?(?:earnings per share|eps)"
    r"[^\d\-]{0,40}(-?\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
GAAP_EPS_PATTERN = re.compile(
    r"(?:gaap\s+)?diluted\s+(?:earnings per share|eps)[^\d\-]{0,40}(-?\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
PERIOD_ENDED_PATTERN = re.compile(
    r"(?:(?:three|six|nine|twelve|\d+)\s+months|(?:\d+)\s+weeks|"
    r"quarters?|(?:fiscal\s+)?years?|quarter|period)\s+ended\s+"
    r"([A-Za-z]+\.?\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})",
    re.IGNORECASE,
)
ISO_DATE_PATTERN = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
SLASH_DATE_PATTERN = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
MONTH_DATE_PATTERN = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|"
    r"October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|"
    r"Oct|Nov|Dec)\.?\s+(\d{1,2}),?\s+(\d{4})\b",
    re.IGNORECASE,
)
CURRENCY_WORD_PATTERN = re.compile(
    r"\b(USD|EUR|GBP|JPY|CNY|CNH|HKD|TWD|KRW|CHF|CAD|AUD|NZD|SEK|NOK|DKK|"
    r"SGD|INR|BRL|MXN|ZAR|U\.S\.\s*dollars?|US\s+dollars?|euros?|pounds?|"
    r"yen|renminbi|yuan)\b",
    re.IGNORECASE,
)
CURRENCY_WORDS = {
    "usd": "USD",
    "u.s. dollar": "USD",
    "u.s. dollars": "USD",
    "us dollar": "USD",
    "us dollars": "USD",
    "eur": "EUR",
    "euro": "EUR",
    "euros": "EUR",
    "gbp": "GBP",
    "pound": "GBP",
    "pounds": "GBP",
    "jpy": "JPY",
    "yen": "JPY",
    "cny": "CNY",
    "cnh": "CNY",
    "renminbi": "CNY",
    "yuan": "CNY",
    "hkd": "HKD",
    "twd": "TWD",
    "krw": "KRW",
    "chf": "CHF",
    "cad": "CAD",
    "aud": "AUD",
    "nzd": "NZD",
    "sek": "SEK",
    "nok": "NOK",
    "dkk": "DKK",
    "sgd": "SGD",
    "inr": "INR",
    "brl": "BRL",
    "mxn": "MXN",
    "zar": "ZAR",
}
CURRENCY_SYMBOLS = (("€", "EUR"), ("£", "GBP"), ("¥", "JPY"), ("$", "USD"))
MONTH_NUMBERS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def filing_has_item_202(items: Any, html: str = "") -> bool:
    """Return True when submissions items or body text disclose Item 2.02."""
    for item in items or []:
        normalized = str(item).lower().replace("item", "").strip()
        if normalized in {"2.02", "2.02"} or normalized.startswith("2.02"):
            return True
    return (
        "item 2.02" in html.lower()
        or "results of operations and financial condition" in html.lower()
    )


def extract_earnings_metrics(exhibit_html: str) -> List[Dict[str, Any]]:
    """Parse exhibit tables for total revenue, GAAP EPS, and adjusted EPS."""
    metrics: List[Dict[str, Any]] = []
    attachment = Attachment(
        sequence_number="2",
        description="EX-99.1 Earnings Release",
        document="ex991.htm",
        ixbrl=False,
        path="/test/ex991.htm",
        document_type="EX-99.1",
        size=len(exhibit_html),
    )
    attachment.content = exhibit_html
    release = EarningsRelease(attachment)
    key_metrics = {}
    try:
        key_metrics = release.get_key_metrics(quarterly=True) or {}
    except Exception:
        logger.debug("EarningsRelease key metrics failed", exc_info=True)

    revenue = key_metrics.get("revenue")
    gaap_eps = key_metrics.get("eps_diluted")
    text = html_to_text(exhibit_html)
    if revenue is None:
        revenue = _first_table_revenue(release)
    if gaap_eps is None:
        gaap_eps = _match_float(GAAP_EPS_PATTERN, text)
    adjusted_eps = _adjusted_eps_from_release(release, text)
    period_end = _financial_period_end(key_metrics.get("period"), text)
    currency = _exhibit_currency(text)
    revenue_unit = currency
    eps_unit = f"{currency}/share" if currency else None

    if revenue is not None:
        metrics.append(
            _metric("revenue", float(revenue), revenue_unit, "gaap", period_end),
        )
    if gaap_eps is not None:
        metrics.append(
            _metric("eps_diluted", float(gaap_eps), eps_unit, "gaap", period_end),
        )
    if adjusted_eps is not None:
        metrics.append(
            _metric("eps_adjusted", float(adjusted_eps), eps_unit, "non_gaap", period_end),
        )
    return metrics


def exhibit_is_earnings_release(exhibit_html: str) -> bool:
    """Return True when exhibit text looks like an earnings release."""
    return looks_like_earnings_release(html_to_text(exhibit_html) or exhibit_html)


def _adjusted_eps_from_release(release: EarningsRelease, text: str) -> Optional[float]:
    table = getattr(release, "eps_reconciliation", None)
    if table is not None:
        frame = getattr(table, "dataframe", None)
        if frame is not None:
            for label in frame.index:
                lowered = str(label).lower()
                if "adjusted" in lowered or "non-gaap" in lowered or "non gaap" in lowered:
                    for value in frame.loc[label].tolist():
                        number = _as_float(value)
                        if number is not None:
                            return number
    return _match_float(ADJUSTED_EPS_PATTERN, text)


def _first_table_revenue(release: EarningsRelease) -> Optional[float]:
    income = getattr(release, "income_statement", None)
    if income is None:
        return None
    frame = getattr(income, "scaled_dataframe", None)
    if frame is None:
        frame = getattr(income, "dataframe", None)
    if frame is None:
        return None
    for label in frame.index:
        if "revenue" in str(label).lower() or "net sales" in str(label).lower():
            for value in frame.loc[label].tolist():
                number = _as_float(value)
                if number is not None:
                    scale = getattr(getattr(income, "scale", None), "value", 1) or 1
                    if getattr(income, "scaled_dataframe", None) is frame:
                        return number
                    return number * float(scale)
    return None


def _financial_period_end(period_header: Any, text: str) -> Optional[date]:
    """Return the exhibit financial period end, or None when it cannot be read."""
    for candidate in (period_header, text):
        parsed = _parse_period_end(candidate)
        if parsed is not None:
            return parsed
    return None


def _parse_period_end(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    text = str(value)
    match = PERIOD_ENDED_PATTERN.search(text)
    if match:
        return _parse_date_text(match.group(1))
    return None


def _parse_date_text(value: str) -> Optional[date]:
    text = value.strip()
    iso = ISO_DATE_PATTERN.search(text)
    if iso:
        try:
            return date.fromisoformat(iso.group(1))
        except ValueError:
            return None
    slash = SLASH_DATE_PATTERN.search(text)
    if slash:
        try:
            return date(int(slash.group(3)), int(slash.group(1)), int(slash.group(2)))
        except ValueError:
            return None
    month = MONTH_DATE_PATTERN.search(text)
    if month:
        month_num = MONTH_NUMBERS.get(month.group(1).lower().rstrip("."))
        if month_num is None:
            return None
        try:
            return date(int(month.group(3)), month_num, int(month.group(2)))
        except ValueError:
            return None
    return None


def _exhibit_currency(text: str) -> Optional[str]:
    """Return the exhibit's reported currency, or None when it is not stated."""
    word = CURRENCY_WORD_PATTERN.search(text or "")
    if word:
        key = re.sub(r"\s+", " ", word.group(1).lower())
        mapped = CURRENCY_WORDS.get(key)
        if mapped:
            return mapped
        if len(key) == 3:
            return key.upper()
    for symbol, code in CURRENCY_SYMBOLS:
        if symbol in (text or ""):
            return code
    return None


def _metric(
    metric_key: str,
    value: float,
    unit: Optional[str],
    basis: str,
    period_end: Optional[date],
) -> Dict[str, Any]:
    return {
        "metric_key": metric_key,
        "value": value,
        "unit": unit,
        "period_start": None,
        "period_end": period_end,
        "basis": basis,
        "source": "exhibit",
    }


def _match_float(pattern: re.Pattern[str], text: str) -> Optional[float]:
    match = pattern.search(text or "")
    if not match:
        return None
    return _as_float(match.group(1))


def _as_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
