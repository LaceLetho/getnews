# LLM 请求日志 Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** analysis 把每次发给 LLM 服务商的原始 HTTP 请求和响应写入按天保留 7 天的文件，console 打开页面时向 analysis 拉取并展示。

**Architecture:** 所有 `OpenAI()` 都改走 `build_logged_openai_client()`。它使用 openai 2.17 的 `DefaultHttpxClient`，并套一层 `LoggingTransport`，在 `handle_request` 里记下实际发出的方法和 body，以及返回的状态和 body。凭证头被替换。analysis 用现有 Bearer `API_KEY` 提供 `GET /llm-request-logs`。console 的 `/llm-logs` 只在页面请求期间去拉这个接口。

**Tech Stack:** Python 3.9+、httpx 0.28、openai 2.17 `DefaultHttpxClient`、FastAPI、Jinja2、pytest。设计见 `docs/plans/2026-12-11-llm-request-log-design.md`。

**执行方式:** 在当前 `dev` 分支上直接改。不要创建 git worktree，不要另开分支。

---

### Task 1: 脱敏和一条交换记录的文本

**Files:**
- Create: `crypto_news_analyzer/utils/llm_request_log.py`
- Test: `tests/shared/test_llm_request_log.py`

**Step 1: Write the failing test**

```python
from datetime import datetime, timezone

from crypto_news_analyzer.utils.llm_request_log import (
    format_exchange,
    redact_body,
    redact_headers,
    redact_url,
)


def test_redact_headers_and_url_keep_non_secrets():
    headers = redact_headers(
        {
            "Authorization": "Bearer sk-live",
            "X-Api-Key": "another",
            "Content-Type": "application/json",
        }
    )
    assert headers == [
        ("Authorization", "<redacted>"),
        ("X-Api-Key", "<redacted>"),
        ("Content-Type", "application/json"),
    ]
    assert (
        redact_url("https://api.example/v1/chat?api_key=sk-live&model=grok")
        == "https://api.example/v1/chat?api_key=%3Credacted%3E&model=grok"
    )


def test_redact_body_keeps_original_text_until_a_secret_field_exists():
    raw = b'{"model":"grok","messages":[{"role":"user","content":"hi"}]}'
    assert redact_body(raw) == raw.decode()
    secret = b'{"model":"grok","api_key":"sk-live","messages":[]}'
    assert "sk-live" not in redact_body(secret)
    assert "<redacted>" in redact_body(secret)


def test_format_exchange_includes_request_and_response():
    text = format_exchange(
        started_at=datetime(2026, 12, 11, 7, 10, 0, 123456, tzinfo=timezone.utc),
        method="post",
        url="https://api.x.ai/v1/chat/completions",
        request_headers=[("Content-Type", "application/json"), ("Authorization", "<redacted>")],
        request_body='{"messages":[]}',
        elapsed_ms=842,
        status_code=200,
        response_headers=[("Content-Type", "application/json")],
        response_body='{"choices":[]}',
    )
    assert text.startswith(
        "===== 2026-12-11T07:10:00.123456Z POST https://api.x.ai/v1/chat/completions ====="
    )
    assert "--- request ---" in text
    assert "--- response 200 842ms ---" in text
    assert '{"choices":[]}' in text


def test_format_exchange_records_transport_error():
    text = format_exchange(
        started_at=datetime(2026, 12, 11, 7, 10, tzinfo=timezone.utc),
        method="POST",
        url="https://api.x.ai/v1/chat/completions",
        request_headers=[],
        request_body="(empty)",
        elapsed_ms=12,
        error="ConnectError: timed out",
    )
    assert "--- response error 12ms ---" in text
    assert "ConnectError: timed out" in text
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/shared/test_llm_request_log.py -v`

Expected: FAIL with `ModuleNotFoundError` or import error for `llm_request_log`.

**Step 3: Write minimal implementation**

Create `crypto_news_analyzer/utils/llm_request_log.py`:

```python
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
```

`urlencode` encodes `<` and `>` as `%3C` and `%3E`. The test expects that.

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/shared/test_llm_request_log.py -v`

Expected: PASS

**Step 5: Commit**

```bash
git add crypto_news_analyzer/utils/llm_request_log.py tests/shared/test_llm_request_log.py
git commit -m "$(cat <<'EOF'
feat: format raw LLM request and response records

