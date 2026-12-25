"""Extract revenue, diluted EPS, and gross margin from XBRL and companyfacts."""

from __future__ import annotations

import logging
import re
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from edgar.xbrl import XBRL

from .forms import base_form_type

logger = logging.getLogger(__name__)

REVENUE_CONCEPTS = (
    "us-gaap:Revenues",
    "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
    "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
    "us-gaap:SalesRevenueNet",
    "us-gaap:SalesRevenueGoodsNet",
    "ifrs-full:Revenue",
)
EPS_CONCEPTS = (
    "us-gaap:EarningsPerShareDiluted",
    "ifrs-full:DilutedEarningsLossPerShare",
)
GROSS_PROFIT_CONCEPTS = (
    "us-gaap:GrossProfit",
    "ifrs-full:GrossProfit",
)
COST_CONCEPTS = (
    "us-gaap:CostOfRevenue",
    "us-gaap:CostOfGoodsAndServicesSold",
    "us-gaap:CostOfGoodsSold",
    "ifrs-full:CostOfSales",
)

COMPANYFACTS_REVENUE = tuple(concept.split(":", 1)[1] for concept in REVENUE_CONCEPTS)
COMPANYFACTS_EPS = tuple(concept.split(":", 1)[1] for concept in EPS_CONCEPTS)
COMPANYFACTS_GROSS_PROFIT = tuple(concept.split(":", 1)[1] for concept in GROSS_PROFIT_CONCEPTS)
COMPANYFACTS_COST = tuple(concept.split(":", 1)[1] for concept in COST_CONCEPTS)

ISO_CURRENCY = re.compile(r"^[A-Za-z]{3}$")
COMPANYFACTS_PER_SHARE = re.compile(r"^([A-Za-z]{3})/shares?$", re.IGNORECASE)


