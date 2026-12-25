"""Map filing dates onto an issuer's own fiscal year and quarter.

Fiscal calendars come from `filing_issuers.fiscal_year_end` (SEC MMDD). Calls
are never mapped onto calendar quarters: NVIDIA's May call is fiscal Q1 of the
year that ends the following January.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
from typing import Any, Optional, Tuple, Union

DateLike = Union[date, datetime, str]

FYE_GRACE_DAYS = 6
DEFAULT_FISCAL_YEAR_END = "1231"


def parse_fiscal_year_end(fiscal_year_end: Optional[str]) -> Tuple[int, int]:
    """Return `(month, day)` from an MMDD fiscal year-end string."""
    raw = str(fiscal_year_end or DEFAULT_FISCAL_YEAR_END).strip()
    digits = "".join(ch for ch in raw if ch.isdigit()).zfill(4)[-4:]
    month = int(digits[:2])
    day = int(digits[2:])
    if month < 1 or month > 12:
        month, day = 12, 31
    last_day = calendar.monthrange(2024 if month != 2 else 2024, month)[1]
    if month == 2:
        last_day = 29
    day = min(max(day, 1), last_day)
    return month, day


def as_date(value: DateLike) -> date:
    """Normalize a date, datetime, or ISO string to a date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if "T" in text:
        text = text.split("T", 1)[0]
    return date.fromisoformat(text[:10])


def fiscal_year_for_date(value: DateLike, fiscal_year_end: Optional[str]) -> int:
    """Return the fiscal year number that contains `value`.

    The fiscal year is named for the calendar year in which it ends. A few
    days of grace after the nominal year-end keep 52/53-week filers on the
    closing year when the reported period ends just after `fiscal_year_end`.
    """
    period = as_date(value)
    month, day = parse_fiscal_year_end(fiscal_year_end)
    year_end = _safe_date(period.year, month, day)
    if period <= year_end + timedelta(days=FYE_GRACE_DAYS):
        return period.year
    return period.year + 1


def fiscal_year_and_quarter(
    value: DateLike,
    fiscal_year_end: Optional[str],
) -> Tuple[int, int]:
    """Return `(fiscal_year, fiscal_quarter)` for a period or event date."""
    period = as_date(value)
    fiscal_year = fiscal_year_for_date(period, fiscal_year_end)
    month, day = parse_fiscal_year_end(fiscal_year_end)
    start_month = month % 12 + 1
    offset = (period.month - start_month) % 12
    quarter = offset // 3 + 1
    year_end = _safe_date(fiscal_year, month, day)
    if period > year_end and period <= year_end + timedelta(days=FYE_GRACE_DAYS):
        quarter = 4
    return fiscal_year, quarter


def latest_completed_fiscal_quarter(
    as_of: DateLike,
    fiscal_year_end: Optional[str],
) -> Tuple[int, int]:
    """Return the latest fiscal quarter whose approximate end is on or before `as_of`."""
    when = as_date(as_of)
    month, day = parse_fiscal_year_end(fiscal_year_end)
    candidates = []
    for year in (when.year - 1, when.year, when.year + 1):
        for quarter in (1, 2, 3, 4):
            end = approximate_quarter_end(year, quarter, fiscal_year_end)
            if end <= when:
                candidates.append((end, year, quarter))
    if not candidates:
        return fiscal_year_and_quarter(when, fiscal_year_end)
    _, fiscal_year, quarter = max(candidates)
    return fiscal_year, quarter


def approximate_quarter_end(
    fiscal_year: int,
    fiscal_quarter: int,
    fiscal_year_end: Optional[str],
) -> date:
    """Return an approximate end date for one fiscal quarter."""
    month, day = parse_fiscal_year_end(fiscal_year_end)
    start_month = month % 12 + 1
    end_month = (start_month + fiscal_quarter * 3 - 2) % 12 + 1
    if fiscal_quarter == 4:
        return _safe_date(fiscal_year, month, day)
    end_year = fiscal_year if end_month <= month else fiscal_year - 1
    if month == 12:
        end_year = fiscal_year
    last_day = calendar.monthrange(end_year, end_month)[1]
    return date(end_year, end_month, last_day)


def resolve_filing_fiscal_period(
    filing: dict,
    fiscal_year_end: Optional[str],
    metrics: Optional[list] = None,
) -> Tuple[int, int]:
    """Pick the issuer fiscal period a filing's earnings call belongs to."""
    metric_end = _metric_period_end(metrics or [])
    if metric_end is not None:
        return fiscal_year_and_quarter(metric_end, fiscal_year_end)

    form_type = str(filing.get("form_type") or "")
    period_of_report = filing.get("period_of_report")
    filed_at = filing.get("filed_at")
    if period_of_report and _period_looks_like_quarter_end(form_type, period_of_report, filed_at):
        return fiscal_year_and_quarter(period_of_report, fiscal_year_end)
    if filed_at:
        return latest_completed_fiscal_quarter(filed_at, fiscal_year_end)
    if period_of_report:
        return fiscal_year_and_quarter(period_of_report, fiscal_year_end)
    raise ValueError("filing is missing period_of_report and filed_at")


def _period_looks_like_quarter_end(
    form_type: str,
    period_of_report: Any,
    filed_at: Any,
) -> bool:
    base = form_type[:-2] if form_type.endswith("/A") else form_type
    if base in {"10-Q", "10-K", "20-F"}:
        return True
    if not filed_at:
        return True
    period = as_date(period_of_report)
    filed = as_date(filed_at)
    return (filed - period).days >= 20


def _metric_period_end(metrics: list) -> Optional[date]:
    ends = []
    for metric in metrics:
        raw = metric.get("period_end")
        if raw:
            ends.append(as_date(raw))
    if not ends:
        return None
    return max(ends)


def _safe_date(year: int, month: int, day: int) -> date:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last_day))
