"""Route pending SEC filings through form-specific parsers and persist results."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..storage.filing_repository import FilingRepository
from ..utils.errors import APIError, AuthError, NetworkError, ParseError, RateLimitError
from .earnings import exhibit_is_earnings_release, extract_earnings_metrics, filing_has_item_202
from .edgar_client import EdgarClient, accession_directory_url
from .forms import base_form_type
from .index import (
    document_url,
    earnings_exhibit_names,
    find_ownership_xml_name,
    find_xbrl_instance_name,
    index_items,
)
from .ownership import looks_like_xml, parse_form4_transactions, parse_form144_notice
from .sections import (
    extract_periodic_sections,
    html_to_text,
    looks_like_earnings_release,
    text_hash,
)
from .xbrl_metrics import (
    cross_check_metrics,
    extract_companyfacts_metrics,
    extract_xbrl_metrics,
)

logger = logging.getLogger(__name__)

PERIODIC_FORMS = frozenset({"10-K", "10-Q", "20-F"})
CURRENT_FORMS = frozenset({"8-K", "6-K"})
FORM4_FORMS = frozenset({"4"})
FORM144_FORMS = frozenset({"144"})


@dataclass
class ParseRoundResult:
    """Counts from one parser pass over pending and failed filings."""

    processed: int = 0
    failed: int = 0
    skipped: int = 0
    processed_accessions: List[str] = field(default_factory=list)
    failed_accessions: List[str] = field(default_factory=list)


class FilingParser:
    """Download pending filings and persist parsed metrics, sections, and forms."""

    def __init__(self, repository: FilingRepository, client: EdgarClient):
        self._repository = repository
        self._client = client
        self._companyfacts_cache: Dict[str, Dict[str, Any]] = {}

    def parse_pending_filings(self) -> ParseRoundResult:
        """Parse pending and previously failed filings. One failure does not stop others."""
        result = ParseRoundResult()
        filings = self._repository.list_filings_by_status("pending")
        filings.extend(self._repository.list_filings_by_status("failed"))
        seen = set()
        for filing in filings:
            accession = str(filing["accession_number"])
            if accession in seen:
                continue
            seen.add(accession)
            try:
                self.parse_filing(filing)
                result.processed += 1
                result.processed_accessions.append(accession)
            except (AuthError, RateLimitError):
                raise
            except Exception as exc:
                result.failed += 1
                result.failed_accessions.append(accession)
                logger.exception(
                    "Failed to parse filing ticker=%s accession=%s: %s",
                    filing.get("ticker"),
                    accession,
                    exc,
                )
                self._repository.update_filing_processing_status(
                    accession,
                    "failed",
                    str(exc),
                )
        return result

    def parse_filing(self, filing: Dict[str, Any]) -> None:
        """Parse one stored filing and mark it processed on success."""
        accession = str(filing["accession_number"])
        form_type = str(filing["form_type"])
        primary_url = filing.get("primary_doc_url")
        if not primary_url:
            raise ParseError(
                f"Filing {accession} is missing primary_doc_url",
                source="sec_filings",
            )
        content = self._client.get_text(str(primary_url))
        base = base_form_type(form_type)
        if base in PERIODIC_FORMS:
            self._parse_periodic(filing, content)
        elif base in CURRENT_FORMS:
            self._parse_current_report(filing, content)
        elif base in FORM4_FORMS:
            self._parse_form4(filing, content)
        elif base in FORM144_FORMS:
            self._parse_form144(filing, content)
        else:
            raise ParseError(f"Unsupported form type {form_type}", source=form_type)
        self._repository.update_filing_processing_status(accession, "processed", None)
        logger.info(
            "Parsed filing ticker=%s accession=%s form=%s",
            filing.get("ticker"),
            accession,
            form_type,
        )

    def _parse_periodic(self, filing: Dict[str, Any], html: str) -> None:
        accession = str(filing["accession_number"])
        sections = extract_periodic_sections(html, str(filing["form_type"]))
        for section_key, text in sections.items():
            self._repository.upsert_section(
                {
                    "accession_number": accession,
                    "section_key": section_key,
                    "text": text,
                    "text_hash": text_hash(text),
                }
            )

        xbrl_metrics: List[Dict[str, Any]] = []
        instance_xml = self._download_xbrl_instance(filing)
        if instance_xml:
            try:
                xbrl_metrics = extract_xbrl_metrics(
                    instance_xml,
                    form_type=str(filing["form_type"]),
                    period_of_report=filing.get("period_of_report"),
                )
            except Exception:
                logger.exception("XBRL instance parse failed for %s", accession)

        companyfacts_metrics: List[Dict[str, Any]] = []
        try:
            facts = self._companyfacts(str(filing["cik"]))
            companyfacts_metrics = extract_companyfacts_metrics(
                facts,
                accession_number=accession,
                form_type=str(filing["form_type"]),
                period_of_report=filing.get("period_of_report"),
            )
        except (AuthError, RateLimitError):
            raise
        except Exception:
            logger.exception("companyfacts cross-check failed for %s", accession)

        if xbrl_metrics and companyfacts_metrics:
            cross_check_metrics(xbrl_metrics, companyfacts_metrics)

        for metric in xbrl_metrics or companyfacts_metrics:
            metric["accession_number"] = accession
            self._repository.upsert_metric(metric)
        if xbrl_metrics:
            for metric in companyfacts_metrics:
                metric["accession_number"] = accession
                self._repository.upsert_metric(metric)

        if not sections and not xbrl_metrics and not companyfacts_metrics:
            raise ParseError(
                f"Periodic filing {accession} produced no sections or metrics",
                source=str(filing["form_type"]),
            )

    def _parse_current_report(self, filing: Dict[str, Any], html: str) -> None:
        accession = str(filing["accession_number"])
        items = filing.get("items") or []
        is_8k = base_form_type(str(filing["form_type"])) == "8-K"
        wants_earnings = filing_has_item_202(items, html) if is_8k else False
        exhibits = self._download_earnings_exhibits(filing)
        if not wants_earnings:
            wants_earnings = any(exhibit_is_earnings_release(text) for _, text in exhibits)
        if not is_8k and not wants_earnings:
            wants_earnings = looks_like_earnings_release(html_to_text(html))

        if not wants_earnings:
            return

        exhibit_html = exhibits[0][1] if exhibits else html
        exhibit_text = html_to_text(exhibit_html) or exhibit_html
        self._repository.upsert_section(
            {
                "accession_number": accession,
                "section_key": "earnings_release",
                "text": exhibit_text,
                "text_hash": text_hash(exhibit_text),
            }
        )
        for metric in extract_earnings_metrics(
            exhibit_html,
            period_of_report=filing.get("period_of_report"),
        ):
            metric["accession_number"] = accession
            self._repository.upsert_metric(metric)

    def _parse_form4(self, filing: Dict[str, Any], content: str) -> None:
        xml_text = self._ownership_xml(filing, content, form_hint="form4")
        rows = parse_form4_transactions(
            xml_text,
            accession_number=str(filing["accession_number"]),
            ticker=str(filing["ticker"]),
            original_accession=filing.get("original_accession"),
        )
        for row in rows:
            self._repository.upsert_insider_transaction(row)

    def _parse_form144(self, filing: Dict[str, Any], content: str) -> None:
        xml_text = self._ownership_xml(filing, content, form_hint="form144")
        notice = parse_form144_notice(
            xml_text,
            accession_number=str(filing["accession_number"]),
            ticker=str(filing["ticker"]),
            filed_at=filing.get("filed_at"),
            original_accession=filing.get("original_accession"),
        )
        self._repository.upsert_form144_notice(notice)

    def _ownership_xml(self, filing: Dict[str, Any], content: str, form_hint: str) -> str:
        if looks_like_xml(content):
            return content
        items = self._index_items(filing)
        xml_name = find_ownership_xml_name(items, form_hint)
        if not xml_name:
            raise ParseError(
                f"No ownership XML found for {filing['accession_number']}",
                source=str(filing["form_type"]),
            )
        return self._client.get_text(
            document_url(str(filing["cik"]), str(filing["accession_number"]), xml_name)
        )

    def _download_xbrl_instance(self, filing: Dict[str, Any]) -> Optional[str]:
        items = self._index_items(filing)
        instance_name = find_xbrl_instance_name(items)
        if instance_name is None:
            primary = str(filing.get("primary_doc_url") or "")
            if primary.lower().endswith((".htm", ".html")):
                guess = primary.rsplit(".", 1)[0] + "_htm.xml"
                try:
                    return self._client.get_text(guess)
                except (APIError, NetworkError):
                    return None
            return None
        return self._client.get_text(
            document_url(str(filing["cik"]), str(filing["accession_number"]), instance_name)
        )

    def _download_earnings_exhibits(self, filing: Dict[str, Any]) -> List[tuple]:
        exhibits: List[tuple] = []
        for name in earnings_exhibit_names(self._index_items(filing)):
            url = document_url(str(filing["cik"]), str(filing["accession_number"]), name)
            exhibits.append((name, self._client.get_text(url)))
        return exhibits

    def _index_items(self, filing: Dict[str, Any]) -> List[Dict[str, Any]]:
        try:
            payload = self._client.fetch_filing_index(
                str(filing["cik"]),
                str(filing["accession_number"]),
            )
        except (AuthError, RateLimitError):
            raise
        except Exception:
            logger.debug(
                "Filing index unavailable for %s under %s",
                filing.get("accession_number"),
                accession_directory_url(str(filing["cik"]), str(filing["accession_number"])),
                exc_info=True,
            )
            return []
        return index_items(payload)

    def _companyfacts(self, cik: str) -> Dict[str, Any]:
        cached = self._companyfacts_cache.get(cik)
        if cached is not None:
            return cached
        payload = self._client.fetch_companyfacts(cik)
        self._companyfacts_cache[cik] = payload
        return payload
