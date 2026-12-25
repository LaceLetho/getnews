"""Ingestion filing stage: poll, parse, snapshot, compare, diff, and fetch transcripts.

This stage stays LLM-free. One issuer or filing failure does not stop the rest
of the round. Missing `EDGAR_IDENTITY` skips SEC poll and parse so later
local stages can still run on already stored rows.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..storage.filing_repository import FilingRepository
from ..utils.errors import AuthError, ConfigError, RateLimitError
from .compare import CompareRoundResult, EarningsComparer
from .consensus import ConsensusSnapshotter, SnapshotRoundResult
from .edgar_client import EdgarClient, load_backfill_days, load_edgar_identity
from .nasdaq_check import NasdaqConsensusChecker
from .parser import FilingParser, ParseRoundResult
from .poller import EdgarPoller, PollRoundResult
from .risk_diff import RiskDiffer, RiskDiffRoundResult
from .transcripts import TranscriptFetcher, TranscriptRoundResult
from .yfinance_client import YFinanceConsensusClient

logger = logging.getLogger(__name__)

FILINGS_DISABLED_VALUES = frozenset({"0", "false", "no", "off", "n"})
STAGE_ORDER = (
    "poll",
    "parse",
    "snapshot",
    "compare",
    "risk_diff",
    "transcripts",
)


def load_filings_enabled(explicit: Optional[bool] = None) -> bool:
    """Return whether the filing ingestion stage should run. Default is true."""
    if explicit is not None:
        return bool(explicit)
    raw = os.getenv("FILINGS_ENABLED", "true").strip().lower()
    if not raw:
        return True
    return raw not in FILINGS_DISABLED_VALUES


def skipped_filing_metadata(*, enabled: bool, reason: str) -> Dict[str, Any]:
    """Build metadata for a filing round that did not run."""
    return {
        "filings_enabled": enabled,
        "filings": 0,
        "transcripts": 0,
        "comparisons": 0,
        "filings_skip_reason": reason,
    }


@dataclass
class FilingStageResult:
    """Counts from one filing ingestion round."""

    enabled: bool = True
    filings: int = 0
    filings_parsed: int = 0
    filings_parse_failed: int = 0
    transcripts: int = 0
    transcripts_missing: int = 0
    comparisons: int = 0
    snapshots: int = 0
    risk_diffs: int = 0
    issuer_errors: int = 0
    identity_error: Optional[str] = None
    rate_limited: bool = False
    errors: List[str] = field(default_factory=list)
    stage_order: List[str] = field(default_factory=lambda: list(STAGE_ORDER))

    def to_metadata(self) -> Dict[str, Any]:
        """Return the `IngestionJob.metadata` payload for this round."""
        payload: Dict[str, Any] = {
            "filings_enabled": self.enabled,
            "filings": self.filings,
            "filings_parsed": self.filings_parsed,
            "filings_parse_failed": self.filings_parse_failed,
            "transcripts": self.transcripts,
            "transcripts_missing": self.transcripts_missing,
            "comparisons": self.comparisons,
            "snapshots": self.snapshots,
            "risk_diffs": self.risk_diffs,
            "filing_issuer_errors": self.issuer_errors,
            "filing_rate_limited": self.rate_limited,
            "filing_stage_order": list(self.stage_order),
        }
        if self.identity_error:
            payload["filing_identity_error"] = self.identity_error
        if self.errors:
            payload["filing_errors"] = list(self.errors)
        return payload


class FilingIngestionStage:
    """Run one LLM-free filing ingestion round for enabled issuers."""

    def __init__(
        self,
        repository: FilingRepository,
        *,
        edgar_client: Optional[EdgarClient] = None,
        yfinance_client: Optional[YFinanceConsensusClient] = None,
        nasdaq_checker: Optional[NasdaqConsensusChecker] = None,
        enable_nasdaq_check: bool = True,
        poller: Optional[EdgarPoller] = None,
        parser: Optional[FilingParser] = None,
        snapshotter: Optional[ConsensusSnapshotter] = None,
        comparer: Optional[EarningsComparer] = None,
        risk_differ: Optional[RiskDiffer] = None,
        transcript_fetcher: Optional[TranscriptFetcher] = None,
        backfill_days: Optional[int] = None,
        enabled: Optional[bool] = None,
    ):
        self._repository = repository
        self._enabled = load_filings_enabled(enabled)
        self._backfill_days = backfill_days
        self._edgar_client = edgar_client
        self._yfinance_client = yfinance_client
        self._nasdaq_checker = nasdaq_checker
        self._enable_nasdaq_check = enable_nasdaq_check
        self._poller = poller
        self._parser = parser
        self._snapshotter = snapshotter
        self._comparer = comparer
        self._risk_differ = risk_differ
        self._transcript_fetcher = transcript_fetcher

    @classmethod
    def from_data_manager(cls, data_manager: Any, **kwargs: Any) -> "FilingIngestionStage":
        """Build a stage against the shared DataManager filing tables."""
        repository = FilingRepository(data_manager)
        repository.bootstrap_issuers_if_empty()
        return cls(repository, **kwargs)

    def run(self) -> FilingStageResult:
        """Poll, parse, snapshot, compare, diff, and fetch transcripts."""
        result = FilingStageResult(enabled=self._enabled)
        if not self._enabled:
            logger.info("Filing ingestion skipped because FILINGS_ENABLED is false")
            return result

        self._repository.bootstrap_issuers_if_empty()
        edgar_client = self._resolve_edgar_client(result)
        if edgar_client is not None:
            self._run_poll(edgar_client, result)
            self._run_parse(edgar_client, result)
        self._run_snapshot(result)
        self._run_compare(result)
        self._run_risk_diff(result)
        self._run_transcripts(result)
        logger.info(
            "Filing ingestion round complete filings=%s parsed=%s comparisons=%s "
            "transcripts=%s risk_diffs=%s",
            result.filings,
            result.filings_parsed,
            result.comparisons,
            result.transcripts,
            result.risk_diffs,
        )
        return result

    def _resolve_edgar_client(self, result: FilingStageResult) -> Optional[EdgarClient]:
        if self._edgar_client is not None:
            return self._edgar_client
        try:
            load_edgar_identity()
            load_backfill_days(self._backfill_days)
            self._edgar_client = EdgarClient.from_env()
            return self._edgar_client
        except ConfigError as exc:
            result.identity_error = str(exc)
            result.errors.append(str(exc))
            logger.error("Filing poll and parse skipped: %s", exc)
            return None

    def _run_poll(self, client: EdgarClient, result: FilingStageResult) -> None:
        poller = self._poller or EdgarPoller(
            self._repository,
            client,
            backfill_days=self._backfill_days,
        )
        try:
            poll_result: PollRoundResult = poller.poll_enabled_issuers()
        except (AuthError, RateLimitError) as exc:
            self._record_sec_limit(result, exc)
            return
        except Exception as exc:
            result.errors.append(f"poll: {exc}")
            logger.exception("Filing poll stage failed: %s", exc)
            return
        result.filings = poll_result.inserted
        result.issuer_errors += poll_result.issuer_errors
        if poll_result.identity_error:
            result.identity_error = poll_result.identity_error
        if poll_result.rate_limited:
            result.rate_limited = True

    def _run_parse(self, client: EdgarClient, result: FilingStageResult) -> None:
        parser = self._parser or FilingParser(self._repository, client)
        try:
            parse_result: ParseRoundResult = parser.parse_pending_filings()
        except (AuthError, RateLimitError) as exc:
            self._record_sec_limit(result, exc)
            return
        except Exception as exc:
            result.errors.append(f"parse: {exc}")
            logger.exception("Filing parse stage failed: %s", exc)
            return
        result.filings_parsed = parse_result.processed
        result.filings_parse_failed = parse_result.failed

    def _run_snapshot(self, result: FilingStageResult) -> None:
        try:
            snapshotter = self._snapshotter or ConsensusSnapshotter(
                self._repository,
                self._yfinance_client or YFinanceConsensusClient(),
                nasdaq_checker=self._resolve_nasdaq_checker(),
            )
            snapshot_result: SnapshotRoundResult = snapshotter.snapshot_enabled_issuers()
        except Exception as exc:
            result.errors.append(f"snapshot: {exc}")
            logger.exception("Consensus snapshot stage failed: %s", exc)
            return
        result.snapshots = snapshot_result.snapshotted
        if snapshot_result.rate_limited:
            result.rate_limited = True

    def _run_compare(self, result: FilingStageResult) -> None:
        try:
            comparer = self._comparer or EarningsComparer(self._repository)
            compare_result: CompareRoundResult = comparer.compare_processed_filings()
        except Exception as exc:
            result.errors.append(f"compare: {exc}")
            logger.exception("Earnings comparison stage failed: %s", exc)
            return
        result.comparisons = compare_result.compared

    def _run_risk_diff(self, result: FilingStageResult) -> None:
        try:
            differ = self._risk_differ or RiskDiffer(self._repository)
            diff_result: RiskDiffRoundResult = differ.diff_processed_filings()
        except Exception as exc:
            result.errors.append(f"risk_diff: {exc}")
            logger.exception("Risk diff stage failed: %s", exc)
            return
        result.risk_diffs = diff_result.stored

    def _run_transcripts(self, result: FilingStageResult) -> None:
        try:
            fetcher = self._transcript_fetcher or TranscriptFetcher(self._repository)
            transcript_result: TranscriptRoundResult = fetcher.fetch_missing_transcripts()
        except Exception as exc:
            result.errors.append(f"transcripts: {exc}")
            logger.exception("Transcript fetch stage failed: %s", exc)
            return
        result.transcripts = transcript_result.fetched
        result.transcripts_missing = transcript_result.missing

    def _resolve_nasdaq_checker(self) -> Optional[NasdaqConsensusChecker]:
        if self._nasdaq_checker is not None:
            return self._nasdaq_checker
        if not self._enable_nasdaq_check:
            return None
        return NasdaqConsensusChecker()

    def _record_sec_limit(self, result: FilingStageResult, exc: Exception) -> None:
        if isinstance(exc, AuthError):
            result.identity_error = str(exc)
            logger.error("SEC identity rejected during filing stage: %s", exc)
        else:
            result.rate_limited = True
            logger.warning("SEC rate limited during filing stage: %s", exc)
        result.errors.append(str(exc))