EOF
)"
```

---

### Task 2: 按天滚动的文件和末尾读取

**Files:**
- Modify: `crypto_news_analyzer/utils/llm_request_log.py`
- Modify: `tests/shared/test_llm_request_log.py`

**Step 1: Write the failing test**

Append to `tests/shared/test_llm_request_log.py`:

```python
from pathlib import Path

from crypto_news_analyzer.utils.llm_request_log import (
    BACKUP_COUNT,
    LOG_FILENAME,
    TAIL_BYTES,
    LlmRequestLogWriter,
    list_dates,
    read_log_tail,
)


def test_writer_appends_records_and_keeps_six_daily_backups(tmp_path: Path):
    path = tmp_path / LOG_FILENAME
    writer = LlmRequestLogWriter(path)
    try:
        assert writer.handler.backupCount == BACKUP_COUNT
        assert writer.handler.utc is True
        assert writer.handler.when == "MIDNIGHT"
        writer.write("first record")
        writer.handler.doRollover()
        writer.write("second record")
    finally:
        writer.close()

    assert "second record" in path.read_text(encoding="utf-8")
    rotated = list(tmp_path.glob(LOG_FILENAME + ".*"))
    assert len(rotated) == 1
    assert "first record" in rotated[0].read_text(encoding="utf-8")


def test_list_dates_and_tail_align_to_a_record(tmp_path: Path):
    current = tmp_path / LOG_FILENAME
    current.write_text("===== today =====\nhello\n", encoding="utf-8")
    (tmp_path / f"{LOG_FILENAME}.2026-12-10").write_text("old\n", encoding="utf-8")
    (tmp_path / f"{LOG_FILENAME}.not-a-date").write_text("ignore\n", encoding="utf-8")

    assert list_dates(tmp_path, today="2026-12-11") == ["2026-12-11", "2026-12-10"]

    blob = "===== record =====\n" + ("x" * 50) + "\n"
    current.write_text(blob * 5, encoding="utf-8")
    text, truncated = read_log_tail(current, max_bytes=80)
    assert truncated is True
    assert text.startswith("===== record =====")
    assert read_log_tail(tmp_path / "missing.log") == ("", False)
    assert TAIL_BYTES == 1_048_576
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/shared/test_llm_request_log.py::test_writer_appends_records_and_keeps_six_daily_backups tests/shared/test_llm_request_log.py::test_list_dates_and_tail_align_to_a_record -v`

Expected: FAIL with `ImportError` for `LlmRequestLogWriter`.

**Step 3: Write minimal implementation**

Add these pieces to `crypto_news_analyzer/utils/llm_request_log.py`:

```python
import logging
import os
import re
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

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
```

`TimedRotatingFileHandler.when` is stored as `"MIDNIGHT"` after init. `doRollover()` on the same UTC day replaces one backup name, so the test expects exactly one rotated file.

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/shared/test_llm_request_log.py -v`

Expected: PASS

**Step 5: Commit**

```bash
git add crypto_news_analyzer/utils/llm_request_log.py tests/shared/test_llm_request_log.py
git commit -m "$(cat <<'EOF'
feat: rotate LLM request logs for seven days

EOF
)"
```

---

### Task 3: 在 httpx 出口记录请求和响应

**Files:**
- Modify: `crypto_news_analyzer/utils/llm_request_log.py`
- Modify: `tests/shared/test_llm_request_log.py`

**Step 1: Write the failing test**

Append:

```python
import httpx

from crypto_news_analyzer.utils.llm_request_log import LoggingTransport


def test_transport_logs_exchange_without_changing_the_outbound_request(tmp_path: Path):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"choices": [{"ok": True}]}, headers={"X-Api-Key": "resp-secret"})

    path = tmp_path / LOG_FILENAME
    writer = LlmRequestLogWriter(path)
    transport = LoggingTransport(httpx.MockTransport(handler), writer)
    try:
        with httpx.Client(transport=transport) as client:
            response = client.post(
                "https://api.example/v1/chat/completions?api_key=sk-query",
                headers={"Authorization": "Bearer sk-live", "Content-Type": "application/json"},
                content=b'{"model":"grok","messages":[{"role":"user","content":"hi"}]}',
            )
        assert response.status_code == 201
        assert response.json()["choices"][0]["ok"] is True
    finally:
        writer.close()

    outbound = seen[0]
    assert outbound.headers["Authorization"] == "Bearer sk-live"
    text = path.read_text(encoding="utf-8")
    assert "POST https://api.example/v1/chat/completions?api_key=%3Credacted%3E" in text
    assert "Bearer sk-live" not in text
    assert "sk-query" not in text
    assert "resp-secret" not in text
    assert '"content":"hi"' in text or '"content": "hi"' in text
    assert "--- response 201 " in text
    assert '"ok": true' in text or '"ok":true' in text


def test_transport_logs_connection_errors_and_reraises(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("timed out", request=request)

    path = tmp_path / LOG_FILENAME
    writer = LlmRequestLogWriter(path)
    transport = LoggingTransport(httpx.MockTransport(handler), writer)
    try:
        with httpx.Client(transport=transport) as client:
            with pytest.raises(httpx.ConnectError):
                client.post("https://api.example/v1/chat/completions", content=b"{}")
    finally:
        writer.close()

    text = path.read_text(encoding="utf-8")
    assert "--- response error " in text
    assert "ConnectError" in text
```

