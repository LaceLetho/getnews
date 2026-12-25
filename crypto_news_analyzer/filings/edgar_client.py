"""Rate-limited SEC EDGAR HTTP client.

Requests send `EDGAR_IDENTITY` as User-Agent and stay at or below 10 requests
per second. Unit tests inject an httpx transport so they never call live SEC.
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Callable, Dict, Optional

import httpx

from ..utils.errors import APIError, AuthError, ConfigError, NetworkError, RateLimitError

logger = logging.getLogger(__name__)

SEC_DATA_BASE = "https://data.sec.gov"
DEFAULT_TIMEOUT_SECONDS = 30.0
SEC_MAX_REQUESTS_PER_SECOND = 10
DEFAULT_BACKFILL_DAYS = 90
IDENTITY_PATTERN = re.compile(r"^.+\s+\S+@\S+\.\S+$")


def load_edgar_identity(explicit: Optional[str] = None) -> str:
    """Return a validated EDGAR identity string.

    Args:
        explicit: Optional identity override. When omitted, `EDGAR_IDENTITY`
            is read from the environment.

    Returns:
        Identity in `Name email@domain` form.

    Raises:
        ConfigError: If the identity is missing or malformed.
    """
    identity = (explicit if explicit is not None else os.getenv("EDGAR_IDENTITY", "")).strip()
    if not identity:
        raise ConfigError(
            "EDGAR_IDENTITY is required and must use the form 'Name email@domain'",
            config_field="EDGAR_IDENTITY",
        )
    if not IDENTITY_PATTERN.match(identity):
        raise ConfigError(
            "EDGAR_IDENTITY must use the form 'Name email@domain'",
            config_field="EDGAR_IDENTITY",
        )
    return identity


def load_backfill_days(explicit: Optional[int] = None) -> int:
    """Return the 8-K / Form 4 / Form 144 backfill window in days."""
    if explicit is not None:
        days = int(explicit)
    else:
        raw = os.getenv("FILING_BACKFILL_DAYS", str(DEFAULT_BACKFILL_DAYS)).strip()
        try:
            days = int(raw)
        except ValueError as exc:
            raise ConfigError(
                "FILING_BACKFILL_DAYS must be a positive integer",
                config_field="FILING_BACKFILL_DAYS",
            ) from exc
    if days <= 0:
        raise ConfigError(
            "FILING_BACKFILL_DAYS must be a positive integer",
            config_field="FILING_BACKFILL_DAYS",
        )
    return days


def submissions_url(cik: str) -> str:
    """Return the company submissions JSON URL for a CIK."""
    return f"{SEC_DATA_BASE}/submissions/CIK{normalize_cik(cik)}.json"


def extra_submissions_url(filename: str) -> str:
    """Return the URL for an additional submissions page."""
    return f"{SEC_DATA_BASE}/submissions/{filename.lstrip('/')}"


def companyfacts_url(cik: str) -> str:
    """Return the XBRL companyfacts JSON URL for a CIK."""
    return f"{SEC_DATA_BASE}/api/xbrl/companyfacts/CIK{normalize_cik(cik)}.json"


def accession_directory_url(cik: str, accession_number: str) -> str:
    """Return the Archives directory URL for one accession."""
    accession_path = str(accession_number).replace("-", "")
    return f"https://www.sec.gov/Archives/edgar/data/{cik_path_id(cik)}/{accession_path}/"


def filing_index_url(cik: str, accession_number: str) -> str:
    """Return the Archives `index.json` URL for one accession."""
    return f"{accession_directory_url(cik, accession_number)}index.json"


def normalize_cik(cik: str) -> str:
    """Pad a CIK to the 10-digit EDGAR form."""
    digits = "".join(ch for ch in str(cik) if ch.isdigit())
    if not digits:
        raise ConfigError("CIK must contain digits", config_field="cik")
    return digits.zfill(10)


def cik_path_id(cik: str) -> str:
    """Return the Archives path CIK without leading zeros."""
    return str(int(normalize_cik(cik)))


class RateLimiter:
    """Simple spacing limiter that keeps SEC traffic at or below 10 req/s."""

    def __init__(
        self,
        max_per_second: float = SEC_MAX_REQUESTS_PER_SECOND,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        if max_per_second <= 0:
            raise ValueError("max_per_second must be positive")
        self.min_interval = 1.0 / float(max_per_second)
        self._sleeper = sleeper
        self._clock = clock
        self._last_request_at: Optional[float] = None

    def wait(self) -> None:
        """Sleep just long enough to honor the configured request spacing."""
        now = self._clock()
        if self._last_request_at is not None:
            elapsed = now - self._last_request_at
            remaining = self.min_interval - elapsed
            if remaining > 0:
                self._sleeper(remaining)
        self._last_request_at = self._clock()


class EdgarClient:
    """HTTP client for data.sec.gov submissions endpoints."""

    def __init__(
        self,
        identity: str,
        *,
        transport: Optional[httpx.BaseTransport] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        max_requests_per_second: float = SEC_MAX_REQUESTS_PER_SECOND,
        max_429_retries: int = 3,
        backoff_base_seconds: float = 1.0,
        backoff_max_seconds: float = 8.0,
    ):
        self.identity = load_edgar_identity(identity)
        self._transport = transport
        self._timeout = timeout
        self._sleeper = sleeper
        self._max_429_retries = max_429_retries
        self._backoff_base_seconds = backoff_base_seconds
        self._backoff_max_seconds = backoff_max_seconds
        self._rate_limiter = RateLimiter(
            max_per_second=max_requests_per_second,
            sleeper=sleeper,
            clock=clock,
        )

    @classmethod
    def from_env(cls, **kwargs: Any) -> "EdgarClient":
        """Build a client from `EDGAR_IDENTITY`."""
        return cls(load_edgar_identity(), **kwargs)

    def fetch_company_submissions(self, cik: str) -> Dict[str, Any]:
        """Fetch `submissions/CIK##########.json` for one issuer."""
        return self.get_json(submissions_url(cik))

    def fetch_extra_submissions(self, filename: str) -> Dict[str, Any]:
        """Fetch one additional submissions page listed under filings.files."""
        return self.get_json(extra_submissions_url(filename))

    def fetch_companyfacts(self, cik: str) -> Dict[str, Any]:
        """Fetch `api/xbrl/companyfacts/CIK##########.json` for one issuer."""
        return self.get_json(companyfacts_url(cik))

    def fetch_filing_index(self, cik: str, accession_number: str) -> Dict[str, Any]:
        """Fetch the Archives index for one accession."""
        return self.get_json(filing_index_url(cik, accession_number))

    def get_json(self, url: str) -> Dict[str, Any]:
        """GET a JSON document from SEC, honoring identity and rate limits."""
        response = self._request(url, accept="application/json")
        try:
            payload = response.json()
        except ValueError as exc:
            raise APIError(
                f"SEC returned non-JSON content for {url}",
                api_name="edgar",
                status_code=response.status_code,
            ) from exc
        if not isinstance(payload, dict):
            raise APIError(
                f"SEC returned an unexpected JSON payload for {url}",
                api_name="edgar",
                status_code=response.status_code,
            )
        return payload

    def get_text(self, url: str) -> str:
        """GET an HTML, XML, or text document from SEC."""
        response = self._request(url, accept="*/*")
        return response.text

    def _request(self, url: str, accept: str = "application/json") -> httpx.Response:
        attempt = 0
        while True:
            self._rate_limiter.wait()
            try:
                with httpx.Client(
                    timeout=self._timeout,
                    transport=self._transport,
                    trust_env=False,
                    headers={
                        "User-Agent": self.identity,
                        "Accept": accept,
                    },
                ) as client:
                    response = client.get(url)
            except httpx.TimeoutException as exc:
                raise NetworkError(f"SEC request timed out: {url}") from exc
            except httpx.HTTPError as exc:
                raise NetworkError(f"SEC request failed: {url}") from exc

            if response.status_code == 403:
                logger.error("SEC returned 403 for %s; check EDGAR_IDENTITY", url)
                raise AuthError(
                    "SEC returned 403 Forbidden; check EDGAR_IDENTITY User-Agent",
                    service="edgar",
                    details={"url": url, "status_code": 403},
                )
            if response.status_code == 429:
                if attempt >= self._max_429_retries:
                    logger.warning("SEC returned 429 for %s after retries", url)
                    raise RateLimitError(
                        "SEC returned 429 Too Many Requests; defer remaining issuers",
                        service="edgar",
                        details={"url": url, "status_code": 429},
                    )
                delay = self._retry_delay(response, attempt)
                logger.warning(
                    "SEC returned 429 for %s; backing off %.2fs (attempt %s)",
                    url,
                    delay,
                    attempt + 1,
                )
                self._sleeper(delay)
                attempt += 1
                continue
            if response.status_code >= 400:
                raise APIError(
                    f"SEC request failed with HTTP {response.status_code} for {url}",
                    api_name="edgar",
                    status_code=response.status_code,
                    details={"url": url},
                )
            return response

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After")
        exponential = min(
            self._backoff_base_seconds * (2**attempt),
            self._backoff_max_seconds,
        )
        if retry_after:
            try:
                return max(float(retry_after), exponential)
            except ValueError:
                return exponential
        return exponential
