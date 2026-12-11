from datetime import datetime, timezone

import pytest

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


import httpx

from crypto_news_analyzer.utils.llm_request_log import LoggingTransport


def test_transport_logs_exchange_without_changing_the_outbound_request(tmp_path: Path):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            201, json={"choices": [{"ok": True}]}, headers={"X-Api-Key": "resp-secret"}
        )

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
        wrapped = http_client._transport._wrapped
        wrapped_stack = type(wrapped).__module__.split(".", 1)[0]
        client_stack = next(
            cls.__module__.split(".", 1)[0]
            for cls in type(http_client).__mro__
            if cls.__module__.split(".", 1)[0] in {"httpx", "httpx2"}
        )
        assert wrapped_stack == client_stack
    finally:
        client.close()
        reset_llm_request_log_writer_for_tests()


def test_http_stack_for_follows_the_client_mro(monkeypatch: pytest.MonkeyPatch):
    import sys
    import types

    fake = types.ModuleType("httpx2")

    class HTTPTransport:
        pass

    fake.HTTPTransport = HTTPTransport
    monkeypatch.setitem(sys.modules, "httpx2", fake)

    class Client:
        pass

    Client.__module__ = "httpx2._client"

    from crypto_news_analyzer.utils.llm_request_log import http_stack_for

    assert http_stack_for(Client) is fake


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