Add `import pytest` to the test module imports.

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/shared/test_llm_request_log.py::test_transport_logs_exchange_without_changing_the_outbound_request tests/shared/test_llm_request_log.py::test_transport_logs_connection_errors_and_reraises -v`

Expected: FAIL with `ImportError` for `LoggingTransport`.

**Step 3: Write minimal implementation**

Add to `llm_request_log.py`:

```python
import time

import httpx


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
```

Reading `request.content` and `response.read()` uses httpx's cached body, so the caller still receives the response. `dict(request.headers)` copies values before redaction; the request object is not edited.

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/shared/test_llm_request_log.py -v`

Expected: PASS

**Step 5: Commit**

```bash
git add crypto_news_analyzer/utils/llm_request_log.py tests/shared/test_llm_request_log.py
git commit -m "$(cat <<'EOF'
feat: capture raw LLM HTTP exchanges at the httpx transport

EOF
)"
```

---

### Task 4: 所有 OpenAI 客户端走这条日志

**Files:**
- Modify: `crypto_news_analyzer/utils/llm_request_log.py`
- Modify: `crypto_news_analyzer/analyzers/llm_analyzer.py` (`_build_client`, around line 214)
- Modify: `crypto_news_analyzer/analyzers/market_snapshot_service.py` (around line 142)
- Modify: `crypto_news_analyzer/semantic_search/service.py` (`_build_client`, around line 1045)
- Modify: `crypto_news_analyzer/semantic_search/embedding_service.py` (around line 46)
- Modify: `tests/shared/test_llm_request_log.py`
- Modify: `tests/news/test_llm_analyzer.py` (两处现有测试仍在监视 `OpenAI` 构造函数)

**Step 1: Write the failing test**

Append:

```python
def test_logged_openai_client_uses_default_timeout_and_logging_transport(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("LLM_REQUEST_LOG_PATH", str(tmp_path / LOG_FILENAME))
    from crypto_news_analyzer.utils.llm_request_log import (
        build_logged_openai_client,
        reset_llm_request_log_writer_for_tests,
    )

    reset_llm_request_log_writer_for_tests()
    client = build_logged_openai_client(
        api_key="test-key",
        base_url="https://api.example/v1",
        default_headers={"X-Test": "1"},
    )
    try:
        http_client = client._client
        assert http_client.timeout.connect == 5.0
        assert type(http_client._transport).__name__ == "LoggingTransport"
    finally:
        client.close()
        reset_llm_request_log_writer_for_tests()


def test_openai_construction_sites_use_the_logged_client():
    root = Path(__file__).resolve().parents[2]
    paths = [
        root / "crypto_news_analyzer/analyzers/llm_analyzer.py",
        root / "crypto_news_analyzer/analyzers/market_snapshot_service.py",
        root / "crypto_news_analyzer/semantic_search/service.py",
        root / "crypto_news_analyzer/semantic_search/embedding_service.py",
    ]
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert "build_logged_openai_client(" in text
        assert "OpenAI(" not in text
```

