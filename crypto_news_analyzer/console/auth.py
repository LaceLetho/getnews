"""Password session helpers for the personal console."""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Dict, Optional

LOGIN_FAILURE_LIMIT = 5
LOGIN_LOCKOUT_SECONDS = 60


def session_secret(password: str) -> str:
    """Derive the cookie signing key from the console password."""
    digest = hashlib.sha256(f"console-session:{password}".encode("utf-8")).hexdigest()
    return digest


def passwords_match(provided: str, expected: str) -> bool:
    """Compare passwords without leaking the length through early return."""
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


class LoginThrottle:
    """In-memory lockout for repeated login failures.

    The counters live in the process. They reset when Railway sleeps the
    service, which is enough to slow a short burst of guesses.
    """

    def __init__(
        self,
        failure_limit: int = LOGIN_FAILURE_LIMIT,
        lockout_seconds: int = LOGIN_LOCKOUT_SECONDS,
    ):
        self.failure_limit = failure_limit
        self.lockout_seconds = lockout_seconds
        self._failures: Dict[str, int] = {}
        self._locked_until: Dict[str, float] = {}

    def rejection_message(self, client_key: str, now: Optional[float] = None) -> Optional[str]:
        current = time.monotonic() if now is None else now
        locked_until = self._locked_until.get(client_key, 0.0)
        if locked_until > current:
            return "尝试次数过多，请稍后再试"
        return None

    def record_failure(self, client_key: str, now: Optional[float] = None) -> None:
        current = time.monotonic() if now is None else now
        failures = self._failures.get(client_key, 0) + 1
        if failures >= self.failure_limit:
            self._failures[client_key] = 0
            self._locked_until[client_key] = current + self.lockout_seconds
            return
        self._failures[client_key] = failures

    def record_success(self, client_key: str) -> None:
        self._failures.pop(client_key, None)
        self._locked_until.pop(client_key, None)
