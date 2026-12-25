"""SEC filing discovery and persistence helpers.

This package polls EDGAR submissions and stores filing metadata. Form parsers,
consensus comparison, and ingestion wiring land in later stages.
"""

from .edgar_client import EdgarClient, load_backfill_days, load_edgar_identity
from .poller import EdgarPoller, PollRoundResult

__all__ = [
    "EdgarClient",
    "EdgarPoller",
    "PollRoundResult",
    "load_backfill_days",
    "load_edgar_identity",
]
