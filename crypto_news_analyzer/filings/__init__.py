"""SEC filing discovery, persistence, parsing, and consensus comparison.

This package polls EDGAR submissions, stores filing metadata, parses
periodic reports, earnings 8-Ks, and Form 4/144, snapshots yfinance
consensus, and compares earnings actuals with pre-filing snapshots.
Risk diffs and ingestion wiring land in later stages.
"""

from .compare import CompareRoundResult, EarningsComparer, load_inline_surprise_pct
from .consensus import ConsensusSnapshotter, SnapshotRoundResult, load_pre_filing_days
from .edgar_client import EdgarClient, load_backfill_days, load_edgar_identity
from .nasdaq_check import NasdaqConsensusChecker
from .parser import FilingParser, ParseRoundResult
from .poller import EdgarPoller, PollRoundResult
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
    "SnapshotRoundResult",
    "YFinanceConsensusClient",
    "load_backfill_days",
    "load_edgar_identity",
    "load_inline_surprise_pct",
    "load_pre_filing_days",
]
