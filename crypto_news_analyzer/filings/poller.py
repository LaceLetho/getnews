"""EDGAR poller: discover new accessions, backfill, and persist filing metadata."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Set

from ..storage.filing_repository import FilingRepository
from ..utils.errors import AuthError, ConfigError, RateLimitError
from .edgar_client import EdgarClient, load_backfill_days
from .forms import (
    PERIODIC_FAMILY_LIMITS,
    WINDOWED_FORMS,
    normalize_filer_kind,
    tracked_forms_for,
)
from .submissions import (
    SubmissionFiling,
    extra_submission_files,
    merge_filings,
    parse_columnar_filings,
    parse_company_submissions,
    primary_doc_url,
    resolve_original_accession,
)

logger = logging.getLogger(__name__)


@dataclass
class PollRoundResult:
    """Counts and control flags from one poller pass."""

    inserted: int = 0
    skipped_existing: int = 0
    failed_filings: int = 0
    issuer_errors: int = 0
    processed_tickers: List[str] = field(default_factory=list)
    deferred_tickers: List[str] = field(default_factory=list)
    identity_error: Optional[str] = None
    rate_limited: bool = False


class EdgarPoller:
    """Poll enabled issuers and persist unseen tracked filings."""

    def __init__(
        self,
        repository: FilingRepository,
        client: EdgarClient,
        *,
        backfill_days: Optional[int] = None,
        now_fn: Optional[Any] = None,
    ):
        self._repository = repository
        self._client = client
        self._backfill_days = load_backfill_days(backfill_days)
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    def poll_enabled_issuers(self) -> PollRoundResult:
        """Poll every enabled issuer. One filing or issuer failure does not stop the rest."""
        result = PollRoundResult()
        issuers = self._repository.list_issuers(enabled_only=True)
        for index, issuer in enumerate(issuers):
            ticker = str(issuer["ticker"])
            try:
                self._poll_issuer(issuer, result)
                result.processed_tickers.append(ticker)
            except AuthError as exc:
                result.identity_error = str(exc)
                result.deferred_tickers.extend(str(item["ticker"]) for item in issuers[index:])
                logger.error("EDGAR identity rejected while polling %s: %s", ticker, exc)
                break
            except RateLimitError as exc:
                result.rate_limited = True
                result.deferred_tickers.extend(str(item["ticker"]) for item in issuers[index:])
                logger.warning("EDGAR rate limited while polling %s: %s", ticker, exc)
                break
            except Exception as exc:
                result.issuer_errors += 1
                logger.exception("Failed to poll issuer %s: %s", ticker, exc)
        return result

    def _poll_issuer(self, issuer: Dict[str, Any], result: PollRoundResult) -> None:
        ticker = str(issuer["ticker"]).upper()
        cik = str(issuer.get("cik") or "").strip()
        if not cik:
            raise ConfigError(f"Issuer {ticker} is missing a CIK", config_field="cik")

        filer_kind = normalize_filer_kind(str(issuer.get("filer_kind") or "domestic"))
        first_enable = self._is_first_enable(ticker, filer_kind)
        payload = self._client.fetch_company_submissions(cik)
        filings = parse_company_submissions(payload, cik)
        if first_enable:
            filings = self._extend_for_backfill(cik, payload, filings, filer_kind)

        selected = (
            select_backfill_filings(
                filings,
                filer_kind=filer_kind,
                now=self._now(),
                backfill_days=self._backfill_days,
            )
            if first_enable
            else select_incremental_filings(
                filings,
                filer_kind,
                self._cursors_for(ticker, filer_kind),
            )
        )
        self._persist_filings(ticker, cik, selected, filings, result)
        self._update_cursors(
            ticker,
            filer_kind,
            filings,
            selected,
            first_enable=first_enable,
        )

    def _extend_for_backfill(
        self,
        cik: str,
        payload: Dict[str, Any],
        filings: List[SubmissionFiling],
        filer_kind: str,
    ) -> List[SubmissionFiling]:
        """Fetch older submissions pages until periodic backfill quotas can be met."""
        needed = {
            form: limit for form, limit in PERIODIC_FAMILY_LIMITS[normalize_filer_kind(filer_kind)]
        }
        extra_files = extra_submission_files(payload)
        groups = [filings]
        for extra in extra_files:
            if _periodic_quotas_met(merge_filings(*groups), needed):
                break
            filename = str(extra["name"])
            extra_payload = self._client.fetch_extra_submissions(filename)
            groups.append(parse_columnar_filings(extra_payload, cik))
        return merge_filings(*groups)

    def _persist_filings(
        self,
        ticker: str,
        cik: str,
        selected: Sequence[SubmissionFiling],
        all_filings: Sequence[SubmissionFiling],
        result: PollRoundResult,
    ) -> None:
        for filing in selected:
            try:
                if self._repository.filing_exists(filing.accession_number):
                    result.skipped_existing += 1
                    continue
                inserted = self._repository.insert_filing_if_absent(
                    {
                        "accession_number": filing.accession_number,
                        "ticker": ticker,
                        "cik": cik,
                        "form_type": filing.form_type,
                        "filed_at": filing.filed_at,
                        "period_of_report": filing.period_of_report,
                        "primary_doc_url": primary_doc_url(
                            cik, filing.accession_number, filing.primary_document
                        ),
                        "items": filing.items,
                        "processing_status": "pending",
                        "original_accession": resolve_original_accession(filing, all_filings),
                    }
                )
                if inserted:
                    result.inserted += 1
                    logger.info(
                        "Stored filing ticker=%s accession=%s form=%s",
                        ticker,
                        filing.accession_number,
                        filing.form_type,
                    )
                else:
                    result.skipped_existing += 1
            except Exception as exc:
                result.failed_filings += 1
                logger.exception(
                    "Failed to persist filing ticker=%s accession=%s: %s",
                    ticker,
                    filing.accession_number,
                    exc,
                )
                self._mark_failed_if_present(filing.accession_number, str(exc))

    def _mark_failed_if_present(self, accession_number: str, error_message: str) -> None:
        try:
            if self._repository.filing_exists(accession_number):
                self._repository.update_filing_processing_status(
                    accession_number,
                    "failed",
                    error_message,
                )
        except Exception:
            logger.exception("Could not mark filing %s as failed", accession_number)

    def _update_cursors(
        self,
        ticker: str,
        filer_kind: str,
        filings: Sequence[SubmissionFiling],
        selected: Sequence[SubmissionFiling],
        *,
        first_enable: bool,
    ) -> None:
        tracked = tracked_forms_for(filer_kind)
        selected_by_form: Dict[str, List[SubmissionFiling]] = {
            form_type: [] for form_type in tracked
        }
        for filing in selected:
            if filing.form_type in selected_by_form:
                selected_by_form[filing.form_type].append(filing)
        for form_selected in selected_by_form.values():
            form_selected.sort(key=lambda item: (item.filed_at, item.accession_number))

        latest_stored: Dict[str, SubmissionFiling] = {}
        for filing in filings:
            if filing.form_type not in tracked:
                continue
            if not self._repository.filing_exists(filing.accession_number):
                continue
            current = latest_stored.get(filing.form_type)
            if current is None or (filing.filed_at, filing.accession_number) > (
                current.filed_at,
                current.accession_number,
            ):
                latest_stored[filing.form_type] = filing

        for form_type in sorted(tracked):
            existing = self._repository.get_filing_cursor(ticker, form_type)
            blocked = self._first_unstored_selected(selected_by_form[form_type])
            if blocked is not None:
                held = self._latest_stored_before(filings, form_type, blocked)
                if held is not None:
                    self._write_cursor(ticker, form_type, held.accession_number, held.filed_at)
                elif existing and existing.get("last_filed_at"):
                    continue
                else:
                    self._write_cursor(
                        ticker,
                        form_type,
                        None,
                        blocked.filed_at - timedelta(microseconds=1),
                    )
                continue

            latest = latest_stored.get(form_type)
            if latest is None:
                if first_enable or existing is None or not existing.get("last_filed_at"):
                    # Keep a first-enable watermark so later incremental polls stay bounded.
                    self._write_cursor(ticker, form_type, None, self._now())
                continue
            self._write_cursor(
                ticker,
                form_type,
                latest.accession_number,
                latest.filed_at,
            )

    def _first_unstored_selected(
        self, selected: Sequence[SubmissionFiling]
    ) -> Optional[SubmissionFiling]:
        for filing in selected:
            if not self._repository.filing_exists(filing.accession_number):
                return filing
        return None

    def _latest_stored_before(
        self,
        filings: Sequence[SubmissionFiling],
        form_type: str,
        blocked: SubmissionFiling,
    ) -> Optional[SubmissionFiling]:
        blocked_key = (blocked.filed_at, blocked.accession_number)
        latest: Optional[SubmissionFiling] = None
        for filing in filings:
            if filing.form_type != form_type:
                continue
            if (filing.filed_at, filing.accession_number) >= blocked_key:
                continue
            if not self._repository.filing_exists(filing.accession_number):
                continue
            if latest is None or (filing.filed_at, filing.accession_number) > (
                latest.filed_at,
                latest.accession_number,
            ):
                latest = filing
        return latest

    def _write_cursor(
        self,
        ticker: str,
        form_type: str,
        last_accession: Optional[str],
        last_filed_at: datetime,
    ) -> None:
        self._repository.upsert_filing_cursor(
            {
                "ticker": ticker,
                "form_type": form_type,
                "last_accession": last_accession,
                "last_filed_at": last_filed_at,
            }
        )

    def _cursors_for(self, ticker: str, filer_kind: str) -> Dict[str, Optional[Dict[str, Any]]]:
        return {
            form_type: self._repository.get_filing_cursor(ticker, form_type)
            for form_type in tracked_forms_for(filer_kind)
        }

    def _is_first_enable(self, ticker: str, filer_kind: str) -> bool:
        return not any(
            self._repository.get_filing_cursor(ticker, form_type) is not None
            for form_type in tracked_forms_for(filer_kind)
        )

    def _now(self) -> datetime:
        current = self._now_fn()
        if current.tzinfo is None:
            return current.replace(tzinfo=timezone.utc)
        return current.astimezone(timezone.utc)


def select_incremental_filings(
    filings: Sequence[SubmissionFiling],
    filer_kind: str,
    cursors: Optional[Dict[str, Optional[Dict[str, Any]]]] = None,
) -> List[SubmissionFiling]:
    """Return unseen-or-current tracked filings after the stored form cursors.

    Historical accessions skipped during first-enable backfill stay behind the
    cursor so later rounds only pick up new filings.
    """
    tracked = tracked_forms_for(filer_kind)
    cursor_map = cursors or {}
    selected = [
        filing
        for filing in filings
        if filing.form_type in tracked and _is_at_or_after_cursor(filing, cursor_map)
    ]
    selected.sort(key=lambda item: (item.filed_at, item.accession_number))
    return selected


def _is_at_or_after_cursor(
    filing: SubmissionFiling,
    cursors: Dict[str, Optional[Dict[str, Any]]],
) -> bool:
    cursor = cursors.get(filing.form_type)
    if not cursor or not cursor.get("last_filed_at"):
        return True
    last_filed_at = _parse_cursor_datetime(cursor.get("last_filed_at"))
    if last_filed_at is None:
        return True
    if filing.filed_at > last_filed_at:
        return True
    if filing.filed_at < last_filed_at:
        return False
    last_accession = str(cursor.get("last_accession") or "")
    return filing.accession_number >= last_accession


def _parse_cursor_datetime(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def select_backfill_filings(
    filings: Sequence[SubmissionFiling],
    *,
    filer_kind: str,
    now: datetime,
    backfill_days: int,
) -> List[SubmissionFiling]:
    """Select the first-enable backfill set for one issuer.

    Domestic issuers keep the latest 2 10-Ks, latest 4 10-Qs, and the recent
    window of 8-K / Form 4 / Form 144. FPI issuers use 20-F and 6-K instead.
    Missing periodic reports do not raise.
    """
    kind = normalize_filer_kind(filer_kind)
    tracked = tracked_forms_for(kind)
    eligible = [filing for filing in filings if filing.form_type in tracked]
    selected: Dict[str, SubmissionFiling] = {}

    for base_form, limit in PERIODIC_FAMILY_LIMITS[kind]:
        for filing in _latest_family(eligible, base_form, limit):
            selected[filing.accession_number] = filing

    cutoff = now - timedelta(days=backfill_days)
    windowed = WINDOWED_FORMS[kind]
    for filing in eligible:
        if filing.form_type in windowed and filing.filed_at >= cutoff:
            selected[filing.accession_number] = filing

    ordered = list(selected.values())
    ordered.sort(key=lambda item: (item.filed_at, item.accession_number))
    return ordered


def _latest_family(
    filings: Sequence[SubmissionFiling],
    base_form: str,
    limit: int,
) -> List[SubmissionFiling]:
    originals = [filing for filing in filings if filing.form_type == base_form]
    originals.sort(key=lambda item: (item.filed_at, item.accession_number), reverse=True)
    chosen = originals[:limit]
    amendment_form = f"{base_form}/A"
    amendments = [filing for filing in filings if filing.form_type == amendment_form]
    if not chosen:
        amendments.sort(key=lambda item: (item.filed_at, item.accession_number), reverse=True)
        return amendments[:limit]

    chosen_periods: Set[Any] = {
        filing.period_of_report for filing in chosen if filing.period_of_report is not None
    }
    oldest_chosen = min(filing.filed_at for filing in chosen)
    related = [
        filing
        for filing in amendments
        if (filing.period_of_report in chosen_periods) or filing.filed_at >= oldest_chosen
    ]
    return chosen + related


def _periodic_quotas_met(
    filings: Sequence[SubmissionFiling],
    needed: Dict[str, int],
) -> bool:
    for form_type, limit in needed.items():
        count = sum(1 for filing in filings if filing.form_type == form_type)
        if count < limit:
            return False
    return True
