import io
import logging

from crypto_news_analyzer.utils.logging import (
    _redact_telegram_sensitive_text,
    setup_logging,
)


def test_setup_logging_redacts_telegram_bot_urls_and_tokens(tmp_path):
    setup_logging(log_level="INFO", log_dir=str(tmp_path))

    root_logger = logging.getLogger()
    capture_stream = io.StringIO()
    capture_handler = logging.StreamHandler(capture_stream)
    capture_handler.setFormatter(logging.Formatter("%(message)s"))
    root_logger.addHandler(capture_handler)

    try:
        logger = logging.getLogger("telegram.http")
        logger.info(
            'HTTP Request: POST https://api.telegram.org/bot123:ABC/sendMessage "HTTP/1.1 200 OK"'
        )
        logger.info("Standalone bot token 123:ABC")

        output = capture_stream.getvalue()
        assert "https://api.telegram.org/bot123:ABC" not in output
        assert "123:ABC" not in output
        assert "https://api.telegram.org/bot[REDACTED]/sendMessage" in output
        assert "Standalone bot token [REDACTED]" in output
    finally:
        root_logger.removeHandler(capture_handler)


def test_redact_keeps_beijing_clock_times_and_still_hides_bot_tokens():
    market_line = (
        "META -1.52% 相对 QQQ -0.54% 稳健 z-score 5.40 超过优先门槛 5.00 "
        "北京时间 01-02 07:00 至 01-02 13:00"
    )
    crypto_line = (
        "BTC -2.09% 稳健 z-score 3.20 超过普通门槛 3.00 北京时间 01-02 08:05 至 01-02 09:05"
    )
    real_token = "110201543:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"

    assert _redact_telegram_sensitive_text(market_line) == market_line
    assert _redact_telegram_sensitive_text(crypto_line) == crypto_line
    assert _redact_telegram_sensitive_text("Standalone bot token 123:ABC") == (
        "Standalone bot token [REDACTED]"
    )
    assert real_token not in _redact_telegram_sensitive_text(f"token {real_token}")
    assert "[REDACTED]" in _redact_telegram_sensitive_text(f"token {real_token}")


def test_setup_logging_keeps_market_alert_clock_times(tmp_path):
    setup_logging(log_level="INFO", log_dir=str(tmp_path))

    root_logger = logging.getLogger()
    capture_stream = io.StringIO()
    capture_handler = logging.StreamHandler(capture_stream)
    capture_handler.setFormatter(logging.Formatter("%(message)s"))
    root_logger.addHandler(capture_handler)

    market_line = (
        "META -1.52% 相对 QQQ -0.54% 稳健 z-score 5.40 超过优先门槛 5.00 "
        "北京时间 01-02 07:00 至 01-02 13:00"
    )
    try:
        logging.getLogger("llm.requests").info("%s", market_line)
        output = capture_stream.getvalue()
        assert market_line in output
        assert "[REDACTED]" not in output
    finally:
        root_logger.removeHandler(capture_handler)


def test_setup_logging_keeps_uvicorn_access_record_args_intact(tmp_path):
    setup_logging(log_level="INFO", log_dir=str(tmp_path))

    factory = logging.getLogRecordFactory()
    record = factory(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %s',
        ("127.0.0.1:1234", "POST", "/webhook", "1.1", 200),
        None,
        None,
    )

    assert record.args == ("127.0.0.1:1234", "POST", "/webhook", "1.1", 200)
    assert record.getMessage() == '127.0.0.1:1234 - "POST /webhook HTTP/1.1" 200'
    assert (
        logging.Formatter("%(message)s").format(record)
        == '127.0.0.1:1234 - "POST /webhook HTTP/1.1" 200'
    )
