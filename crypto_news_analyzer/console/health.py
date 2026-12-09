"""Classify datasource crawl health from stored crawl_status rows."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from ..models import CrawlStatus

STATUS_OK = "ok"
STATUS_EMPTY = "empty"
STATUS_UNSTABLE = "unstable"
STATUS_DOWN = "down"
STATUS_UNKNOWN = "unknown"

STATUS_LABELS = {
    STATUS_OK: "正常",
    STATUS_EMPTY: "空结果",
    STATUS_UNSTABLE: "不稳定",
    STATUS_DOWN: "失效",
    STATUS_UNKNOWN: "尚无记录",
}

_STATUS_ORDER = {
    STATUS_DOWN: 0,
    STATUS_UNSTABLE: 1,
    STATUS_EMPTY: 2,
    STATUS_UNKNOWN: 3,
    STATUS_OK: 4,
}

DEFAULT_CADENCE = timedelta(hours=2)
MAX_ERROR_RATIO = 0.2
EMPTY_SUCCESS_STREAK = 3


@dataclass(frozen=True)
class SourceAttempt:
    source_type: str
    source_name: str
    status: str
    item_count: int
    error_message: Optional[str]
    execution_time: datetime


@dataclass(frozen=True)
class SourceHealth:
    source_type: str
    name: str
    status: str
    last_status: Optional[str]
    last_attempt_at: Optional[datetime]
    last_success_at: Optional[datetime]
    last_error_at: Optional[datetime]
    last_error: Optional[str]
    last_item_count: Optional[int]
    last_ingested_at: Optional[datetime]
    attempt_count: int
    error_count: int
    published_item_count: int = 0

    @property
    def label(self) -> str:
        return STATUS_LABELS[self.status]


def estimate_cadence(execution_times: Sequence[datetime]) -> timedelta:
    """Median gap between crawl runs. Fewer than two gaps falls back to 2 hours."""
    unique_times = sorted({_as_naive_utc(item) for item in execution_times})
    if len(unique_times) < 3:
        return DEFAULT_CADENCE

    gaps = [
        (unique_times[index + 1] - unique_times[index]).total_seconds()
        for index in range(len(unique_times) - 1)
    ]
    positive_gaps = sorted(gap for gap in gaps if gap > 0)
    if not positive_gaps:
        return DEFAULT_CADENCE
    return timedelta(seconds=positive_gaps[len(positive_gaps) // 2])


def classify_source_health(
    datasources: Sequence[Tuple[str, str]],
    crawl_statuses: Sequence[CrawlStatus],
    content_activity: Dict[Tuple[str, str], datetime],
    now: datetime,
    published_counts: Optional[Dict[Tuple[str, str], int]] = None,
) -> List[SourceHealth]:
    """Classify each configured datasource from crawl attempts in the given window.

    A source with attempts whose latest run is older than twice the recent crawl
    cadence is 失效: it is no longer being crawled on schedule. REST sources stay
    尚无记录 until a crawl writes rest_results.
    """
    current = _as_naive_utc(now)
    counts = published_counts or {}
    attempts = _flatten_attempts(crawl_statuses)
    grouped: Dict[Tuple[str, str], List[SourceAttempt]] = {}
    for attempt in attempts:
        grouped.setdefault((attempt.source_type, attempt.source_name), []).append(attempt)

    cadence = estimate_cadence([status.execution_time for status in crawl_statuses])
    fresh_after = current - (cadence * 2)
    rows: List[SourceHealth] = []

    for source_type, name in datasources:
        key = (source_type, name)
        rows.append(
            _classify_attempts(
                source_type=source_type,
                name=name,
                attempts=grouped.get(key, []),
                fresh_after=fresh_after,
                last_ingested_at=content_activity.get(key),
                published_item_count=counts.get(key, 0),
            )
        )

    rows.sort(key=lambda item: (_STATUS_ORDER[item.status], item.source_type, item.name))
    return rows


def _classify_attempts(
    source_type: str,
    name: str,
    attempts: Sequence[SourceAttempt],
    fresh_after: datetime,
    last_ingested_at: Optional[datetime],
    published_item_count: int = 0,
) -> SourceHealth:
    ordered = sorted(attempts, key=lambda item: item.execution_time, reverse=True)
    successes = [item for item in ordered if item.status == "success"]
    errors = [item for item in ordered if item.status == "error"]
    latest = ordered[0] if ordered else None
    last_success = successes[0] if successes else None
    last_error = errors[0] if errors else None
    ingested_at = _as_naive_utc(last_ingested_at) if last_ingested_at else None

    if latest is None:
        status = STATUS_UNKNOWN
    elif not successes or latest.execution_time < fresh_after:
        status = STATUS_DOWN
    elif (
        latest.status == "success"
        and _error_ratio(ordered) <= MAX_ERROR_RATIO
        and _is_consecutive_empty(ordered)
    ):
        status = STATUS_EMPTY
    elif latest.status == "success" and _error_ratio(ordered) <= MAX_ERROR_RATIO:
        status = STATUS_OK
    else:
        status = STATUS_UNSTABLE

    return SourceHealth(
        source_type=source_type,
        name=name,
        status=status,
        last_status=latest.status if latest else None,
        last_attempt_at=latest.execution_time if latest else None,
        last_success_at=last_success.execution_time if last_success else None,
        last_error_at=last_error.execution_time if last_error else None,
        last_error=last_error.error_message if last_error else None,
        last_item_count=latest.item_count if latest else None,
        last_ingested_at=ingested_at,
        attempt_count=len(ordered),
        error_count=len(errors),
        published_item_count=published_item_count,
    )


def _is_consecutive_empty(attempts: Sequence[SourceAttempt]) -> bool:
    if len(attempts) < EMPTY_SUCCESS_STREAK:
        return False
    return all(
        item.status == "success" and item.item_count == 0
        for item in attempts[:EMPTY_SUCCESS_STREAK]
    )


def _error_ratio(attempts: Sequence[SourceAttempt]) -> float:
    if not attempts:
        return 0.0
    errors = sum(1 for item in attempts if item.status == "error")
    return errors / len(attempts)


def _flatten_attempts(crawl_statuses: Sequence[CrawlStatus]) -> List[SourceAttempt]:
    attempts: List[SourceAttempt] = []
    for status in crawl_statuses:
        execution_time = _as_naive_utc(status.execution_time)
        grouped_results = (
            ("rss", status.rss_results),
            ("x", status.x_results),
            ("rest_api", status.rest_results or []),
        )
        for source_type, results in grouped_results:
            for result in results:
                attempts.append(
                    SourceAttempt(
                        source_type=source_type,
                        source_name=result.source_name,
                        status=result.status,
                        item_count=result.item_count,
                        error_message=result.error_message,
                        execution_time=execution_time,
                    )
                )
    return attempts


def _as_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)
