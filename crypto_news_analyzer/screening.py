"""Screening-run metrics, source attachment, and evaluation summaries."""

from __future__ import annotations

import hashlib
from typing import Any, Dict, Iterable, List, Sequence, Set
from uuid import uuid4

from .watchlist import WatchlistSnapshot


def compute_screening_metrics(
    input_count: int,
    event_count: int,
    cited_input_ids: Sequence[str],
    *,
    failed_batch_count: int = 0,
    complete: bool = True,
) -> Dict[str, Any]:
    """Compute compression rate and source coverage for one screening run.

    Empty input has no rate. Incomplete runs keep their observed rates for
    review but are excluded from normal evaluation. Coverage is not a miss rate.
    """
    distinct_cited = {item_id for item_id in cited_input_ids if item_id}
    if input_count <= 0:
        compression_rate = None
        source_coverage = None
    else:
        compression_rate = 1 - (event_count / input_count)
        source_coverage = len(distinct_cited) / input_count

    counted_as_evaluation = bool(complete and failed_batch_count == 0 and input_count > 0)
    return {
        "input_count": input_count,
        "event_count": event_count,
        "compression_rate": compression_rate,
        "source_coverage": source_coverage,
        "complete": complete and failed_batch_count == 0,
        "counted_as_evaluation": counted_as_evaluation,
        "cited_input_ids": sorted(distinct_cited),
    }


def attach_source_item_ids(events: Sequence[Any], content_items: Sequence[Any]) -> List[Any]:
    """Fill missing event source IDs from the analysis input, preferring existing IDs."""
    items_by_url: Dict[str, List[str]] = {}
    known_ids = set()
    for item in content_items:
        item_id = getattr(item, "id", None)
        url = getattr(item, "url", None)
        if isinstance(item_id, str) and item_id:
            known_ids.add(item_id)
        if isinstance(url, str) and url and isinstance(item_id, str) and item_id:
            items_by_url.setdefault(url, []).append(item_id)

    attached: List[Any] = []
    for event in events:
        existing = [
            item_id
            for item_id in list(getattr(event, "source_item_ids", None) or [])
            if isinstance(item_id, str) and item_id in known_ids
        ]
        if existing:
            event.source_item_ids = _unique(existing)
            attached.append(event)
            continue

        resolved_ids: List[str] = []
        for url in list(getattr(event, "source", None) or []):
            if not isinstance(url, str):
                continue
            for item_id in items_by_url.get(url, []):
                if item_id not in resolved_ids:
                    resolved_ids.append(item_id)
        event.source_item_ids = resolved_ids
        attached.append(event)
    return attached


def collect_cited_input_ids(events: Sequence[Any]) -> List[str]:
    """Return distinct cited input IDs in first-seen order."""
    cited: List[str] = []
    for event in events:
        for item_id in list(getattr(event, "source_item_ids", None) or []):
            if isinstance(item_id, str) and item_id and item_id not in cited:
                cited.append(item_id)
    return cited


def event_records(events: Sequence[Any]) -> List[Dict[str, Any]]:
    """Return reviewable event titles and source IDs without news bodies."""
    records: List[Dict[str, Any]] = []
    for event in events:
        records.append(
            {
                "title": str(getattr(event, "title", "") or ""),
                "source_ids": list(getattr(event, "source_item_ids", None) or []),
            }
        )
    return records


def watchlist_snapshot_payload(snapshot: WatchlistSnapshot) -> Dict[str, Any]:
    """Serialize a task watchlist snapshot for screening-run storage."""
    return {
        "version": snapshot.version,
        "items": [item.to_dict() for item in snapshot.items],
    }


def template_summary_from_text(text: str, needs_review: bool) -> Dict[str, Any]:
    """Build a compact template summary without storing the prompt body."""
    encoded = text.encode("utf-8")
    return {
        "needs_review": needs_review,
        "char_count": len(text),
        "sha256": hashlib.sha256(encoded).hexdigest(),
    }


def new_screening_run_id() -> str:
    """Return a unique screening-run identifier."""
    return uuid4().hex


def format_screening_rate_value(value: Any) -> str:
    """Format one stored rate for Telegram, or mark it unavailable."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "不可用"
    return f"{value * 100:.1f}%"


def format_screening_rate_lines(
    compression_rate: Any = None,
    source_coverage: Any = None,
) -> str:
    """Return the two Chinese screening-rate lines shown after analysis."""
    return (
        f"压缩率: {format_screening_rate_value(compression_rate)}\n"
        f"原文覆盖率: {format_screening_rate_value(source_coverage)}"
    )


def summarize_evaluation_runs(runs: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Average rates over complete runs only. Coverage is not treated as miss rate."""
    counted = [run for run in runs if run.get("counted_as_evaluation")]
    if not counted:
        return {
            "evaluation_count": 0,
            "average_compression_rate": None,
            "average_source_coverage": None,
        }

    compression_values = [
        run["compression_rate"]
        for run in counted
        if isinstance(run.get("compression_rate"), (int, float))
    ]
    coverage_values = [
        run["source_coverage"]
        for run in counted
        if isinstance(run.get("source_coverage"), (int, float))
    ]
    return {
        "evaluation_count": len(counted),
        "average_compression_rate": (
            sum(compression_values) / len(compression_values) if compression_values else None
        ),
        "average_source_coverage": (
            sum(coverage_values) / len(coverage_values) if coverage_values else None
        ),
    }


def _unique(values: Sequence[str]) -> List[str]:
    seen: Set[str] = set()
    ordered: List[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return ordered
