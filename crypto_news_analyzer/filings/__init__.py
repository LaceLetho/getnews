"""SEC filing discovery, persistence, parsing, comparison, and transcripts.

This package polls EDGAR submissions, stores filing metadata, parses
periodic reports, earnings 8-Ks, and Form 4/144, snapshots yfinance
consensus, compares earnings actuals with pre-filing snapshots, diffs
stored risk sections, fetches earnings transcripts, and runs the
ingestion filing stage. Ingestion stays LLM-free.
"""

from .compare import CompareRoundResult, EarningsComparer, load_inline_surprise_pct
from .consensus import ConsensusSnapshotter, SnapshotRoundResult, load_pre_filing_days
from .edgar_client import EdgarClient, load_backfill_days, load_edgar_identity
from .nasdaq_check import NasdaqConsensusChecker
from .parser import FilingParser, ParseRoundResult
from .poller import EdgarPoller, PollRoundResult
from .risk_diff import RiskDiffer, RiskDiffRoundResult
from .stage import (
    FilingIngestionStage,
    FilingStageResult,
    STAGE_ORDER,
    load_filings_enabled,
)
from .transcripts import TranscriptFetcher, TranscriptRoundResult
from .yfinance_client import YFinanceConsensusClient

__all__ = [
    "CompareRoundResult",
    "ConsensusSnapshotter",
    "EarningsComparer",
    "EdgarClient",
    "EdgarPoller",
    "FilingIngestionStage",
    "FilingParser",
    "FilingStageResult",
    "NasdaqConsensusChecker",
    "ParseRoundResult",
    "PollRoundResult",
    "RiskDiffer",
    "RiskDiffRoundResult",
    "STAGE_ORDER",
    "SnapshotRoundResult",
    "TranscriptFetcher",
    "TranscriptRoundResult",
    "YFinanceConsensusClient",
    "load_backfill_days",
    "load_edgar_identity",
    "load_filings_enabled",
    "load_inline_surprise_pct",
    "load_pre_filing_days",
]
