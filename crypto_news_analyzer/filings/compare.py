"""Compare earnings filing actuals with the latest pre-filing consensus snapshot."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..storage.filing_repository import FilingRepository
from ..utils.errors import ConfigError
from .earnings import filing_has_item_202
from .forms import base_form_type

logger = logging.getLogger(__name__)

DEFAULT_INLINE_SURPRISE_PCT = 1.0
EARNINGS_PERIODIC_FORMS = frozenset({"10-Q", "10-K"})
EARNINGS_CURRENT_FORMS = frozenset({"8-K", "6-K"})
SOURCE_PRIORITY = {"xbrl": 0, "exhibit": 1, "companyfacts": 2}


def load_inline_surprise_pct(explicit: Optional[float] = None) -> float:
    """Return the inline surprise threshold in percent. Default is 1%."""
    if explicit is not None:
        value = float(explicit)
    else:
        raw = os.getenv(
            "EARNINGS_INLINE_SURPRISE_PCT",
            str(DEFAULT_INLINE_SURPRISE_PCT),
        ).strip()
        try:
            value = float(raw)
        except ValueError as exc:
            raise ConfigError(
                "EARNINGS_INLINE_SURPRISE_PCT must be a non-negative number",
                config_field="EARNINGS_INLINE_SURPRISE_PCT",
            ) from exc
    if value < 0:
        raise ConfigError(
            "EARNINGS_INLINE_SURPRISE_PCT must be a non-negative number",
            config_field="EARNINGS_INLINE_SURPRISE_PCT",
        )
    return value


@dataclass
class CompareRoundResult:
    """Counts from one earnings comparison pass."""

    compared: int = 0
    skipped: int = 0
    compared_accessions: List[str] = field(default_factory=list)


class EarningsComparer:
    """Compare processed earnings filings against pre-filing consensus snapshots."""

    def __init__(
        self,
        repository: FilingRepository,
        *,
        inline_surprise_pct: Optional[float] = None,
    ):
        self._repository = repository
        self._inline_surprise_pct = load_inline_surprise_pct(inline_surprise_pct)

    def compare_processed_filings(self) -> CompareRoundResult:
        """Compare processed earnings filings. Other forms are left untouched."""
        result = CompareRoundResult()
        for filing in self._repository.list_filings_by_status("processed"):
            if not self.is_earnings_filing(filing):
                result.skipped += 1
                continue
            self.compare_filing(filing)
            result.compared += 1
            result.compared_accessions.append(str(filing["accession_number"]))
        return result

    def is_earnings_filing(self, filing: Dict[str, Any]) -> bool:
        """Return True for Item 2.02 8-K, earnings 6-K, 10-Q, and 10-K."""
        form = base_form_type(str(filing.get("form_type") or ""))
        if form in EARNINGS_PERIODIC_FORMS:
            return True
        if form not in EARNINGS_CURRENT_FORMS:
            return False
        accession = str(filing["accession_number"])
        if form == "8-K" and filing_has_item_202(filing.get("items") or []):
            return True
        if self._repository.get_section(accession, "earnings_release") is not None:
            return True
        metrics = self._repository.list_metrics(accession)
        return any(
            row.get("metric_key") in {"revenue", "eps_diluted", "eps_adjusted"} for row in metrics
        )

    def compare_filing(self, filing: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Write revenue and EPS comparison rows for one earnings filing."""
        accession = str(filing["accession_number"])
        ticker = str(filing["ticker"]).upper()
        filed_at = filing["filed_at"]
        metrics = self._repository.list_metrics(accession)
        snapshot = self._select_snapshot(filing, metrics)
        eps_metric, eps_key, eps_basis = _select_eps_actual(
            metrics,
            form_type=str(filing.get("form_type") or ""),
            period_of_report=filing.get("period_of_report"),
        )
        revenue_metric = _select_metric(
            metrics,
            "revenue",
            basis="gaap",
            form_type=str(filing.get("form_type") or ""),
            period_of_report=filing.get("period_of_report"),
        )

        rows = [
            self._compare_metric(
                accession=accession,
                ticker=ticker,
                metric_key="revenue",
                actual=_metric_value(revenue_metric),
                consensus=None if snapshot is None else snapshot.get("revenue_avg"),
                basis="gaap",
                snapshot=snapshot,
            ),
            self._compare_metric(
                accession=accession,
                ticker=ticker,
                metric_key=eps_key,
                actual=_metric_value(eps_metric),
                consensus=None if snapshot is None else snapshot.get("eps_avg"),
                basis=eps_basis,
                snapshot=snapshot,
            ),
        ]
        for row in rows:
            self._repository.upsert_earnings_comparison(row)
        logger.info(
            "Compared earnings filing ticker=%s accession=%s filed_at=%s "
            "snapshot_as_of=%s revenue_unit=%s eps_unit=%s",
            ticker,
            accession,
            filed_at,
            None if snapshot is None else snapshot.get("as_of"),
            None if revenue_metric is None else revenue_metric.get("unit"),
            None if eps_metric is None else eps_metric.get("unit"),
        )
        return rows

    def _select_snapshot(
        self,
        filing: Dict[str, Any],
        metrics: Sequence[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        ticker = str(filing["ticker"])
        filed_at = filing["filed_at"]
        latest = self._repository.get_consensus_snapshot_before(ticker, filed_at)
        if latest is None:
            return None
        snapshot_as_of = _parse_datetime(latest.get("as_of"))
        filed_at_dt = _parse_datetime(filed_at)
        if snapshot_as_of is None or filed_at_dt is None or snapshot_as_of >= filed_at_dt:
            logger.warning(
                "Ignoring consensus snapshot that is not strictly before filed_at "
                "ticker=%s accession=%s",
                ticker,
                filing.get("accession_number"),
            )
            return None
        latest_rows = self._repository.list_consensus_snapshots_for_as_of(
            ticker,
            latest.get("as_of"),
        )
        if latest_rows and all(_is_empty_marker(row) for row in latest_rows):
            return None
        period_label = _expected_period_label(filing, metrics)
        for row in latest_rows:
            if str(row.get("period_label") or "") == period_label:
                return row
        return None

    def _compare_metric(
        self,
        *,
        accession: str,
        ticker: str,
        metric_key: str,
        actual: Optional[float],
        consensus: Optional[float],
        basis: str,
        snapshot: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        status, surprise, surprise_pct = _classify(
            actual,
            consensus,
            inline_surprise_pct=self._inline_surprise_pct,
        )
        return {
            "accession_number": accession,
            "ticker": ticker,
            "metric_key": metric_key,
            "actual": actual,
            "consensus": consensus,
            "surprise": surprise,
            "surprise_pct": surprise_pct,
            "basis": basis,
            "snapshot_as_of": None if snapshot is None else snapshot.get("as_of"),
            "status": status,
        }


def _select_eps_actual(
    metrics: Sequence[Dict[str, Any]],
    *,
    form_type: str,
    period_of_report: Any,
) -> Tuple[Optional[Dict[str, Any]], str, str]:
    adjusted = _select_metric(
        metrics,
        "eps_adjusted",
        basis="non_gaap",
        form_type=form_type,
        period_of_report=period_of_report,
    )
    if adjusted is not None and _metric_value(adjusted) is not None:
        return adjusted, "eps_adjusted", "non_gaap"
    diluted = _select_metric(
        metrics,
        "eps_diluted",
        form_type=form_type,
        period_of_report=period_of_report,
    )
    basis = "gaap" if diluted is None else str(diluted.get("basis") or "gaap")
    return diluted, "eps_diluted", basis


def _select_metric(
    metrics: Sequence[Dict[str, Any]],
    metric_key: str,
    *,
    basis: Optional[str] = None,
    form_type: str = "",
    period_of_report: Any = None,
) -> Optional[Dict[str, Any]]:
    candidates = [
        row
        for row in metrics
        if row.get("metric_key") == metric_key
        and (basis is None or str(row.get("basis") or "") == basis)
        and _metric_value(row) is not None
    ]
    if not candidates:
        return None
    dated = [row for row in candidates if _metric_period_end(row) is not None]
    if dated:
        candidates = dated
        wanted = _wanted_period_end(form_type, period_of_report, candidates)
        if wanted is not None:
            same_period = [row for row in candidates if _metric_period_end(row) == wanted]
            if same_period:
                candidates = same_period
    best_source = min(SOURCE_PRIORITY.get(str(row.get("source") or ""), 99) for row in candidates)
    same_source = [
        row
        for row in candidates
        if SOURCE_PRIORITY.get(str(row.get("source") or ""), 99) == best_source
    ]
    same_source.sort(key=lambda row: _metric_period_end(row) or "", reverse=True)
    return same_source[0]


def _wanted_period_end(
    form_type: str,
    period_of_report: Any,
    candidates: Sequence[Dict[str, Any]],
) -> Optional[str]:
    """Return the financial period to match, never the 8-K announcement date."""
    form = base_form_type(form_type)
    report_period = _date_text(period_of_report)
    if form in EARNINGS_CURRENT_FORMS:
        dated = [_metric_period_end(row) for row in candidates]
        unique = {item for item in dated if item}
        if len(unique) == 1:
            return next(iter(unique))
        if report_period and report_period in unique:
            return report_period
        return None
    return report_period


def _expected_period_label(
    filing: Dict[str, Any],
    metrics: Sequence[Dict[str, Any]],
) -> str:
    form = base_form_type(str(filing.get("form_type") or ""))
    if form == "10-K":
        return "0y"
    if form == "10-Q":
        return "0q"
    duration = _metric_duration_days(metrics)
    if duration is not None and duration >= 300:
        return "0y"
    return "0q"


def _metric_duration_days(metrics: Sequence[Dict[str, Any]]) -> Optional[int]:
    for row in metrics:
        start = _date_text(row.get("period_start"))
        end = _metric_period_end(row)
        if start and end:
            try:
                started = datetime.fromisoformat(start).date()
                ended = datetime.fromisoformat(end).date()
            except ValueError:
                continue
            return (ended - started).days
    return None


def _is_empty_marker(snapshot: Dict[str, Any]) -> bool:
    return (
        snapshot.get("period_label") in (None, "")
        and snapshot.get("eps_avg") is None
        and snapshot.get("revenue_avg") is None
    )


def _metric_period_end(metric: Dict[str, Any]) -> Optional[str]:
    return _date_text(metric.get("period_end"))


def _date_text(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    return str(value)[:10]


def _classify(
    actual: Optional[float],
    consensus: Optional[float],
    *,
    inline_surprise_pct: float,
) -> Tuple[str, Optional[float], Optional[float]]:
    if actual is None:
        return "no_actual", None, None
    if consensus is None:
        return "no_consensus", None, None
    surprise = actual - consensus
    if consensus == 0:
        if actual == 0:
            return "inline", surprise, 0.0
        status = "beat" if actual > consensus else "miss"
        return status, surprise, None
    surprise_pct = (surprise / abs(consensus)) * 100.0
    if abs(surprise_pct) < inline_surprise_pct:
        return "inline", surprise, surprise_pct
    if surprise > 0:
        return "beat", surprise, surprise_pct
    return "miss", surprise, surprise_pct


def _metric_value(metric: Optional[Dict[str, Any]]) -> Optional[float]:
    if metric is None or metric.get("value") is None:
        return None
    try:
        return float(metric["value"])
    except (TypeError, ValueError):
        return None


def _parse_datetime(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    text = str(value).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed
