"""Raw LLM HTTP exchange log.

Records the request and response that cross the wire. Credential headers and
credential JSON fields are replaced before the text is stored.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Mapping, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REDACTED = "<redacted>"
CREDENTIAL_HEADER_NAMES = {
    "authorization",
    "proxy-authorization",
    "api-key",
    "x-api-key",
}
CREDENTIAL_FIELD_NAMES = CREDENTIAL_HEADER_NAMES | {
    "api_key",
    "apikey",
    "access_token",
    "accesstoken",
}


def redact_headers(headers: Mapping[str, str]) -> list[tuple[str, str]]:
    redacted: list[tuple[str, str]] = []
    for key, value in headers.items():
        if key.lower() in CREDENTIAL_HEADER_NAMES:
            redacted.append((key, REDACTED))
        else:
            redacted.append((key, value))
    return redacted


def redact_url(url: str) -> str:
    parts = urlsplit(url)
    query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() in CREDENTIAL_FIELD_NAMES:
            query.append((key, REDACTED))
        else:
            query.append((key, value))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )


def redact_body(body: bytes) -> str:
    """Return the body text. Re-serialize JSON only when a secret field changes."""
    if not body:
        return "(empty)"
    text = body.decode("utf-8", errors="replace")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return text
    redacted, changed = _redact_json(payload)
    if not changed:
        return text
    return json.dumps(redacted, ensure_ascii=False)


def _redact_json(value: Any) -> tuple[Any, bool]:
    if isinstance(value, dict):
        changed = False
        result: dict[Any, Any] = {}
        for key, item in value.items():
            if str(key).lower() in CREDENTIAL_FIELD_NAMES:
                result[key] = REDACTED
                changed = True
                continue
            new_item, item_changed = _redact_json(item)
            result[key] = new_item
            changed = changed or item_changed
        return result, changed
    if isinstance(value, list):
        changed = False
        items = []
        for item in value:
            new_item, item_changed = _redact_json(item)
            items.append(new_item)
            changed = changed or item_changed
        return items, changed
    return value, False


def format_exchange(
    *,
    started_at: datetime,
    method: str,
    url: str,
    request_headers: list[tuple[str, str]],
    request_body: str,
    elapsed_ms: int,
    status_code: Optional[int] = None,
    response_headers: Optional[list[tuple[str, str]]] = None,
    response_body: Optional[str] = None,
    error: Optional[str] = None,
) -> str:
    stamp = started_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    lines = [
        f"===== {stamp} {method.upper()} {url} =====",
        "--- request ---",
    ]
    for key, value in request_headers:
        lines.append(f"{key}: {value}")
    lines.append(request_body)
    if error is not None:
        lines.append(f"--- response error {elapsed_ms}ms ---")
        lines.append(error)
    else:
        lines.append(f"--- response {status_code} {elapsed_ms}ms ---")
        for key, value in response_headers or []:
            lines.append(f"{key}: {value}")
        lines.append(response_body if response_body is not None else "(empty)")
    lines.append("")
    return "\n".join(lines)
