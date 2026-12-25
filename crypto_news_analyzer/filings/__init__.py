"""SEC filing discovery, persistence, and form parsing helpers.

This package polls EDGAR submissions, stores filing metadata, and parses
periodic reports, earnings 8-Ks, and Form 4/144. Consensus comparison, risk
diffs, and ingestion wiring land in later stages.
"""

from .edgar_client import EdgarClient, load_backfill_days, load_edgar_identity
from .parser import FilingParser, ParseRoundResult
from .poller import EdgarPoller, PollRoundResult

__all__ = [
    "EdgarClient",
    "EdgarPoller",
    "FilingParser",
    "ParseRoundResult",
    "PollRoundResult",
    "load_backfill_days",
    "load_edgar_identity",
]
