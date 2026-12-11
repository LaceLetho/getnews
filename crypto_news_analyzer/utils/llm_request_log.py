"""Raw LLM HTTP exchange log.

Records the request and response that cross the wire. Credential headers and
credential JSON fields are replaced before the text is stored.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone

import httpx
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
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
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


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


LOG_FILENAME = "llm-requests.log"
TAIL_BYTES = 1_048_576
BACKUP_COUNT = 6
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def default_log_path() -> Path:
    override = os.environ.get("LLM_REQUEST_LOG_PATH", "").strip()
    if override:
        return Path(override)
    return Path("./logs") / LOG_FILENAME


class LlmRequestLogWriter:
    """Append-only daily log. The logger does not propagate to the root logger."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._logger = logging.getLogger(f"crypto_news_analyzer.llm_request_file.{id(self)}")
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False
        handler = TimedRotatingFileHandler(
            path,
            when="midnight",
            interval=1,
            backupCount=BACKUP_COUNT,
            utc=True,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        self._logger.addHandler(handler)
        self.handler = handler

    def write(self, record: str) -> None:
        # Bodies can contain "%" characters. Pass the text as an argument.
        self._logger.info("%s", record.rstrip("\n"))

    def close(self) -> None:
        self._logger.removeHandler(self.handler)
        self.handler.close()


def list_dates(directory: Path, today: str) -> list[str]:
    dates: list[str] = []
    current = directory / LOG_FILENAME
    if current.exists():
        dates.append(today)
    if directory.exists():
        prefix = LOG_FILENAME + "."
        for path in directory.glob(prefix + "*"):
            suffix = path.name[len(prefix) :]
            if _DATE_RE.match(suffix):
                dates.append(suffix)
    return sorted(set(dates), reverse=True)


def log_path_for_date(directory: Path, date: str, today: str) -> Path:
    current = directory / LOG_FILENAME
    if date == today:
        return current
    return directory / f"{LOG_FILENAME}.{date}"


def read_log_tail(path: Path, max_bytes: int = TAIL_BYTES) -> tuple[str, bool]:
    if not path.exists():
        return "", False
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size > max_bytes:
            handle.seek(size - max_bytes)
            raw = handle.read()
            truncated = True
        else:
            raw = handle.read()
            truncated = False
    text = raw.decode("utf-8", errors="replace")
    if truncated:
        marker = text.find("\n=====")
        if marker != -1:
            text = text[marker + 1 :]
    return text, truncated


class LoggingTransport(httpx.BaseTransport):
    def __init__(self, wrapped: httpx.BaseTransport, writer: LlmRequestLogWriter):
        self._wrapped = wrapped
        self._writer = writer

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        started_at = datetime.now(timezone.utc)
        started = time.perf_counter()
        request_headers = redact_headers(dict(request.headers))
        request_body = redact_body(request.content)
        url = redact_url(str(request.url))
        try:
            response = self._wrapped.handle_request(request)
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            self._safe_write(
                format_exchange(
                    started_at=started_at,
                    method=request.method,
                    url=url,
                    request_headers=request_headers,
                    request_body=request_body,
                    elapsed_ms=elapsed_ms,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            raise

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if _request_is_stream(request.content):
            response_body = "<streaming response not buffered>"
        else:
            try:
                response.read()
                response_body = redact_body(response.content)
            except Exception as exc:
                response_body = f"<response body unreadable: {type(exc).__name__}>"
        self._safe_write(
            format_exchange(
                started_at=started_at,
                method=request.method,
                url=url,
                request_headers=request_headers,
                request_body=request_body,
                elapsed_ms=elapsed_ms,
                status_code=response.status_code,
                response_headers=redact_headers(dict(response.headers)),
                response_body=response_body,
            )
        )
        return response

    def close(self) -> None:
        self._wrapped.close()

    def _safe_write(self, record: str) -> None:
        try:
            self._writer.write(record)
        except Exception:
            logging.getLogger(__name__).warning("写入 LLM 请求日志失败", exc_info=True)


def _request_is_stream(body: bytes) -> bool:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and payload.get("stream") is True


_writer_lock = threading.Lock()
_writer: Optional[LlmRequestLogWriter] = None


def get_llm_request_log_writer() -> LlmRequestLogWriter:
    global _writer
    with _writer_lock:
        if _writer is None:
            _writer = LlmRequestLogWriter(default_log_path())
        return _writer


def reset_llm_request_log_writer_for_tests() -> None:
    global _writer
    with _writer_lock:
        if _writer is not None:
            _writer.close()
        _writer = None


def http_stack_for(client_cls: type) -> Any:
    """Return the httpx or httpx2 module that implements this client class.

    OpenAI 2.x speaks httpx. OpenAI 3.x speaks httpx2. A transport from the
    other stack rejects the request stream before any bytes leave the process.
    """
    for cls in getattr(client_cls, "__mro__", (client_cls,)):
        root = cls.__module__.split(".", 1)[0]
        if root in {"httpx", "httpx2"} and root in sys.modules:
            return sys.modules[root]
    return httpx


def build_logged_openai_client(
    *,
    api_key: str,
    base_url: Optional[str] = None,
    default_headers: Optional[Mapping[str, str]] = None,
) -> Any:
    """OpenAI client whose HTTP transport appends raw exchanges to the log file.

    DefaultHttpxClient keeps the SDK timeout (connect 5s, total 600s). A plain
    httpx.Client would fall back to httpx's 5s total timeout.
    """
    from openai import DefaultHttpxClient, OpenAI

    stack = http_stack_for(DefaultHttpxClient)
    http_client = DefaultHttpxClient(
        transport=LoggingTransport(stack.HTTPTransport(), get_llm_request_log_writer()),
    )
    kwargs: dict[str, Any] = {"api_key": api_key, "http_client": http_client}
    if base_url:
        kwargs["base_url"] = base_url
    if default_headers:
        kwargs["default_headers"] = dict(default_headers)
    return OpenAI(**kwargs)
