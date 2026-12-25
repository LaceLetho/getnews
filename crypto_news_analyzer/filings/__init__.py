"""SEC filing discovery, persistence, parsing, consensus comparison, and risk diffs.

This package polls EDGAR submissions, stores filing metadata, parses
periodic reports, earnings 8-Ks, and Form 4/144, snapshots yfinance
consensus, compares earnings actuals with pre-filing snapshots,
diffs stored risk sections, and fetches earnings transcripts.
Ingestion wiring lands in a later stage.
"""

from .compare import CompareRoundResult, EarningsComparer, load_inline_surprise_pct
from .consensus import ConsensusSnapshotter, SnapshotRoundResult, load_pre_filing_days
from .edgar_client import EdgarClient, load_backfill_days, load_edgar_identity
from .nasdaq_check import NasdaqConsensusChecker
from .parser import FilingParser, ParseRoundResult
from .poller import EdgarPoller, PollRoundResult
from .risk_diff import RiskDiffer, RiskDiffRoundResult
from .transcripts import TranscriptFetcher, TranscriptRoundResult
from .yfinance_client import YFinanceConsensusClient

__all__ = [
    "CompareRoundResult",
    "ConsensusSnapshotter",
    "EarningsComparer",
    "EdgarClient",
    "EdgarPoller",
    "FilingParser",
    "NasdaqConsensusChecker",
    "ParseRoundResult",
    "PollRoundResult",
    "RiskDiffer",
    "RiskDiffRoundResult",
    "SnapshotRoundResult",
    "TranscriptFetcher",
    "TranscriptRoundResult",
    "YFinanceConsensusClient",
    "load_backfill_days",
    "load_edgar_identity",
    "load_inline_surprise_pct",
    "load_pre_filing_days",
]
