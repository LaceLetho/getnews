"""Extract 8-K / 6-K earnings-release metrics from exhibit tables."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime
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


def extract_earnings_metrics(
    exhibit_html: str,
    *,
    period_of_report: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Parse exhibit tables for total revenue, GAAP EPS, and adjusted EPS."""
    metrics: List[Dict[str, Any]] = []
    period_end = _as_date(period_of_report)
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

    if revenue is not None:
        metrics.append(
            _metric("revenue", float(revenue), "USD", "gaap", period_end),
        )
    if gaap_eps is not None:
        metrics.append(
            _metric("eps_diluted", float(gaap_eps), "USD/share", "gaap", period_end),
        )
    if adjusted_eps is not None:
        metrics.append(
            _metric("eps_adjusted", float(adjusted_eps), "USD/share", "non_gaap", period_end),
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


def _metric(
    metric_key: str,
    value: float,
    unit: str,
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


def _as_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None