def extract_xbrl_metrics(
    instance_xml: str,
    *,
    form_type: str,
    period_of_report: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Parse a local XBRL instance and return GAAP metric rows."""
    with tempfile.TemporaryDirectory() as tmpdir:
        instance_path = Path(tmpdir) / "instance.xml"
        instance_path.write_text(instance_xml, encoding="utf-8")
        xbrl = XBRL.from_files(instance_file=str(instance_path))
        facts = xbrl.to_pandas().get("facts")
        units = getattr(xbrl, "units", None) or {}
    if facts is None:
        return []
    rows = facts.to_dict("records") if hasattr(facts, "to_dict") else list(facts)
    for row in rows:
        row["reported_unit"] = resolve_xbrl_unit(row.get("unit_ref"), units)
    return _metrics_from_xbrl_rows(
        rows,
        form_type=form_type,
        period_of_report=_as_date(period_of_report),
        source="xbrl",
    )


def extract_companyfacts_metrics(
    payload: Dict[str, Any],
    *,
    accession_number: str,
    form_type: str,
    period_of_report: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Select companyfacts values for one accession and reporting period."""
    facts_root = payload.get("facts") or {}
    rows: List[Dict[str, Any]] = []
    for taxonomy in ("us-gaap", "ifrs-full"):
        taxonomy_facts = facts_root.get(taxonomy) or {}
        if not isinstance(taxonomy_facts, dict):
            continue
        for concept, body in taxonomy_facts.items():
            units = (body or {}).get("units") or {}
            for unit, values in units.items():
                for item in values or []:
                    if str(item.get("accn") or "") != accession_number:
                        continue
                    rows.append(
                        {
                            "element_id": f"{taxonomy}:{concept}",
                            "numeric_value": item.get("val"),
                            "unit_ref": unit,
                            "reported_unit": normalize_reported_unit(unit),
                            "period_start": item.get("start"),
                            "period_end": item.get("end"),
                            "form": item.get("form"),
                        }
                    )
    return _metrics_from_xbrl_rows(
        rows,
        form_type=form_type,
        period_of_report=_as_date(period_of_report),
        source="companyfacts",
    )


def cross_check_metrics(
    primary: Sequence[Dict[str, Any]],
    secondary: Sequence[Dict[str, Any]],
    *,
    tolerance: float = 0.01,
) -> None:
    """Log a warning when XBRL and companyfacts disagree beyond `tolerance`."""
    secondary_map = {
        (row["metric_key"], row.get("period_end"), row.get("basis")): row for row in secondary
    }
    for row in primary:
        other = secondary_map.get((row["metric_key"], row.get("period_end"), row.get("basis")))
        if other is None or row.get("value") is None or other.get("value") is None:
            continue
        left = float(row["value"])
        right = float(other["value"])
        scale = max(abs(left), abs(right), 1.0)
        if abs(left - right) / scale > tolerance:
            logger.warning(
                "Metric cross-check mismatch key=%s period_end=%s xbrl=%s companyfacts=%s",
                row["metric_key"],
                row.get("period_end"),
                left,
                right,
            )


def _metrics_from_xbrl_rows(
    rows: Sequence[Dict[str, Any]],
    *,
    form_type: str,
    period_of_report: Optional[date],
    source: str,
) -> List[Dict[str, Any]]:
    revenue = _pick_fact(rows, REVENUE_CONCEPTS, form_type, period_of_report)
    eps = _pick_fact(rows, EPS_CONCEPTS, form_type, period_of_report)
    gross_profit = _pick_fact(rows, GROSS_PROFIT_CONCEPTS, form_type, period_of_report)
    cost = _pick_fact(rows, COST_CONCEPTS, form_type, period_of_report)
    metrics: List[Dict[str, Any]] = []
    if revenue is not None:
        metrics.append(_metric("revenue", revenue, source, per_share=False))
    if eps is not None:
        metrics.append(_metric("eps_diluted", eps, source, per_share=True))
    margin = _gross_margin(revenue, gross_profit, cost)
    if margin is not None:
        period_end = None
        period_start = None
        anchor = revenue or gross_profit or cost
        if anchor is not None:
            period_end = _as_date(anchor.get("period_end"))
            period_start = _as_date(anchor.get("period_start"))
        metrics.append(
            {
                "metric_key": "gross_margin",
                "value": margin,
                "unit": "ratio",
                "period_start": period_start,
                "period_end": period_end,
                "basis": "gaap",
                "source": source,
            }
        )
    return metrics


def resolve_xbrl_unit(unit_ref: Any, units: Mapping[str, Any]) -> Optional[str]:
    """Resolve an XBRL unit_ref to the filing's reported currency or unit."""
    if unit_ref is None or unit_ref == "":
        return None
    info = units.get(str(unit_ref)) if units else None
    if isinstance(info, Mapping):
        unit_type = info.get("type")
        if unit_type == "simple":
            code = _iso4217_code(info.get("measure"))
            if code:
                return code
        elif unit_type == "divide":
            code = None
            for measure in info.get("numerator") or []:
                code = _iso4217_code(measure)
                if code:
                    break
            denominators = [str(item).lower() for item in (info.get("denominator") or [])]
            share_units = any(
                item.endswith("shares") or item.endswith("share") for item in denominators
            )
            if code and share_units:
                return f"{code}/share"
            if code:
                return code
    return normalize_reported_unit(unit_ref)


def normalize_reported_unit(unit: Any, *, per_share: bool = False) -> Optional[str]:
    """Normalize a reported unit without inventing USD."""
    if unit is None or unit == "":
        return None
    text = str(unit).strip()
    if not text:
        return None
    if text.lower().startswith("iso4217:"):
        text = text.split(":", 1)[1]
    per_share_match = COMPANYFACTS_PER_SHARE.match(text.replace(" ", ""))
    if per_share_match:
        return f"{per_share_match.group(1).upper()}/share"
    if ISO_CURRENCY.match(text):
        code = text.upper()
        return f"{code}/share" if per_share else code
    return text


def _iso4217_code(measure: Any) -> Optional[str]:
    if not measure:
        return None
    text = str(measure)
    if "}" in text:
        text = text.rsplit("}", 1)[-1]
    if ":" in text:
        prefix, code = text.split(":", 1)
        if prefix.lower() == "iso4217" and ISO_CURRENCY.match(code):
            return code.upper()
        return None
    if ISO_CURRENCY.match(text):
        return text.upper()
    return None


def _metric(
    metric_key: str,
    fact: Dict[str, Any],
    source: str,
    *,
    per_share: bool,
) -> Dict[str, Any]:
    reported = fact.get("reported_unit")
    if reported is None:
        reported = fact.get("unit_ref")
    return {
        "metric_key": metric_key,
        "value": float(fact["numeric_value"]),
        "unit": normalize_reported_unit(reported, per_share=per_share),
        "period_start": _as_date(fact.get("period_start")),
        "period_end": _as_date(fact.get("period_end")),
        "basis": "gaap",
        "source": source,
    }


def _gross_margin(
    revenue: Optional[Dict[str, Any]],
    gross_profit: Optional[Dict[str, Any]],
    cost: Optional[Dict[str, Any]],
) -> Optional[float]:
    if revenue is None or revenue.get("numeric_value") in (None, 0, 0.0):
        return None
    revenue_value = float(revenue["numeric_value"])
    if gross_profit is not None and gross_profit.get("numeric_value") is not None:
        return float(gross_profit["numeric_value"]) / revenue_value
    if cost is not None and cost.get("numeric_value") is not None:
        return (revenue_value - float(cost["numeric_value"])) / revenue_value
    return None


def _pick_fact(
    rows: Sequence[Dict[str, Any]],
    concepts: Iterable[str],
    form_type: str,
    period_of_report: Optional[date],
) -> Optional[Dict[str, Any]]:
    concept_set = {concept.lower() for concept in concepts}
    candidates = []
    for row in rows:
        element_id = str(row.get("element_id") or "").lower()
        if element_id not in concept_set:
            continue
        if row.get("numeric_value") is None:
            continue
        candidates.append(row)
    if not candidates:
        return None
    if period_of_report is not None:
        same_end = [
            row for row in candidates if _as_date(row.get("period_end")) == period_of_report
        ]
        if same_end:
            candidates = same_end
    preferred_days = 365 if base_form_type(form_type) in {"10-K", "20-F"} else 90
    ranked = sorted(
        candidates,
        key=lambda row: (
            abs((_duration_days(row) or preferred_days) - preferred_days),
            -(_duration_days(row) or 0),
        ),
    )
    return ranked[0]


def _duration_days(row: Dict[str, Any]) -> Optional[int]:
    start = _as_date(row.get("period_start"))
    end = _as_date(row.get("period_end"))
    if start is None or end is None:
        return None
    return (end - start).days


def _as_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value)[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None