`Path(__file__).resolve().parents[2]` is the repo root because the test lives in `tests/shared/`.

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/shared/test_llm_request_log.py::test_logged_openai_client_uses_default_timeout_and_logging_transport tests/shared/test_llm_request_log.py::test_openai_construction_sites_use_the_logged_client -v`

Expected: FAIL. The factory is missing, and the four modules still call `OpenAI(`.

**Step 3: Write minimal implementation**

Add the factory at the bottom of `llm_request_log.py`:

```python
import threading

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

    http_client = DefaultHttpxClient(
        transport=LoggingTransport(httpx.HTTPTransport(), get_llm_request_log_writer()),
    )
    kwargs: dict[str, Any] = {"api_key": api_key, "http_client": http_client}
    if base_url:
        kwargs["base_url"] = base_url
    if default_headers:
        kwargs["default_headers"] = dict(default_headers)
    return OpenAI(**kwargs)
```

Replace the four construction sites. Keep the existing `OpenAI is None` guards and the log lines around them.

`llm_analyzer.py` import:

```python
from ..utils.llm_request_log import build_logged_openai_client
```

Inside `_build_client`, replace `client = OpenAI(**client_kwargs)` with:

```python
        client = build_logged_openai_client(
            api_key=api_key,
            base_url=runtime.provider.base_url,
            default_headers=default_headers or None,
        )
```

Delete `client_kwargs` if nothing else uses it.

`semantic_search/service.py`: same replacement inside `_build_client`, importing `build_logged_openai_client` from `crypto_news_analyzer.utils.llm_request_log`.

`market_snapshot_service.py`:

```python
from crypto_news_analyzer.utils.llm_request_log import build_logged_openai_client
```

```python
                self.client = build_logged_openai_client(
                    api_key=self.GROK_API_KEY,
                    base_url=self.grok_api_base,
                    default_headers={"x-grok-conv-id": self.conversation_id},
                )
```

`embedding_service.py`:

```python
from ..utils.llm_request_log import build_logged_openai_client
```

```python
            self.client = build_logged_openai_client(api_key=self.api_key)
```

The source test forbids `OpenAI(`. Leave `from openai import OpenAI` and `OpenAI is None` as they are. `build_logged_openai_client` is the only place that may call `OpenAI(`.

`tests/news/test_llm_analyzer.py` 里有两处测试用 `@patch` 把 `crypto_news_analyzer.analyzers.llm_analyzer.OpenAI` 换成假对象，并检查这个假对象被怎样调用、返回值有没有被当成客户端。`_build_client` 改走工厂之后，这两处会失败，因为 `OpenAI()` 已经不在 `llm_analyzer.py` 里。把 patch 目标改成 `crypto_news_analyzer.analyzers.llm_analyzer.build_logged_openai_client`，参数名改成 `mock_client_factory`。

`test_opencode_go_initialization_uses_generic_openai_client_flow` 改为：

```python
mock_client_factory.assert_called_once_with(
    api_key="test-opencode-key",
    base_url="https://opencode.ai/zen/go/v1",
    default_headers={"User-Agent": "opencode-go-client/1.0"},
)
assert analyzer.client is mock_client_factory.return_value
```

保留后面的 `_provider` 断言。`_build_client` 仍把 `_provider` 写在工厂返回的对象上。

`test_kimi_content_filter_fallback_uses_configured_grok_with_search` 里，把 `mock_openai_cls.return_value` 改成 `mock_client_factory.return_value`。这条测试不检查构造参数，只检查备用调用拿到的是工厂返回的那个对象。

同文件里 `test_kimi_content_filter_fallback_grok_failure_raises` 也 patch 了 `OpenAI`，但没有断言它被调用。不用改。初始化时如果真的建了客户端，也不会发网络请求。

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/shared/test_llm_request_log.py tests/news/test_llm_analyzer.py tests/news/test_embedding_service.py -v`

Expected: PASS. If an analyzer test constructs a real client, it should not make a network call. The log file is created only because the factory opens the writer; tests that set no `LLM_REQUEST_LOG_PATH` would write `./logs/llm-requests.log`, which is gitignored. If a test fails by touching the network, it was already doing that before this change.

**Step 5: Commit**

```bash
git add crypto_news_analyzer/utils/llm_request_log.py crypto_news_analyzer/analyzers/llm_analyzer.py crypto_news_analyzer/analyzers/market_snapshot_service.py crypto_news_analyzer/semantic_search/service.py crypto_news_analyzer/semantic_search/embedding_service.py tests/shared/test_llm_request_log.py tests/news/test_llm_analyzer.py
git commit -m "$(cat <<'EOF'
feat: log every OpenAI client call from the shared transport

EOF
)"
```

---

### Task 5: analysis 的读取接口

**Files:**
- Modify: `crypto_news_analyzer/api_server.py` (`register_infrastructure_routes`, around line 1207)
- Modify: `tests/shared/test_llm_request_log.py`

**Step 1: Write the failing test**

Append:

```python
from fastapi import FastAPI
from fastapi.testclient import TestClient

from crypto_news_analyzer import api_server


def test_llm_request_log_endpoint_returns_tail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("API_KEY", "test-api-key")
    monkeypatch.setenv("LLM_REQUEST_LOG_PATH", str(tmp_path / LOG_FILENAME))
    (tmp_path / LOG_FILENAME).write_text("===== today =====\nbody\n", encoding="utf-8")
    (tmp_path / f"{LOG_FILENAME}.2026-12-10").write_text("yesterday\n", encoding="utf-8")
    app = FastAPI()
    api_server.register_infrastructure_routes(app)

    with TestClient(app) as client:
        missing = client.get("/llm-request-logs")
        bad_key = client.get("/llm-request-logs", headers={"Authorization": "Bearer wrong"})
        ok = client.get(
            "/llm-request-logs",
            headers={"Authorization": "Bearer test-api-key"},
        )
        invalid = client.get(
            "/llm-request-logs?date=tomorrow",
            headers={"Authorization": "Bearer test-api-key"},
        )

    assert missing.status_code == 401
    assert bad_key.status_code == 401
    assert invalid.status_code == 400
    assert ok.status_code == 200
    payload = ok.json()
    assert payload["content"].startswith("===== today =====")
    assert payload["truncated"] is False
    assert "2026-12-10" in payload["dates"]
```

A request with no `Authorization` header is 401 on the existing datasource routes. Match that. If this FastAPI version returns 403 for a missing bearer token, assert the same code the datasource test uses and keep invalid keys at 401.

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/shared/test_llm_request_log.py::test_llm_request_log_endpoint_returns_tail -v`

Expected: FAIL with 404, because the route does not exist.

**Step 3: Write minimal implementation**

In `register_infrastructure_routes`, add:

```python
from .utils.llm_request_log import (
    default_log_path,
    list_dates,
    log_path_for_date,
    read_log_tail,
)
```

Place the import with the other local imports at the top of `api_server.py`, not inside the function.

Inside `register_infrastructure_routes`:

```python
    @app.get("/llm-request-logs")
    async def llm_request_logs(
        date: Optional[str] = None,
        _: Annotated[str, Depends(verify_api_key)] = None,  # type: ignore[assignment]
    ):
        """Return one day of raw LLM HTTP exchanges. Does not touch the database."""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        selected = date or today
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", selected):
            raise HTTPException(status_code=400, detail="date 必须是 YYYY-MM-DD")
        directory = default_log_path().parent
        content, truncated = read_log_tail(log_path_for_date(directory, selected, today))
        return {
            "date": selected,
            "dates": list_dates(directory, today),
            "truncated": truncated,
            "content": content,
        }
```

`verify_api_key` already raises 401 when `API_KEY` is missing or does not match. Do not initialize `MainController` for this route.

Use a normal parameter without the awkward default if the type checker complains:

```python
    @app.get("/llm-request-logs")
    async def llm_request_logs(
        _: Annotated[str, Depends(verify_api_key)],
        date: Optional[str] = None,
    ):
```

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/shared/test_llm_request_log.py::test_llm_request_log_endpoint_returns_tail tests/news/test_api_server.py::test_health_check_returns_lightweight_response -v`

Expected: PASS

**Step 5: Commit**

```bash
git add crypto_news_analyzer/api_server.py tests/shared/test_llm_request_log.py
git commit -m "$(cat <<'EOF'
feat: serve raw LLM logs from the analysis API

EOF
)"
```

---

### Task 6: console 的 LLM 日志页

**Files:**
- Create: `crypto_news_analyzer/console/llm_logs.py`
- Create: `crypto_news_analyzer/console/templates/llm_logs.html`
- Modify: `crypto_news_analyzer/console/app.py`
- Modify: `crypto_news_analyzer/console/templates/base.html`
- Modify: `crypto_news_analyzer/console/static/console.css`
- Modify: `tests/shared/test_console.py`

**Step 1: Write the failing test**

Add to `tests/shared/test_console.py`:

```python
class _LlmLogs:
    def __init__(self, payload=None, error=None):
        self.payload = payload or {
            "date": "2026-12-11",
            "dates": ["2026-12-11"],
            "truncated": True,
            "content": "===== raw =====\nhello",
        }
        self.error = error
        self.dates = []

    def fetch(self, date=None):
        self.dates.append(date)
        if self.error:
            raise self.error
        return self.payload


def test_llm_logs_page_renders_analysis_payload():
    reader = _LlmLogs()
    client = _client(llm_log_client_factory=lambda: reader)
    _login(client)
    page = client.get("/llm-logs?date=2026-12-10")
    assert page.status_code == 200
    assert "LLM 日志" in page.text
    assert "===== raw =====" in page.text
    assert "只显示了这一天末尾的一段" in page.text
    assert reader.dates == ["2026-12-10"]
    assert 'href="/llm-logs"' in client.get("/").text


def test_llm_logs_page_shows_fetch_error():
    from crypto_news_analyzer.console.llm_logs import AnalysisLlmLogError

    reader = _LlmLogs(error=AnalysisLlmLogError("analysis 不可达"))
    client = _client(llm_log_client_factory=lambda: reader)
    _login(client)
    page = client.get("/llm-logs")
    assert page.status_code == 200
    assert "analysis 不可达" in page.text
    assert "===== raw =====" not in page.text
```

Update `_client` so it accepts `llm_log_client_factory` and passes it to `create_console_app`.

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/shared/test_console.py::test_llm_logs_page_renders_analysis_payload tests/shared/test_console.py::test_llm_logs_page_shows_fetch_error -v`

Expected: FAIL because `/llm-logs` is not registered and `_client` does not take the new argument.

**Step 3: Write minimal implementation**

Create `crypto_news_analyzer/console/llm_logs.py`:

```python
"""On-demand reads of the analysis service LLM request log."""

from __future__ import annotations

import os
from typing import Any, Mapping, Optional

import httpx

DEFAULT_ANALYSIS_SERVICE_URL = "https://news.tradao.xyz"
LOG_FETCH_TIMEOUT_SECONDS = 15.0


class AnalysisLlmLogError(Exception):
    """The console could not read the analysis LLM log."""


class AnalysisLlmLogClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        transport: Optional[httpx.BaseTransport] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._transport = transport

    def fetch(self, date: Optional[str] = None) -> Mapping[str, Any]:
        params = {"date": date} if date else None
        try:
            with httpx.Client(transport=self._transport, timeout=LOG_FETCH_TIMEOUT_SECONDS) as client:
                response = client.get(
                    f"{self.base_url}/llm-request-logs",
                    params=params,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
        except httpx.TimeoutException as exc:
            raise AnalysisLlmLogError("读取 LLM 日志超时") from exc
        except httpx.HTTPError as exc:
            raise AnalysisLlmLogError("无法连接 analysis 服务") from exc
        if response.status_code == 401:
            raise AnalysisLlmLogError("analysis 拒绝了 API Key")
        if response.status_code >= 400:
            raise AnalysisLlmLogError(f"analysis 返回 {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise AnalysisLlmLogError("analysis 返回的 LLM 日志不是 JSON") from exc
        if not isinstance(payload, dict):
            raise AnalysisLlmLogError("analysis 返回的 LLM 日志不是 JSON")
        return payload


def build_analysis_llm_log_client_from_env(env: Mapping[str, str]) -> AnalysisLlmLogClient:
    api_key = str(env.get("API_KEY") or "").strip()
    if not api_key:
        raise AnalysisLlmLogError("未配置 API_KEY，无法读取 analysis 的 LLM 日志")
    base_url = str(env.get("ANALYSIS_SERVICE_URL") or DEFAULT_ANALYSIS_SERVICE_URL).strip()
    return AnalysisLlmLogClient(base_url, api_key)
```

`create_console_app` gains `llm_log_client_factory: Optional[Callable[[], AnalysisLlmLogClient]] = None`. Store it on `app.state`. Default:

```python
lambda: build_analysis_llm_log_client_from_env(os.environ)
```

Add the route:

```python
    @app.get("/llm-logs")
    async def llm_logs_page(request: Request):
        selected = str(request.query_params.get("date") or "").strip()
        payload: dict[str, Any] = {"date": selected, "dates": [], "truncated": False, "content": ""}
        error = None
        try:
            fetched = app.state.llm_log_client_factory().fetch(selected or None)
            payload = {
                "date": str(fetched.get("date") or selected),
                "dates": list(fetched.get("dates") or []),
                "truncated": bool(fetched.get("truncated")),
                "content": str(fetched.get("content") or ""),
            }
        except AnalysisLlmLogError as exc:
            error = str(exc)
        dates = list(payload["dates"])
        if payload["date"] and payload["date"] not in dates:
            dates.insert(0, payload["date"])
        return _render(
            templates,
            request,
            "llm_logs.html",
            {
                "title": "LLM 日志",
                "show_nav": True,
                "error": error,
                "date": payload["date"],
                "dates": dates,
                "truncated": payload["truncated"],
                "content": payload["content"],
            },
        )
```

Create `crypto_news_analyzer/console/templates/llm_logs.html`:

```html
{% extends "base.html" %}
{% block content %}
<h1>LLM 日志</h1>
<p class="lede">打开这一页时才会向 analysis 读取原始 LLM 请求和响应，页面不会自动刷新。</p>
<form method="get" action="/llm-logs" class="filters">
  <label>
    日期
    <select name="date">
      {% for value in dates %}
      <option value="{{ value }}" {% if date == value %}selected{% endif %}>{{ value }}</option>
      {% endfor %}
    </select>
  </label>
  <button type="submit">查看</button>
</form>
{% if error %}<p class="banner error">{{ error }}</p>{% endif %}
{% if truncated %}<p class="banner">只显示了这一天末尾的一段。</p>{% endif %}
{% if content %}
<pre class="llm-log">{{ content }}</pre>
{% elif not error %}
<p class="empty">这一天没有 LLM 日志。</p>
{% endif %}
{% endblock %}
```

In `base.html` nav, after the 报错日志 link:

```html
      <a href="/llm-logs">LLM 日志</a>
```

In `console.css`, after the existing `pre` rule:

```css
.llm-log {
  max-height: 70vh;
  overflow: auto;
  padding: 12px;
  border: 1px solid var(--line);
  border-radius: 14px;
  background: var(--panel);
}
```

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/shared/test_console.py -v`

Expected: PASS. Also run `uv run black crypto_news_analyzer/console/app.py crypto_news_analyzer/console/llm_logs.py tests/shared/test_console.py` and `uv run flake8` on those files.

**Step 5: Commit**

```bash
git add crypto_news_analyzer/console/llm_logs.py crypto_news_analyzer/console/app.py crypto_news_analyzer/console/templates/llm_logs.html crypto_news_analyzer/console/templates/base.html crypto_news_analyzer/console/static/console.css tests/shared/test_console.py
git commit -m "$(cat <<'EOF'
feat: show analysis LLM logs in the console

EOF
)"
```

---

### Task 7: 部署说明

**Files:**
- Modify: `docs/RAILWAY_DEPLOYMENT.md`
- Modify: `AGENTS.md` (console and analysis environment sections)

**Step 1: Update the docs**

In `docs/RAILWAY_DEPLOYMENT.md`:

- Add `GET /llm-request-logs` to the analysis service responsibility cell.
- Under `crypto-news-analysis` variables, document optional `LLM_REQUEST_LOG_PATH`. Say that a Volume mounted at that path is what keeps the 7-day file across deploys.
- Under `crypto-news-console` variables, add `API_KEY` (same value as analysis) and optional `ANALYSIS_SERVICE_URL` (default `https://news.tradao.xyz`).
- Add the console page to the responsibility cell: on-demand LLM request logs.

In `AGENTS.md`, add the same three variables to the existing `analysis-service` and `console` env lists. State that `/llm-logs` reads analysis only while the page request is in progress.

**Step 2: Check the sentences**

Read the edited sections and confirm they name `analysis-service` and `console`, and do not recommend the legacy API runtime.

**Step 3: Commit**

```bash
git add docs/RAILWAY_DEPLOYMENT.md AGENTS.md docs/plans/2026-12-11-llm-request-log-design.md docs/plans/2026-12-11-llm-request-log.md
git commit -m "$(cat <<'EOF'
docs: describe the console LLM request log

EOF
)"
```

---

## 实现时不要做的事

- 不要把原始 body 打到 root logger 或 Railway stdout。`LlmRequestLogWriter` 的 logger 必须 `propagate = False`。
- 不要用裸 `httpx.Client()` 代替 `DefaultHttpxClient`。裸客户端会把 LLM 超时变成 5 秒。
- 不要在脱敏时修改即将发出的 `httpx.Request`。
- 不要让写日志的异常冒泡成 LLM 调用失败。连接错误和 HTTP 错误仍按 SDK 原样抛出。
- console 不后台轮询，也不要把 `API_KEY` 写进页面。
