"""Parse EDGAR submissions JSON into filing metadata records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .edgar_client import cik_path_id, normalize_cik
from .forms import base_form_type, is_amendment_form


@dataclass(frozen=True)
class SubmissionFiling:
    """One filing discovered from a company submissions payload."""

    accession_number: str
    form_type: str
    filed_at: datetime
    period_of_report: Optional[date]
    primary_document: Optional[str]
    items: List[str]
    cik: str


def parse_company_submissions(payload: Dict[str, Any], cik: str) -> List[SubmissionFiling]:
    """Parse the `filings.recent` block from a company submissions document."""
    filings_block = payload.get("filings") or {}
    recent = filings_block.get("recent") or {}
    return parse_columnar_filings(recent, cik)


def extra_submission_files(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return additional submissions page descriptors, newest first when present."""
    filings_block = payload.get("filings") or {}
    files = filings_block.get("files") or []
    return [item for item in files if isinstance(item, dict) and item.get("name")]


def parse_columnar_filings(columns: Dict[str, Any], cik: str) -> List[SubmissionFiling]:
    """Parse the parallel-array filing columns used by EDGAR submissions JSON."""
    accessions = list(columns.get("accessionNumber") or [])
    forms = list(columns.get("form") or [])
    filing_dates = list(columns.get("filingDate") or [])
    report_dates = list(columns.get("reportDate") or [])
    accepted = list(columns.get("acceptanceDateTime") or [])
    primary_docs = list(columns.get("primaryDocument") or [])
    items_col = list(columns.get("items") or [])
    count = len(accessions)
    parsed: List[SubmissionFiling] = []
    normalized_cik = normalize_cik(cik)
    for index in range(count):
        accession = str(_at(accessions, index) or "").strip()
        form_type = str(_at(forms, index) or "").strip()
        if not accession or not form_type:
            continue
        filed_at = _parse_filed_at(_at(accepted, index), _at(filing_dates, index))
        if filed_at is None:
            continue
        parsed.append(
            SubmissionFiling(
                accession_number=accession,
                form_type=form_type,
                filed_at=filed_at,
                period_of_report=_parse_date(_at(report_dates, index)),
                primary_document=_optional_str(_at(primary_docs, index)),
                items=_split_items(_at(items_col, index)),
                cik=normalized_cik,
            )
        )
    return parsed


def primary_doc_url(
    cik: str, accession_number: str, primary_document: Optional[str]
) -> Optional[str]:
    """Build the public Archives URL for a filing's primary document."""
    if not primary_document:
        return None
    accession_path = accession_number.replace("-", "")
    return (
        f"https://www.sec.gov/Archives/edgar/data/{cik_path_id(cik)}/"
        f"{accession_path}/{primary_document}"
    )


def resolve_original_accession(
    filing: SubmissionFiling,
    candidates: Sequence[SubmissionFiling],
) -> Optional[str]:
    """Find the original accession for an amendment using form family and period."""
    if not is_amendment_form(filing.form_type):
        return None
    base = base_form_type(filing.form_type)
    originals = [
        candidate
        for candidate in candidates
        if candidate.form_type == base and candidate.filed_at <= filing.filed_at
    ]
    if filing.period_of_report is not None:
        same_period = [
            candidate
            for candidate in originals
            if candidate.period_of_report == filing.period_of_report
        ]
        if same_period:
            originals = same_period
    if not originals:
        return None
    originals.sort(key=lambda item: (item.filed_at, item.accession_number))
    return originals[-1].accession_number


def merge_filings(*groups: Iterable[SubmissionFiling]) -> List[SubmissionFiling]:
    """Deduplicate filings by accession while keeping the first-seen record."""
    merged: Dict[str, SubmissionFiling] = {}
    for group in groups:
        for filing in group:
            merged.setdefault(filing.accession_number, filing)
    return list(merged.values())


def _at(values: Sequence[Any], index: int) -> Any:
    if index < 0 or index >= len(values):
        return None
    return values[index]


def _optional_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _split_items(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    if not text:
        return []
    return [part.strip() for part in text.split(",") if part.strip()]


def _parse_date(value: Any) -> Optional[date]:
    text = _optional_str(value)
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _parse_filed_at(acceptance: Any, filing_date: Any) -> Optional[datetime]:
    accepted = _optional_str(acceptance)
    if accepted:
        parsed = _parse_datetime(accepted)
        if parsed is not None:
            return parsed
    filed = _parse_date(filing_date)
    if filed is None:
        return None
    return datetime(filed.year, filed.month, filed.day, tzinfo=timezone.utc)


def _parse_datetime(value: str) -> Optional[datetime]:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
