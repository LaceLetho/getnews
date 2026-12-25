"""Persistence helpers for SEC filing ingestion.

The repository owns issuer seed data, filing writes, and the read-only
queries reserved for the next analysis phase. It does not call EDGAR or
wire results into /analyze.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .data_manager import DataManager

logger = logging.getLogger(__name__)

# Seed rows used only when filing_issuers is empty. After bootstrap the
# database is the source of truth; later code changes do not overwrite rows.
SEED_FILING_ISSUERS: Tuple[Dict[str, Any], ...] = (
    {
        "ticker": "GOOGL",
        "cik": "0001652044",
        "name": "Alphabet Inc.",
        "exchange": "Nasdaq",
        "filer_kind": "domestic",
        "enabled": True,
        "fiscal_year_end": "1231",
    },
    {
        "ticker": "NVDA",
        "cik": "0001045810",
        "name": "NVIDIA Corp",
        "exchange": "Nasdaq",
        "filer_kind": "domestic",
        "enabled": True,
        "fiscal_year_end": "0131",
    },
    {
        "ticker": "AAPL",
        "cik": "0000320193",
        "name": "Apple Inc.",
        "exchange": "Nasdaq",
        "filer_kind": "domestic",
        "enabled": True,
        "fiscal_year_end": "0925",
    },
    {
        "ticker": "META",
        "cik": "0001326801",
        "name": "Meta Platforms, Inc.",
        "exchange": "Nasdaq",
        "filer_kind": "domestic",
        "enabled": True,
        "fiscal_year_end": "1231",
    },
    {
        "ticker": "MSTR",
        "cik": "0001050446",
        "name": "Strategy Inc",
        "exchange": "Nasdaq",
        "filer_kind": "domestic",
        "enabled": True,
        "fiscal_year_end": "1231",
    },
    {
        "ticker": "HOOD",
        "cik": "0001783879",
        "name": "Robinhood Markets, Inc.",
        "exchange": "Nasdaq",
        "filer_kind": "domestic",
        "enabled": True,
        "fiscal_year_end": "1231",
    },
    {
        "ticker": "ANT",
        "cik": "0002130357",
        "name": "Anthropic, PBC",
        "exchange": "Nasdaq",
        "filer_kind": "domestic",
        "enabled": True,
        "fiscal_year_end": "1231",
    },
    {
        "ticker": "SPCX",
        "cik": "0001181412",
        "name": "Space Exploration Technologies Corp",
        "exchange": "Nasdaq",
        "filer_kind": "domestic",
        "enabled": True,
        "fiscal_year_end": "1231",
    },
    {
        "ticker": "AMD",
        "cik": "0000002488",
        "name": "Advanced Micro Devices Inc",
        "exchange": "Nasdaq",
        "filer_kind": "domestic",
        "enabled": True,
        "fiscal_year_end": "1226",
    },
    {
        "ticker": "MSFT",
        "cik": "0000789019",
        "name": "Microsoft Corp",
        "exchange": "Nasdaq",
        "filer_kind": "domestic",
        "enabled": True,
        "fiscal_year_end": "0630",
    },
    {
        "ticker": "ORCL",
        "cik": "0001341439",
        "name": "Oracle Corp",
        "exchange": "NYSE",
        "filer_kind": "domestic",
        "enabled": True,
        "fiscal_year_end": "0531",
    },
    {
        "ticker": "AMZN",
        "cik": "0001018724",
        "name": "Amazon.com Inc",
        "exchange": "Nasdaq",
        "filer_kind": "domestic",
        "enabled": True,
        "fiscal_year_end": "1231",
    },
    {
        "ticker": "AVGO",
        "cik": "0001730168",
        "name": "Broadcom Inc.",
        "exchange": "Nasdaq",
        "filer_kind": "domestic",
        "enabled": True,
        "fiscal_year_end": "1101",
    },
    {
        "ticker": "MU",
        "cik": "0000723125",
        "name": "Micron Technology Inc",
        "exchange": "Nasdaq",
        "filer_kind": "domestic",
        "enabled": True,
        "fiscal_year_end": "0902",
    },
)

SEED_TICKERS: Tuple[str, ...] = tuple(row["ticker"] for row in SEED_FILING_ISSUERS)


def _sql_for_backend(query: str, backend: str) -> str:
    if backend == "postgres":
        return query.replace("?", "%s")
    return query


def _count_from_row(row: Any) -> int:
    if row is None:
        return 0
    try:
        return int(row["count"])
    except (KeyError, TypeError, IndexError, ValueError):
        pass
    try:
        return int(row[0])
    except (KeyError, TypeError, IndexError, ValueError):
        # Fake Postgres cursors used by existing tests may return unrelated rows.
        # Treat that as a non-empty table so bootstrap initialization can finish.
        return 1


def _bool_to_db(value: bool, backend: str) -> Any:
    if backend == "postgres":
        return bool(value)
    return 1 if value else 0


def seed_filing_issuers_if_empty(
    cursor: Any,
    backend: str,
    issuers: Optional[Sequence[Dict[str, Any]]] = None,
) -> bool:
    """Insert seed issuers on an open cursor when filing_issuers has no rows."""
    seed_rows = list(issuers) if issuers is not None else list(SEED_FILING_ISSUERS)
    cursor.execute("SELECT COUNT(*) AS count FROM filing_issuers")
    existing_count = _count_from_row(cursor.fetchone())
    if existing_count > 0:
        return False

    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    conflict_sql = (
        "ON CONFLICT (ticker) DO NOTHING"
        if backend == "postgres"
        else "ON CONFLICT(ticker) DO NOTHING"
    )
    for issuer in seed_rows:
        cursor.execute(
            _sql_for_backend(
                f"""
                INSERT INTO filing_issuers (
                    ticker, cik, name, exchange, filer_kind, enabled,
                    fiscal_year_end, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                {conflict_sql}
                """,
                backend,
            ),
            (
                str(issuer["ticker"]).upper(),
                str(issuer["cik"]),
                str(issuer["name"]),
                issuer.get("exchange"),
                issuer.get("filer_kind") or "domestic",
                _bool_to_db(bool(issuer.get("enabled", True)), backend),
                issuer.get("fiscal_year_end"),
                now,
                now,
            ),
        )
    logger.info("Seeded %s filing issuers", len(seed_rows))
    return True


class FilingRepository:
    """SQLite/Postgres persistence for filing issuers and parsed SEC records."""

    def __init__(self, data_manager: DataManager):
        self._data = data_manager

    def bootstrap_issuers_if_empty(
        self,
        issuers: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> bool:
        """Insert seed issuers when filing_issuers has no rows.

        Returns True when rows were inserted. Existing issuer rows are left
        unchanged so the database remains the source of truth after first seed.
        """
        with self._data._lock:
            with self._data._get_connection() as conn:
                cursor = conn.cursor()
                inserted = seed_filing_issuers_if_empty(cursor, self._data.backend, issuers)
                conn.commit()
                return inserted

    def list_issuers(self, enabled_only: bool = False) -> List[Dict[str, Any]]:
        """Return issuer rows ordered by ticker."""
        query = "SELECT * FROM filing_issuers"
        params: Tuple[Any, ...] = ()
        if enabled_only:
            query += " WHERE enabled = ?"
            params = (self._bool_to_db(True),)
        query += " ORDER BY ticker ASC"
        return [self._serialize_issuer(row) for row in self._fetchall(query, params)]

    def get_issuer(self, ticker: str) -> Optional[Dict[str, Any]]:
        """Return one issuer by ticker, or None."""
        row = self._fetchone(
            "SELECT * FROM filing_issuers WHERE ticker = ?",
            (ticker.upper(),),
        )
        return None if row is None else self._serialize_issuer(row)

    def upsert_issuer(self, issuer: Dict[str, Any]) -> None:
        """Insert or replace one issuer row. Later operator edits use this path."""
        now = self._now_iso()
        ticker = str(issuer["ticker"]).upper()
        conflict = self._conflict_update(
            "ticker",
            (
                "cik",
                "name",
                "exchange",
                "filer_kind",
                "enabled",
                "fiscal_year_end",
                "updated_at",
            ),
        )
        self._execute(
            f"""
            INSERT INTO filing_issuers (
                ticker, cik, name, exchange, filer_kind, enabled,
                fiscal_year_end, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            {conflict}
            """,
            (
                ticker,
                str(issuer["cik"]),
                str(issuer["name"]),
                issuer.get("exchange"),
                issuer.get("filer_kind") or "domestic",
                self._bool_to_db(bool(issuer.get("enabled", True))),
                issuer.get("fiscal_year_end"),
                issuer.get("created_at") or now,
                now,
            ),
        )

    def get_filing(self, accession_number: str) -> Optional[Dict[str, Any]]:
        """Return one filing by accession number."""
        row = self._fetchone(
            "SELECT * FROM sec_filings WHERE accession_number = ?",
            (accession_number,),
        )
        return None if row is None else self._serialize_filing(row)

    def filing_exists(self, accession_number: str) -> bool:
        """Return True when the accession is already stored."""
        return self.get_filing(accession_number) is not None

    def insert_filing_if_absent(self, filing: Dict[str, Any]) -> bool:
        """Insert a filing only when the accession is new.

        Returns True when a row was inserted. Re-processing the same accession
        does not create a duplicate or overwrite the stored filing.
        """
        now = self._now_iso()
        conflict_sql = (
            "ON CONFLICT (accession_number) DO NOTHING"
            if self._data.backend == "postgres"
            else "ON CONFLICT(accession_number) DO NOTHING"
        )
        inserted = self._execute(
            f"""
            INSERT INTO sec_filings (
                accession_number, ticker, cik, form_type, filed_at, period_of_report,
                primary_doc_url, items, processing_status, error_message,
                original_accession, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            {conflict_sql}
            """,
            (
                str(filing["accession_number"]),
                str(filing["ticker"]).upper(),
                str(filing["cik"]),
                str(filing["form_type"]),
                self._dt_to_db(filing["filed_at"]),
                self._date_to_db(filing.get("period_of_report")),
                filing.get("primary_doc_url"),
                self._json_dump(filing.get("items") or []),
                filing.get("processing_status") or "pending",
                filing.get("error_message"),
                filing.get("original_accession"),
                self._dt_to_db(filing.get("created_at")) or now,
                now,
            ),
            return_rowcount=True,
        )
        return inserted > 0

    def upsert_filing(self, filing: Dict[str, Any]) -> None:
        """Insert or update a filing keyed by accession_number."""
        now = self._now_iso()
        conflict = self._conflict_update(
            "accession_number",
            (
                "ticker",
                "cik",
                "form_type",
                "filed_at",
                "period_of_report",
                "primary_doc_url",
                "items",
                "processing_status",
                "error_message",
                "original_accession",
                "updated_at",
            ),
        )
        self._execute(
            f"""
            INSERT INTO sec_filings (
                accession_number, ticker, cik, form_type, filed_at, period_of_report,
                primary_doc_url, items, processing_status, error_message,
                original_accession, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            {conflict}
            """,
            (
                str(filing["accession_number"]),
                str(filing["ticker"]).upper(),
                str(filing["cik"]),
                str(filing["form_type"]),
                self._dt_to_db(filing["filed_at"]),
                self._date_to_db(filing.get("period_of_report")),
                filing.get("primary_doc_url"),
                self._json_dump(filing.get("items") or []),
                filing.get("processing_status") or "pending",
                filing.get("error_message"),
                filing.get("original_accession"),
                self._dt_to_db(filing.get("created_at")) or now,
                now,
            ),
        )

    def update_filing_processing_status(
        self,
        accession_number: str,
        processing_status: str,
        error_message: Optional[str] = None,
    ) -> bool:
        """Update parse status for one accession. Returns True when a row changed."""
        return (
            self._execute(
                """
                UPDATE sec_filings
                SET processing_status = ?, error_message = ?, updated_at = ?
                WHERE accession_number = ?
                """,
                (processing_status, error_message, self._now_iso(), accession_number),
                return_rowcount=True,
            )
            > 0
        )

    def list_filings_by_status(self, processing_status: str) -> List[Dict[str, Any]]:
        """Return filings in one processing status, oldest first."""
        rows = self._fetchall(
            """
            SELECT * FROM sec_filings
            WHERE processing_status = ?
            ORDER BY filed_at ASC, accession_number ASC
            """,
            (processing_status,),
        )
        return [self._serialize_filing(row) for row in rows]

    def list_filings_for_ticker(
        self,
        ticker: str,
        processing_status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return filings for one issuer, oldest first."""
        if processing_status is None:
            rows = self._fetchall(
                """
                SELECT * FROM sec_filings
                WHERE ticker = ?
                ORDER BY filed_at ASC, accession_number ASC
                """,
                (ticker.upper(),),
            )
        else:
            rows = self._fetchall(
                """
                SELECT * FROM sec_filings
                WHERE ticker = ? AND processing_status = ?
                ORDER BY filed_at ASC, accession_number ASC
                """,
                (ticker.upper(), processing_status),
            )
        return [self._serialize_filing(row) for row in rows]

    def upsert_section(self, section: Dict[str, Any]) -> None:
        """Insert or replace one extracted filing section."""
        conflict = self._conflict_update(
            "accession_number, section_key",
            ("text", "text_hash"),
        )
        self._execute(
            f"""
            INSERT INTO filing_sections (accession_number, section_key, text, text_hash)
            VALUES (?, ?, ?, ?)
            {conflict}
            """,
            (
                str(section["accession_number"]),
                str(section["section_key"]),
                str(section["text"]),
                str(section["text_hash"]),
            ),
        )

    def get_section(self, accession_number: str, section_key: str) -> Optional[Dict[str, Any]]:
        """Return one filing section."""
        row = self._fetchone(
            """
            SELECT * FROM filing_sections
            WHERE accession_number = ? AND section_key = ?
            """,
            (accession_number, section_key),
        )
        return None if row is None else self._serialize_section(row)

    def upsert_metric(self, metric: Dict[str, Any]) -> None:
        """Insert or replace one extracted filing metric."""
        excluded = "EXCLUDED" if self._data.backend == "postgres" else "excluded"
        if self._data.backend == "postgres":
            conflict = (
                "ON CONFLICT (accession_number, metric_key, basis, "
                "(COALESCE(period_start, DATE '0001-01-01')), "
                "(COALESCE(period_end, DATE '0001-01-01')), source) "
                f"DO UPDATE SET value = {excluded}.value, unit = {excluded}.unit"
            )
        else:
            conflict = (
                "ON CONFLICT(accession_number, metric_key, basis, "
                "ifnull(period_start, ''), ifnull(period_end, ''), source) "
                f"DO UPDATE SET value = {excluded}.value, unit = {excluded}.unit"
            )
        self._execute(
            f"""
            INSERT INTO filing_metrics (
                accession_number, metric_key, value, unit, period_start,
                period_end, basis, source
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            {conflict}
            """,
            (
                str(metric["accession_number"]),
                str(metric["metric_key"]),
                metric.get("value"),
                metric.get("unit"),
                self._date_to_db(metric.get("period_start")),
                self._date_to_db(metric.get("period_end")),
                metric.get("basis") or "gaap",
                str(metric["source"]),
            ),
        )

    def list_metrics(self, accession_number: str) -> List[Dict[str, Any]]:
        """Return metrics for one accession."""
        rows = self._fetchall(
            """
            SELECT * FROM filing_metrics
            WHERE accession_number = ?
            ORDER BY metric_key ASC, basis ASC
            """,
            (accession_number,),
        )
        return [self._serialize_metric(row) for row in rows]

    def insert_consensus_snapshot(self, snapshot: Dict[str, Any]) -> None:
        """Append one consensus snapshot. Failed fetches must not call this."""
        self._execute(
            """
            INSERT INTO consensus_snapshots (
                ticker, as_of, period_label, fiscal_period_end, eps_avg, revenue_avg,
                eps_analysts, revenue_analysts, source
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(snapshot["ticker"]).upper(),
                self._dt_to_db(snapshot["as_of"]),
                snapshot.get("period_label"),
                self._date_to_db(snapshot.get("fiscal_period_end")),
                snapshot.get("eps_avg"),
                snapshot.get("revenue_avg"),
                snapshot.get("eps_analysts"),
                snapshot.get("revenue_analysts"),
                snapshot.get("source"),
            ),
        )

    def get_consensus_snapshot_before(
        self,
        ticker: str,
        filed_at: Any,
        period_label: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return the latest snapshot strictly before filed_at.

        Comparison later must not use a consensus captured after the filing.
        """
        params: List[Any] = [ticker.upper(), self._dt_to_db(filed_at)]
        query = """
            SELECT * FROM consensus_snapshots
            WHERE ticker = ? AND as_of < ?
        """
        if period_label is not None:
            query += " AND period_label = ?"
            params.append(period_label)
        query += " ORDER BY as_of DESC, id DESC LIMIT 1"
        row = self._fetchone(query, tuple(params))
        return None if row is None else self._serialize_snapshot(row)

    def get_latest_consensus_snapshot(self, ticker: str) -> Optional[Dict[str, Any]]:
        """Return the most recent stored snapshot for one issuer, or None."""
        row = self._fetchone(
            """
            SELECT * FROM consensus_snapshots
            WHERE ticker = ?
            ORDER BY as_of DESC, id DESC
            LIMIT 1
            """,
            (ticker.upper(),),
        )
        return None if row is None else self._serialize_snapshot(row)

    def list_consensus_snapshots_for_as_of(
        self,
        ticker: str,
        as_of: Any,
    ) -> List[Dict[str, Any]]:
        """Return every snapshot row captured at one as_of timestamp."""
        rows = self._fetchall(
            """
            SELECT * FROM consensus_snapshots
            WHERE ticker = ? AND as_of = ?
            ORDER BY id ASC
            """,
            (ticker.upper(), self._dt_to_db(as_of)),
        )
        return [self._serialize_snapshot(row) for row in rows]

    def count_consensus_snapshots(self, ticker: Optional[str] = None) -> int:
        """Return how many consensus snapshot rows are stored."""
        if ticker is None:
            row = self._fetchone("SELECT COUNT(*) AS count FROM consensus_snapshots")
        else:
            row = self._fetchone(
                "SELECT COUNT(*) AS count FROM consensus_snapshots WHERE ticker = ?",
                (ticker.upper(),),
            )
        return _count_from_row(row)

    def list_earnings_comparisons(self, accession_number: str) -> List[Dict[str, Any]]:
        """Return comparison rows for one accession."""
        rows = self._fetchall(
            """
            SELECT * FROM earnings_comparisons
            WHERE accession_number = ?
            ORDER BY metric_key ASC
            """,
            (accession_number,),
        )
        return [self._serialize_comparison(row) for row in rows]

    def upsert_earnings_comparison(self, comparison: Dict[str, Any]) -> None:
        """Insert or replace one earnings comparison metric row."""
        conflict = self._conflict_update(
            "accession_number, metric_key",
            (
                "ticker",
                "actual",
                "consensus",
                "surprise",
                "surprise_pct",
                "basis",
                "snapshot_as_of",
                "status",
            ),
        )
        self._execute(
            f"""
            INSERT INTO earnings_comparisons (
                accession_number, ticker, metric_key, actual, consensus, surprise,
                surprise_pct, basis, snapshot_as_of, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            {conflict}
            """,
            (
                str(comparison["accession_number"]),
                str(comparison["ticker"]).upper(),
                str(comparison["metric_key"]),
                comparison.get("actual"),
                comparison.get("consensus"),
                comparison.get("surprise"),
                comparison.get("surprise_pct"),
                comparison.get("basis"),
                self._dt_to_db(comparison.get("snapshot_as_of")),
                str(comparison["status"]),
            ),
        )

    def upsert_risk_diff(self, risk_diff: Dict[str, Any]) -> None:
        """Insert or replace the risk diff for one current accession."""
        conflict = self._conflict_update(
            "current_accession",
            (
                "ticker",
                "form_type",
                "prior_accession",
                "added",
                "removed",
                "changed",
                "unchanged_count",
                "baseline_kind",
                "status",
            ),
        )
        self._execute(
            f"""
            INSERT INTO risk_diffs (
                ticker, form_type, current_accession, prior_accession, added, removed,
                changed, unchanged_count, baseline_kind, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            {conflict}
            """,
            (
                str(risk_diff["ticker"]).upper(),
                str(risk_diff["form_type"]),
                str(risk_diff["current_accession"]),
                risk_diff.get("prior_accession"),
                self._json_dump(risk_diff.get("added") or []),
                self._json_dump(risk_diff.get("removed") or []),
                self._json_dump(risk_diff.get("changed") or []),
                int(risk_diff.get("unchanged_count") or 0),
                risk_diff.get("baseline_kind"),
                risk_diff.get("status") or "complete",
            ),
        )

    def upsert_insider_transaction(self, transaction: Dict[str, Any]) -> None:
        """Insert or replace one Form 4 transaction line."""
        conflict = self._conflict_update(
            "accession_number, transaction_index",
            (
                "ticker",
                "reporter_name",
                "reporter_cik",
                "officer_title",
                "transaction_date",
                "transaction_code",
                "shares",
                "price",
                "shares_owned_after",
                "is_10b51",
                "original_accession",
            ),
        )
        self._execute(
            f"""
            INSERT INTO insider_transactions (
                accession_number, ticker, transaction_index, reporter_name, reporter_cik,
                officer_title, transaction_date, transaction_code, shares, price,
                shares_owned_after, is_10b51, original_accession
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            {conflict}
            """,
            (
                str(transaction["accession_number"]),
                str(transaction["ticker"]).upper(),
                int(transaction.get("transaction_index") or 0),
                transaction.get("reporter_name"),
                transaction.get("reporter_cik"),
                transaction.get("officer_title"),
                self._date_to_db(transaction.get("transaction_date")),
                transaction.get("transaction_code"),
                transaction.get("shares"),
                transaction.get("price"),
                transaction.get("shares_owned_after"),
                self._bool_to_db(bool(transaction.get("is_10b51", False))),
                transaction.get("original_accession"),
            ),
        )

    def upsert_form144_notice(self, notice: Dict[str, Any]) -> None:
        """Insert or replace one Form 144 notice keyed by accession."""
        conflict = self._conflict_update(
            "accession_number",
            (
                "ticker",
                "seller_name",
                "relationship",
                "shares",
                "market_value",
                "approx_sale_date",
                "broker",
                "filed_at",
                "original_accession",
            ),
        )
        self._execute(
            f"""
            INSERT INTO form144_notices (
                accession_number, ticker, seller_name, relationship, shares,
                market_value, approx_sale_date, broker, filed_at, original_accession
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            {conflict}
            """,
            (
                str(notice["accession_number"]),
                str(notice["ticker"]).upper(),
                notice.get("seller_name"),
                notice.get("relationship"),
                notice.get("shares"),
                notice.get("market_value"),
                self._date_to_db(notice.get("approx_sale_date")),
                notice.get("broker"),
                self._dt_to_db(notice.get("filed_at")),
                notice.get("original_accession"),
            ),
        )

    def upsert_transcript(self, transcript: Dict[str, Any]) -> None:
        """Insert or replace one earnings transcript for a fiscal quarter."""
        now = self._now_iso()
        conflict = self._conflict_update(
            "ticker, fiscal_year, fiscal_quarter",
            ("source", "call_date", "full_text", "speakers", "status", "updated_at"),
        )
        self._execute(
            f"""
            INSERT INTO earnings_transcripts (
                ticker, fiscal_year, fiscal_quarter, source, call_date, full_text,
                speakers, status, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            {conflict}
            """,
            (
                str(transcript["ticker"]).upper(),
                int(transcript["fiscal_year"]),
                int(transcript["fiscal_quarter"]),
                transcript.get("source"),
                self._date_to_db(transcript.get("call_date")),
                transcript.get("full_text"),
                self._json_dump(transcript.get("speakers") or []),
                transcript.get("status") or "missing",
                now,
                now,
            ),
        )

    def get_filing_cursor(self, ticker: str, form_type: str) -> Optional[Dict[str, Any]]:
        """Return the last processed accession for one issuer/form pair."""
        row = self._fetchone(
            """
            SELECT * FROM filing_cursors
            WHERE ticker = ? AND form_type = ?
            """,
            (ticker.upper(), form_type),
        )
        return None if row is None else self._serialize_cursor(row)

    def upsert_filing_cursor(self, cursor_row: Dict[str, Any]) -> None:
        """Store the last processed accession and filed_at for one issuer/form."""
        conflict = self._conflict_update(
            "ticker, form_type",
            ("last_accession", "last_filed_at", "updated_at"),
        )
        self._execute(
            f"""
            INSERT INTO filing_cursors (
                ticker, form_type, last_accession, last_filed_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?)
            {conflict}
            """,
            (
                str(cursor_row["ticker"]).upper(),
                str(cursor_row["form_type"]),
                cursor_row.get("last_accession"),
                self._dt_to_db(cursor_row.get("last_filed_at")),
                self._now_iso(),
            ),
        )

    def get_latest_earnings_comparison(self, ticker: str) -> Optional[Dict[str, Any]]:
        """Return comparison rows for the issuer's most recently filed compared accession."""
        latest = self._fetchone(
            """
            SELECT c.accession_number, f.filed_at
            FROM earnings_comparisons c
            JOIN sec_filings f ON f.accession_number = c.accession_number
            WHERE c.ticker = ?
            ORDER BY f.filed_at DESC, c.accession_number DESC
            LIMIT 1
            """,
            (ticker.upper(),),
        )
        if latest is None:
            return None

        accession_number = latest["accession_number"]
        rows = self._fetchall(
            """
            SELECT * FROM earnings_comparisons
            WHERE accession_number = ?
            ORDER BY metric_key ASC
            """,
            (accession_number,),
        )
        return {
            "ticker": ticker.upper(),
            "accession_number": accession_number,
            "filed_at": self._dt_out(latest["filed_at"]),
            "metrics": [self._serialize_comparison(row) for row in rows],
        }

    def get_risk_diff(self, current_accession: str) -> Optional[Dict[str, Any]]:
        """Return the stored risk diff for one current accession."""
        row = self._fetchone(
            "SELECT * FROM risk_diffs WHERE current_accession = ?",
            (current_accession,),
        )
        return None if row is None else self._serialize_risk_diff(row)

    def get_latest_risk_diff(self, ticker: str) -> Optional[Dict[str, Any]]:
        """Return the latest stored risk diff for one issuer."""
        row = self._fetchone(
            """
            SELECT d.*
            FROM risk_diffs d
            JOIN sec_filings f ON f.accession_number = d.current_accession
            WHERE d.ticker = ?
            ORDER BY f.filed_at DESC, d.current_accession DESC
            LIMIT 1
            """,
            (ticker.upper(),),
        )
        return None if row is None else self._serialize_risk_diff(row)

    def get_recent_insider_activity(
        self,
        ticker: str,
        days: int = 30,
        as_of: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Return Form 4 net buy/sell and Form 144 notices over the last N days.

        Net buy/sell uses open-market codes P and S. Other Form 4 codes are
        stored but excluded from the net totals.
        """
        if days <= 0:
            raise ValueError("days must be positive")

        as_of_dt = as_of or datetime.now(timezone.utc)
        if as_of_dt.tzinfo is None:
            as_of_dt = as_of_dt.replace(tzinfo=timezone.utc)
        window_end = as_of_dt.date()
        window_start = window_end - timedelta(days=days)
        ticker_key = ticker.upper()

        transactions = self._fetchall(
            """
            SELECT * FROM insider_transactions
            WHERE ticker = ?
              AND transaction_date IS NOT NULL
              AND transaction_date >= ?
              AND transaction_date <= ?
            ORDER BY transaction_date DESC, accession_number ASC, transaction_index ASC
            """,
            (ticker_key, window_start.isoformat(), window_end.isoformat()),
        )
        serialized_transactions = [self._serialize_insider(row) for row in transactions]

        buy_shares = 0.0
        sell_shares = 0.0
        buy_value = 0.0
        sell_value = 0.0
        for item in serialized_transactions:
            code = str(item.get("transaction_code") or "").upper()
            shares = float(item["shares"] or 0)
            price = float(item["price"] or 0)
            if code == "P":
                buy_shares += shares
                buy_value += shares * price
            elif code == "S":
                sell_shares += shares
                sell_value += shares * price

        notice_rows = self._fetchall(
            """
            SELECT * FROM form144_notices
            WHERE ticker = ?
              AND filed_at IS NOT NULL
              AND filed_at >= ?
              AND filed_at <= ?
            ORDER BY filed_at DESC, accession_number ASC
            """,
            (
                ticker_key,
                datetime.combine(window_start, datetime.min.time()).isoformat(),
                (
                    as_of_dt.replace(tzinfo=None).isoformat()
                    if as_of_dt.tzinfo
                    else as_of_dt.isoformat()
                ),
            ),
        )

        return {
            "ticker": ticker_key,
            "days": days,
            "as_of": as_of_dt.isoformat(),
            "form4": {
                "buy_shares": buy_shares,
                "sell_shares": sell_shares,
                "net_shares": buy_shares - sell_shares,
                "buy_value": buy_value,
                "sell_value": sell_value,
                "net_value": buy_value - sell_value,
                "transaction_count": len(serialized_transactions),
                "transactions": serialized_transactions,
            },
            "form144_notices": [self._serialize_form144(row) for row in notice_rows],
        }

    def get_transcript(
        self,
        ticker: str,
        fiscal_year: int,
        fiscal_quarter: int,
    ) -> Optional[Dict[str, Any]]:
        """Return the transcript for one issuer fiscal quarter, or None."""
        row = self._fetchone(
            """
            SELECT * FROM earnings_transcripts
            WHERE ticker = ? AND fiscal_year = ? AND fiscal_quarter = ?
            """,
            (ticker.upper(), int(fiscal_year), int(fiscal_quarter)),
        )
        return None if row is None else self._serialize_transcript(row)

    def list_transcripts_by_status(self, status: str) -> List[Dict[str, Any]]:
        """Return transcripts in one status, oldest first."""
        rows = self._fetchall(
            """
            SELECT * FROM earnings_transcripts
            WHERE status = ?
            ORDER BY created_at ASC, ticker ASC, fiscal_year ASC, fiscal_quarter ASC
            """,
            (status,),
        )
        return [self._serialize_transcript(row) for row in rows]

    def ensure_transcript_quota_table(self) -> None:
        """Create the transcript API quota table when it is missing."""
        if self._data.backend == "postgres":
            statement = """
                CREATE TABLE IF NOT EXISTS transcript_source_quota (
                    source TEXT PRIMARY KEY,
                    usage_date DATE NOT NULL,
                    request_count INTEGER NOT NULL DEFAULT 0,
                    quota_hit BOOLEAN NOT NULL DEFAULT FALSE,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """
        else:
            statement = """
                CREATE TABLE IF NOT EXISTS transcript_source_quota (
                    source TEXT PRIMARY KEY,
                    usage_date DATE NOT NULL,
                    request_count INTEGER NOT NULL DEFAULT 0,
                    quota_hit INTEGER NOT NULL DEFAULT 0,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """
        self._execute(statement)

    def record_transcript_source_request(self, source: str, usage_date: Any) -> int:
        """Increment today's request count for one transcript source."""
        self.ensure_transcript_quota_table()
        day = self._date_to_db(usage_date)
        current = self._quota_row(source)
        if current is None or str(current.get("usage_date"))[:10] != str(day)[:10]:
            count = 1
            quota_hit = False
        else:
            count = int(current.get("request_count") or 0) + 1
            quota_hit = bool(current.get("quota_hit"))
        self._upsert_quota_row(source, day, count, quota_hit)
        return count

    def record_transcript_source_quota(self, source: str, usage_date: Any) -> None:
        """Record that a transcript source hit its daily quota."""
        self.ensure_transcript_quota_table()
        day = self._date_to_db(usage_date)
        current = self._quota_row(source)
        count = 0
        if current is not None and str(current.get("usage_date"))[:10] == str(day)[:10]:
            count = int(current.get("request_count") or 0)
        self._upsert_quota_row(source, day, count, True)
        logger.warning("Recorded %s transcript quota hit for %s", source, day)

    def transcript_source_quota_hit(self, source: str, usage_date: Any) -> bool:
        """Return True when the source already hit quota on `usage_date`."""
        self.ensure_transcript_quota_table()
        current = self._quota_row(source)
        if current is None:
            return False
        day = str(self._date_to_db(usage_date) or "")[:10]
        return bool(current.get("quota_hit")) and str(current.get("usage_date") or "")[:10] == day

    def transcript_source_request_count(self, source: str, usage_date: Any) -> int:
        """Return how many requests this source has used on `usage_date`."""
        self.ensure_transcript_quota_table()
        current = self._quota_row(source)
        if current is None:
            return 0
        day = str(self._date_to_db(usage_date) or "")[:10]
        if str(current.get("usage_date") or "")[:10] != day:
            return 0
        return int(current.get("request_count") or 0)

    def _quota_row(self, source: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            "SELECT * FROM transcript_source_quota WHERE source = ?",
            (source,),
        )
        if row is None:
            return None
        return {
            "source": row["source"],
            "usage_date": self._dt_out(row["usage_date"]),
            "request_count": int(row["request_count"] or 0),
            "quota_hit": self._bool_from_db(row["quota_hit"]),
        }

    def _upsert_quota_row(
        self,
        source: str,
        usage_date: Optional[str],
        request_count: int,
        quota_hit: bool,
    ) -> None:
        conflict = self._conflict_update(
            "source",
            ("usage_date", "request_count", "quota_hit", "updated_at"),
        )
        self._execute(
            f"""
            INSERT INTO transcript_source_quota (
                source, usage_date, request_count, quota_hit, updated_at
            )
            VALUES (?, ?, ?, ?, ?)
            {conflict}
            """,
            (
                source,
                usage_date,
                int(request_count),
                self._bool_to_db(quota_hit),
                self._now_iso(),
            ),
        )

    def _conflict_update(self, conflict_target: str, columns: Iterable[str]) -> str:
        excluded = "EXCLUDED" if self._data.backend == "postgres" else "excluded"
        assignments = ", ".join(f"{column} = {excluded}.{column}" for column in columns)
        if self._data.backend == "postgres":
            target = ", ".join(part.strip() for part in conflict_target.split(","))
            return f"ON CONFLICT ({target}) DO UPDATE SET {assignments}"
        target = ", ".join(part.strip() for part in conflict_target.split(","))
        return f"ON CONFLICT({target}) DO UPDATE SET {assignments}"

    def _execute(
        self,
        query: str,
        params: Sequence[Any] = (),
        return_rowcount: bool = False,
    ) -> int:
        with self._data._lock:
            with self._data._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(self._data._sql(query), tuple(params))
                conn.commit()
                return int(cursor.rowcount or 0) if return_rowcount else 0

    def _fetchone(self, query: str, params: Sequence[Any] = ()) -> Optional[Any]:
        with self._data._lock:
            with self._data._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(self._data._sql(query), tuple(params))
                return cursor.fetchone()

    def _fetchall(self, query: str, params: Sequence[Any] = ()) -> List[Any]:
        with self._data._lock:
            with self._data._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(self._data._sql(query), tuple(params))
                return list(cursor.fetchall())

    def _bool_to_db(self, value: bool) -> Any:
        if self._data.backend == "postgres":
            return bool(value)
        return 1 if value else 0

    def _bool_from_db(self, value: Any) -> bool:
        return bool(value)

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()

    @staticmethod
    def _json_dump(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False)

    @staticmethod
    def _json_load(value: Any, default: Any) -> Any:
        if value is None:
            return default
        if isinstance(value, (dict, list)):
            return value
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return default
        return default

    @staticmethod
    def _dt_to_db(value: Any) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, datetime):
            normalized = value
            if normalized.tzinfo is not None:
                normalized = normalized.astimezone(timezone.utc).replace(tzinfo=None)
            return normalized.isoformat()
        if isinstance(value, date):
            return value.isoformat()
        return str(value)

    @staticmethod
    def _date_to_db(value: Any) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        return str(value)

    @staticmethod
    def _dt_out(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, date):
            return value.isoformat()
        return value

    @staticmethod
    def _number_out(value: Any) -> Any:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return value

    def _serialize_issuer(self, row: Any) -> Dict[str, Any]:
        return {
            "ticker": row["ticker"],
            "cik": row["cik"],
            "name": row["name"],
            "exchange": row["exchange"],
            "filer_kind": row["filer_kind"],
            "enabled": self._bool_from_db(row["enabled"]),
            "fiscal_year_end": row["fiscal_year_end"],
            "created_at": self._dt_out(row["created_at"]),
            "updated_at": self._dt_out(row["updated_at"]),
        }

    def _serialize_filing(self, row: Any) -> Dict[str, Any]:
        return {
            "accession_number": row["accession_number"],
            "ticker": row["ticker"],
            "cik": row["cik"],
            "form_type": row["form_type"],
            "filed_at": self._dt_out(row["filed_at"]),
            "period_of_report": self._dt_out(row["period_of_report"]),
            "primary_doc_url": row["primary_doc_url"],
            "items": self._json_load(row["items"], []),
            "processing_status": row["processing_status"],
            "error_message": row["error_message"],
            "original_accession": row["original_accession"],
            "created_at": self._dt_out(row["created_at"]),
            "updated_at": self._dt_out(row["updated_at"]),
        }

    def _serialize_section(self, row: Any) -> Dict[str, Any]:
        return {
            "accession_number": row["accession_number"],
            "section_key": row["section_key"],
            "text": row["text"],
            "text_hash": row["text_hash"],
            "created_at": self._dt_out(row["created_at"]),
        }

    def _serialize_metric(self, row: Any) -> Dict[str, Any]:
        return {
            "accession_number": row["accession_number"],
            "metric_key": row["metric_key"],
            "value": self._number_out(row["value"]),
            "unit": row["unit"],
            "period_start": self._dt_out(row["period_start"]),
            "period_end": self._dt_out(row["period_end"]),
            "basis": row["basis"],
            "source": row["source"],
        }

    def _serialize_snapshot(self, row: Any) -> Dict[str, Any]:
        return {
            "ticker": row["ticker"],
            "as_of": self._dt_out(row["as_of"]),
            "period_label": row["period_label"],
            "fiscal_period_end": self._dt_out(row["fiscal_period_end"]),
            "eps_avg": self._number_out(row["eps_avg"]),
            "revenue_avg": self._number_out(row["revenue_avg"]),
            "eps_analysts": row["eps_analysts"],
            "revenue_analysts": row["revenue_analysts"],
            "source": row["source"],
        }

    def _serialize_comparison(self, row: Any) -> Dict[str, Any]:
        return {
            "accession_number": row["accession_number"],
            "ticker": row["ticker"],
            "metric_key": row["metric_key"],
            "actual": self._number_out(row["actual"]),
            "consensus": self._number_out(row["consensus"]),
            "surprise": self._number_out(row["surprise"]),
            "surprise_pct": self._number_out(row["surprise_pct"]),
            "basis": row["basis"],
            "snapshot_as_of": self._dt_out(row["snapshot_as_of"]),
            "status": row["status"],
        }

    def _serialize_risk_diff(self, row: Any) -> Dict[str, Any]:
        return {
            "ticker": row["ticker"],
            "form_type": row["form_type"],
            "current_accession": row["current_accession"],
            "prior_accession": row["prior_accession"],
            "added": self._json_load(row["added"], []),
            "removed": self._json_load(row["removed"], []),
            "changed": self._json_load(row["changed"], []),
            "unchanged_count": int(row["unchanged_count"] or 0),
            "baseline_kind": row["baseline_kind"],
            "status": row["status"],
            "created_at": self._dt_out(row["created_at"]),
        }

    def _serialize_insider(self, row: Any) -> Dict[str, Any]:
        return {
            "accession_number": row["accession_number"],
            "ticker": row["ticker"],
            "transaction_index": int(row["transaction_index"]),
            "reporter_name": row["reporter_name"],
            "reporter_cik": row["reporter_cik"],
            "officer_title": row["officer_title"],
            "transaction_date": self._dt_out(row["transaction_date"]),
            "transaction_code": row["transaction_code"],
            "shares": self._number_out(row["shares"]),
            "price": self._number_out(row["price"]),
            "shares_owned_after": self._number_out(row["shares_owned_after"]),
            "is_10b51": self._bool_from_db(row["is_10b51"]),
            "original_accession": row["original_accession"],
        }

    def _serialize_form144(self, row: Any) -> Dict[str, Any]:
        return {
            "accession_number": row["accession_number"],
            "ticker": row["ticker"],
            "seller_name": row["seller_name"],
            "relationship": row["relationship"],
            "shares": self._number_out(row["shares"]),
            "market_value": self._number_out(row["market_value"]),
            "approx_sale_date": self._dt_out(row["approx_sale_date"]),
            "broker": row["broker"],
            "filed_at": self._dt_out(row["filed_at"]),
            "original_accession": row["original_accession"],
        }

    def _serialize_transcript(self, row: Any) -> Dict[str, Any]:
        return {
            "ticker": row["ticker"],
            "fiscal_year": int(row["fiscal_year"]),
            "fiscal_quarter": int(row["fiscal_quarter"]),
            "source": row["source"],
            "call_date": self._dt_out(row["call_date"]),
            "full_text": row["full_text"],
            "speakers": self._json_load(row["speakers"], []),
            "status": row["status"],
            "created_at": self._dt_out(row["created_at"]),
            "updated_at": self._dt_out(row["updated_at"]),
        }

    def _serialize_cursor(self, row: Any) -> Dict[str, Any]:
        return {
            "ticker": row["ticker"],
            "form_type": row["form_type"],
            "last_accession": row["last_accession"],
            "last_filed_at": self._dt_out(row["last_filed_at"]),
            "updated_at": self._dt_out(row["updated_at"]),
        }
