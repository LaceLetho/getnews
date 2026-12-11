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
