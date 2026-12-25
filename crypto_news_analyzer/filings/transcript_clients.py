"""HTTP clients for Equibles and Alpha Vantage earnings-call transcripts.

Unit tests inject an httpx transport so they never call the live APIs.
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional

import httpx

from ..utils.errors import APIError, AuthError, NetworkError, RateLimitError

logger = logging.getLogger(__name__)

EQUIBLES_BASE = "https://api.equibles.com"
ALPHA_VANTAGE_BASE = "https://www.alphavantage.co/query"
DEFAULT_TIMEOUT_SECONDS = 30.0
EQUIBLES_PAGE_LIMIT = 200
EQUIBLES_DAILY_LIMIT = 100
ALPHA_VANTAGE_DAILY_LIMIT = 25
AV_QUOTA_MARKERS = (
    "rate limit",
    "25 requests per day",
    "thank you for using alpha vantage",
    "api call frequency",
    "standard api rate limit",
)


class TranscriptFetchError(APIError):
    """A transcript source returned no usable call text."""


def load_optional_key(env_name: str, explicit: Optional[str] = None) -> str:
    """Return a stripped API key, or empty when unset."""
    if explicit is not None:
        return str(explicit).strip()
    return os.getenv(env_name, "").strip()


class EquiblesClient:
    """Fetch speaker-labelled earnings-call turns from Equibles."""

    def __init__(
        self,
        api_key: str,
        *,
        transport: Optional[httpx.BaseTransport] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ):
        self.api_key = str(api_key).strip()
        self._transport = transport
        self._timeout = timeout
        self.last_remaining: Optional[int] = None

    def fetch_speakers(
        self,
        ticker: str,
        fiscal_year: int,
        fiscal_quarter: int,
        acquire_page: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        """Return concatenated speaker turns for one fiscal quarter.

        `acquire_page` runs before every page request so a caller can enforce
        and record the daily cap one page at a time.
        """
        if not self.api_key:
            raise AuthError("EQUIBLES_API_KEY is missing", service="equibles")
        turns: List[Dict[str, Any]] = []
        offset = 0
        payload: Dict[str, Any] = {}
        request_count = 0
        while True:
            if acquire_page is not None:
                acquire_page()
            url = (
                f"{EQUIBLES_BASE}/v1/stocks/{ticker}/earnings-calls/"
                f"{int(fiscal_year)}/{int(fiscal_quarter)}/speakers"
            )
            payload, headers = self._get_json(
                url,
                params={"limit": EQUIBLES_PAGE_LIMIT, "offset": offset},
            )
            request_count += 1
            self.last_remaining = _header_int(headers, "X-RateLimit-Remaining")
            page = payload.get("data") or []
            if not isinstance(page, list):
                raise TranscriptFetchError(
                    "Equibles speakers payload is missing a data list",
                    api_name="equibles",
                )
            turns.extend(item for item in page if isinstance(item, dict))
            if not payload.get("hasMore"):
                break
            turn_count = int(payload.get("turnCount") or len(page) or EQUIBLES_PAGE_LIMIT)
            offset += turn_count
            if turn_count <= 0:
                break
        if not turns:
            raise TranscriptFetchError(
                f"Equibles returned no speaker turns for {ticker} {fiscal_year}Q{fiscal_quarter}",
                api_name="equibles",
            )
        speakers = [_equibles_speaker(turn) for turn in turns]
        return {
            "source": "equibles",
            "call_date": _parse_call_date(payload.get("callDate")),
            "speakers": speakers,
            "full_text": _join_turns(speakers),
            "remaining": self.last_remaining,
            "request_count": request_count,
        }

    def _get_json(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> tuple[Dict[str, Any], httpx.Headers]:
        response = _request(
            url,
            transport=self._transport,
            timeout=self._timeout,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
            },
            params=params,
            api_name="equibles",
        )
        if response.status_code in {401, 403}:
            raise AuthError(
                f"Equibles returned HTTP {response.status_code}",
                service="equibles",
                details={"url": url, "status_code": response.status_code},
            )
        if response.status_code == 429:
            daily = _is_daily_quota_response(response)
            raise RateLimitError(
                "Equibles returned 429 Too Many Requests",
                service="equibles",
                retry_after=_header_int(response.headers, "Retry-After"),
                details={"url": url, "daily_quota": daily},
            )
        if response.status_code == 404:
            raise TranscriptFetchError(
                f"Equibles has no transcript for {url}",
                api_name="equibles",
                status_code=404,
            )
        if response.status_code >= 400:
            raise APIError(
                f"Equibles request failed with HTTP {response.status_code}",
                api_name="equibles",
                status_code=response.status_code,
                details={"url": url},
            )
        payload = _json_object(response, "equibles")
        remaining = _header_int(response.headers, "X-RateLimit-Remaining")
        if remaining == 0:
            logger.info("Equibles daily quota is exhausted after this response")
        return payload, response.headers


class AlphaVantageClient:
    """Fetch earnings-call transcripts from Alpha Vantage."""

    def __init__(
        self,
        api_key: str,
        *,
        transport: Optional[httpx.BaseTransport] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ):
        self.api_key = str(api_key).strip()
        self._transport = transport
        self._timeout = timeout

    def fetch_transcript(
        self,
        ticker: str,
        fiscal_year: int,
        fiscal_quarter: int,
    ) -> Dict[str, Any]:
        """Return speaker turns for one fiscal quarter."""
        if not self.api_key:
            raise AuthError("ALPHA_VANTAGE_API_KEY is missing", service="alphavantage")
        quarter = f"{int(fiscal_year)}Q{int(fiscal_quarter)}"
        response = _request(
            ALPHA_VANTAGE_BASE,
            transport=self._transport,
            timeout=self._timeout,
            headers={"Accept": "application/json"},
            params={
                "function": "EARNINGS_CALL_TRANSCRIPT",
                "symbol": ticker,
                "quarter": quarter,
                "apikey": self.api_key,
            },
            api_name="alphavantage",
        )
        if response.status_code == 429:
            raise RateLimitError(
                "Alpha Vantage returned 429 Too Many Requests",
                service="alphavantage",
                details={"daily_quota": True},
            )
        if response.status_code >= 400:
            raise APIError(
                f"Alpha Vantage request failed with HTTP {response.status_code}",
                api_name="alphavantage",
                status_code=response.status_code,
            )
        payload = _json_object(response, "alphavantage")
        quota_message = _alpha_vantage_quota_message(payload)
        if quota_message:
            raise RateLimitError(
                quota_message,
                service="alphavantage",
                details={"daily_quota": True},
            )
        if payload.get("Error Message"):
            raise TranscriptFetchError(
                str(payload.get("Error Message")),
                api_name="alphavantage",
            )
        rows = payload.get("transcript") or []
        if not isinstance(rows, list) or not rows:
            raise TranscriptFetchError(
                f"Alpha Vantage returned no transcript for {ticker} {quarter}",
                api_name="alphavantage",
            )
        speakers = [_alphavantage_speaker(row) for row in rows if isinstance(row, dict)]
        if not speakers:
            raise TranscriptFetchError(
                f"Alpha Vantage transcript for {ticker} {quarter} had no speaker turns",
                api_name="alphavantage",
            )
        return {
            "source": "alphavantage",
            "call_date": None,
            "speakers": speakers,
            "full_text": _join_turns(speakers),
        }


def _request(
    url: str,
    *,
    transport: Optional[httpx.BaseTransport],
    timeout: float,
    headers: Dict[str, str],
    params: Optional[Dict[str, Any]],
    api_name: str,
) -> httpx.Response:
    try:
        with httpx.Client(
            timeout=timeout,
            transport=transport,
            trust_env=False,
            headers=headers,
        ) as client:
            return client.get(url, params=params)
    except httpx.TimeoutException as exc:
        raise NetworkError(f"{api_name} request timed out: {url}") from exc
    except httpx.HTTPError as exc:
        raise NetworkError(f"{api_name} request failed: {url}") from exc


def _json_object(response: httpx.Response, api_name: str) -> Dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise APIError(
            f"{api_name} returned non-JSON content",
            api_name=api_name,
            status_code=response.status_code,
        ) from exc
    if not isinstance(payload, dict):
        raise APIError(
            f"{api_name} returned an unexpected JSON payload",
            api_name=api_name,
            status_code=response.status_code,
        )
    return payload


def _equibles_speaker(turn: Dict[str, Any]) -> Dict[str, Any]:
    name = turn.get("speakerName")
    role = turn.get("speakerRole")
    speaker = name or role or "Unknown"
    return {
        "speaker": speaker,
        "speaker_name": name,
        "speaker_role": role,
        "speaker_index": turn.get("speakerIndex"),
        "text": str(turn.get("text") or ""),
        "start_seconds": turn.get("startSeconds"),
        "end_seconds": turn.get("endSeconds"),
    }


def _alphavantage_speaker(row: Dict[str, Any]) -> Dict[str, Any]:
    speaker = row.get("speaker") or row.get("title") or "Unknown"
    return {
        "speaker": speaker,
        "speaker_name": row.get("speaker"),
        "speaker_role": row.get("title"),
        "text": str(row.get("content") or ""),
        "sentiment": row.get("sentiment"),
    }


def _join_turns(speakers: List[Dict[str, Any]]) -> str:
    lines = []
    for turn in speakers:
        label = str(turn.get("speaker") or "Unknown")
        text = str(turn.get("text") or "").strip()
        if text:
            lines.append(f"{label}: {text}")
    return "\n".join(lines)


def _parse_call_date(value: Any) -> Optional[str]:
    if not value:
        return None
    text = str(value)
    try:
        if "T" in text:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return text[:10]


def _header_int(headers: httpx.Headers, name: str) -> Optional[int]:
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _is_daily_quota_response(response: httpx.Response) -> bool:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    message = ""
    if isinstance(payload, dict):
        error = payload.get("error") or {}
        if isinstance(error, dict):
            message = str(error.get("message") or "")
        else:
            message = str(payload.get("message") or "")
    lowered = message.lower()
    if "parallel" in lowered:
        return False
    remaining = _header_int(response.headers, "X-RateLimit-Remaining")
    if remaining == 0:
        return True
    return "daily" in lowered or "limit exceeded" in lowered or not message


def _alpha_vantage_quota_message(payload: Dict[str, Any]) -> Optional[str]:
    for key in ("Note", "Information", "note", "information"):
        raw = payload.get(key)
        if not raw:
            continue
        text = str(raw)
        lowered = text.lower()
        if any(marker in lowered for marker in AV_QUOTA_MARKERS):
            return text
    return None
