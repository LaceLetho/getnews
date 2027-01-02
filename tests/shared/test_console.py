"""Tests for the personal monitoring console."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from crypto_news_analyzer import main
from crypto_news_analyzer.analyzers.category_parser import CategoryParser
from crypto_news_analyzer.console.app import create_console_app
from crypto_news_analyzer.prompt_documents import (
    bind_prompt_documents,
    load_prompt_text,
    unbind_prompt_documents,
)
from crypto_news_analyzer.console.health import classify_source_health
from crypto_news_analyzer.console.railway_logs import (
    ANALYSIS_SERVICE_NAME,
    INGESTION_SERVICE_NAME,
    RailwayLogClient,
    RailwayLogError,
    parse_environment_logs,
)
from crypto_news_analyzer.console.storage import ConsoleStorage
from crypto_news_analyzer.console.summary import summarize_datasource_config
from crypto_news_analyzer.domain.models import DataSource, IngestionJob
from crypto_news_analyzer.models import ContentItem, CrawlResult, CrawlStatus, StorageConfig
from crypto_news_analyzer.storage.data_manager import DataManager
from crypto_news_analyzer.storage.repositories import SQLiteDataSourceRepository

ANALYSIS_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
INGESTION_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
NOW = datetime(2026, 12, 2, 12, 0)


class _Storage:
    def __init__(self):
        self.health_calls = 0

    def load_source_health(self, now):
        self.health_calls += 1
        return [], None

    def list_datasources(self):
        return []

    def create_datasource(self, payload):
        raise AssertionError(payload)

    def delete_datasource(self, datasource_id):
        return False


def _result(name, status="success", item_count=2, error=None):
    return CrawlResult(
        source_name=name,
        status=status,
        item_count=item_count,
        error_message=error,
    )


def _status(minutes_ago, rss=None, x_results=None, rest=None):
    return CrawlStatus(
        rss_results=rss or [],
        x_results=x_results or [],
        rest_results=rest or [],
        total_items=0,
        execution_time=NOW - timedelta(minutes=minutes_ago),
    )


def _client(storage=None, log_client_factory=None, llm_log_client_factory=None):
    app = create_console_app(
        password="secret",
        storage=storage or _Storage(),
        log_client_factory=log_client_factory or _forbid_logs,
        llm_log_client_factory=llm_log_client_factory,
    )
    client = TestClient(app)
    return client


def _forbid_logs():
    raise AssertionError("Railway logs were requested")


def _login(client: TestClient, password="secret"):
    return client.post("/login", data={"password": password}, follow_redirects=False)


def test_console_refuses_to_start_without_password(monkeypatch):
    monkeypatch.delenv("CONSOLE_PASSWORD", raising=False)

    with pytest.raises(ValueError, match="CONSOLE_PASSWORD"):
        create_console_app(password="")

    assert main.run_console_service() == 1


def test_normalize_runtime_mode_accepts_console():
    logger = type("Logger", (), {"warning": lambda *args, **kwargs: None})()
    assert main.normalize_runtime_mode("console", logger) == "console"


def test_wrong_password_is_rejected_and_login_opens_the_home_page():
    client = _client()

    rejected = _login(client, "nope")
    assert rejected.status_code == 401
    assert "密码不正确" in rejected.text

    home = client.get("/", follow_redirects=False)
    assert home.status_code == 303
    assert home.headers["location"] == "/login"

    accepted = _login(client, "secret")
    assert accepted.status_code == 303
    page = client.get("/")
    assert page.status_code == 200
    assert "爬取状态" in page.text


def test_login_locks_after_repeated_failures():
    client = _client()
    for _ in range(5):
        assert _login(client, "nope").status_code == 401
    locked = _login(client, "secret")
    assert locked.status_code == 429
    assert "尝试次数过多" in locked.text


def test_health_and_home_do_not_call_railway():
    storage = _Storage()
    calls = {"count": 0}

    def factory():
        calls["count"] += 1
        raise AssertionError("Railway logs were requested")

    client = _client(storage, factory)
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "healthy"}
    assert storage.health_calls == 0

    _login(client)
    assert client.get("/").status_code == 200
    assert storage.health_calls == 1
    assert calls["count"] == 0


def test_classify_source_health_covers_each_state_and_legacy_rows():
    statuses = [
        _status(0, rss=[_result("Fresh")], rest=[_result("Quiet", item_count=0)]),
        _status(
            5,
            rss=[
                _result("Fresh"),
                _result("Flaky", status="error", item_count=0, error="timeout"),
            ],
            x_results=[_result("Broken", status="error", item_count=0, error="auth")],
            rest=[_result("Quiet", item_count=0)],
        ),
        _status(
            10,
            rss=[_result("Fresh"), _result("Flaky")],
            x_results=[_result("Broken", status="error", item_count=0, error="auth")],
            rest=[_result("Quiet", item_count=0)],
        ),
        _status(20, rss=[_result("Stale")]),
    ]
    legacy = CrawlStatus.from_dict(
        {
            "rss_results": [_result("Fresh").to_dict()],
            "x_results": [],
            "total_items": 1,
            "execution_time": (NOW - timedelta(minutes=5)).isoformat(),
        }
    )
    assert legacy.rest_results == []

    rows = {
        (row.source_type, row.name): row
        for row in classify_source_health(
            [
                ("rss", "Fresh"),
                ("rss", "Flaky"),
                ("rss", "Stale"),
                ("x", "Broken"),
                ("rest_api", "Quiet"),
                ("rest_api", "New"),
            ],
            statuses,
            {("rss", "Fresh"): NOW - timedelta(minutes=4)},
            NOW,
        )
    }

    assert rows[("rss", "Fresh")].status == "ok"
    assert rows[("rss", "Fresh")].last_ingested_at == NOW - timedelta(minutes=4)
    assert rows[("rss", "Flaky")].status == "unstable"
    assert rows[("rss", "Stale")].status == "down"
    assert rows[("x", "Broken")].status == "down"
    assert rows[("x", "Broken")].last_error == "auth"
    assert rows[("rest_api", "Quiet")].status == "empty"
    assert rows[("rest_api", "New")].status == "unknown"


def _content_item(source_type: str, name: str, publish_time: datetime, suffix: str) -> ContentItem:
    return ContentItem(
        id=f"{source_type}-{name}-{suffix}",
        title=f"{name} {suffix}",
        content="body",
        url=f"https://example.com/{source_type}/{name}/{suffix}",
        publish_time=publish_time,
        source_name=name,
        source_type=source_type,
    )


def test_published_item_counts_follow_publish_time_window(tmp_path: Path):
    manager = DataManager(StorageConfig(database_path=str(tmp_path / "counts.db")))
    now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
    try:
        manager.add_content_items(
            [
                _content_item("rss", "Fresh", now - timedelta(hours=1), "recent"),
                _content_item("rss", "Fresh", now - timedelta(hours=24), "edge"),
                _content_item("rss", "Fresh", now - timedelta(hours=24, seconds=1), "old"),
                _content_item("rss", "Fresh", now + timedelta(minutes=5), "future"),
                _content_item("rest_api", "Quiet", now - timedelta(hours=2), "recent"),
                _content_item("x", "Fresh", now - timedelta(minutes=30), "other-type"),
            ]
        )
        counts = {
            (row["source_type"], row["source_name"]): row["item_count"]
            for row in manager.count_published_items_by_source(now - timedelta(hours=24), now)
        }
    finally:
        manager.close()

    assert counts == {
        ("rss", "Fresh"): 2,
        ("rest_api", "Quiet"): 1,
        ("x", "Fresh"): 1,
    }


def _published_count_cell(html: str, name: str) -> str:
    match = re.search(
        rf"<td>{name}</td>\s*<td>[^<]*</td>\s*<td>[^<]*</td>\s*<td>([^<]*)</td>",
        html,
    )
    assert match is not None, html
    return match.group(1).strip()


def test_health_page_counts_items_published_in_the_last_24_hours(tmp_path: Path):
    data_manager = DataManager(StorageConfig(database_path=str(tmp_path / "health.db")))
    storage = ConsoleStorage(data_manager, SQLiteDataSourceRepository(data_manager))
    now = datetime.now(timezone.utc)
    try:
        storage.repository.save(DataSource.create(name="CoinDesk", source_type="rss"))
        storage.repository.save(DataSource.create(name="Silent", source_type="rss"))
        data_manager.add_content_items(
            [
                _content_item("rss", "CoinDesk", now - timedelta(hours=1), "a"),
                _content_item("rss", "CoinDesk", now - timedelta(hours=2), "b"),
                _content_item("rss", "CoinDesk", now - timedelta(hours=30), "old"),
            ]
        )
        data_manager.save_crawl_status(
            CrawlStatus(
                rss_results=[_result("CoinDesk", item_count=7)],
                x_results=[],
                total_items=7,
                execution_time=now,
            )
        )
        client = _client(storage)
        _login(client)
        page = client.get("/")
        assert page.status_code == 200
        assert "<th>最近24小时条数</th>" in page.text
        assert _published_count_cell(page.text, "CoinDesk") == "2"
        assert _published_count_cell(page.text, "Silent") == "0"
    finally:
        data_manager.close()


def test_crawl_status_round_trip_keeps_rest_results_and_reads_legacy_rows(tmp_path: Path):
    manager = DataManager(StorageConfig(database_path=str(tmp_path / "crawl.db")))
    try:
        saved = CrawlStatus(
            rss_results=[],
            x_results=[],
            rest_results=[
                _result("Feed"),
                _result("Down", status="error", item_count=0, error="boom"),
            ],
            total_items=1,
            execution_time=NOW,
        )
        manager.save_crawl_status(saved)
        loaded = manager.get_recent_crawl_statuses(NOW - timedelta(hours=1))
        assert loaded[0].rest_results[0].source_name == "Feed"
        assert loaded[0].rest_results[1].status == "error"

        with manager._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO crawl_status
                (execution_time, total_items, rss_results, x_results)
                VALUES (?, ?, ?, ?)
                """,
                ((NOW - timedelta(minutes=1)).isoformat(), 0, "[]", "[]"),
            )
            conn.commit()

        legacy = manager.get_latest_crawl_status()
        assert legacy is not None
        assert any(
            item.rest_results == []
            for item in manager.get_recent_crawl_statuses(NOW - timedelta(hours=1))
        )
    finally:
        manager.close()


def test_datasource_pages_create_reject_duplicate_and_block_delete(tmp_path: Path):
    data_manager = DataManager(StorageConfig(database_path=str(tmp_path / "console.db")))
    storage = ConsoleStorage(data_manager, SQLiteDataSourceRepository(data_manager))
    client = _client(storage)
    _login(client)

    invalid = client.post(
        "/datasources",
        data={"source_type": "rss", "name": "CoinDesk", "rss_url": "not-a-url"},
    )
    assert invalid.status_code == 422
    assert "url" in invalid.text.lower() or "http" in invalid.text.lower()

    payload = {
        "source_type": "rss",
        "name": "CoinDesk",
        "tags": "Markets, markets",
        "rss_url": "https://www.coindesk.com/arc/outboundfeeds/rss",
        "description": "news",
    }
    created = client.post("/datasources", data=payload, follow_redirects=True)
    assert created.status_code == 200
    assert "CoinDesk" in created.text
    assert "<th>URL</th>" in created.text
    assert "<th>描述</th>" in created.text
    assert "配置摘要" not in created.text
    assert "https://www.coindesk.com/arc/outboundfeeds/rss" in created.text
    assert "description: news" in created.text

    duplicate = client.post("/datasources", data=payload)
    assert duplicate.status_code == 409
    assert "already exists" in duplicate.text

    missing = client.post("/datasources/missing-id/delete", follow_redirects=True)
    assert "数据源不存在" in missing.text

    datasource = storage.list_datasources()[0]
    job = IngestionJob.create(source_type="rss", source_name="CoinDesk")
    data_manager.upsert_ingestion_job(
        job_id=job.id,
        source_type=job.source_type,
        source_name=job.source_name,
        scheduled_at=job.scheduled_at,
        status=job.status,
        metadata=job.metadata,
    )
    blocked = client.post(f"/datasources/{datasource.id}/delete", follow_redirects=True)
    assert "Cannot delete" in blocked.text
    assert storage.list_datasources()

    summary = summarize_datasource_config(
        DataSource.create(
            name="API",
            source_type="rest_api",
            config_payload={
                "name": "API",
                "endpoint": "https://example.com/feed?api_key=secret",
                "method": "GET",
                "headers": {"Authorization": "Bearer secret"},
                "params": {},
                "response_mapping": {
                    "title_field": "title",
                    "content_field": "body",
                    "url_field": "url",
                    "time_field": "time",
                },
            },
        )
    )
    assert summary["endpoint"] == "https://example.com/feed"
    assert "secret" not in json.dumps(summary)
    data_manager.close()


def test_logs_page_renders_railway_errors_and_reports_config_errors():
    class _Logs:
        def fetch_error_logs(self, hours, service_name):
            assert hours == 1
            assert service_name == ANALYSIS_SERVICE_NAME
            return [
                type(
                    "Line",
                    (),
                    {
                        "timestamp": "2026-12-02T11:00:00Z",
                        "service_name": ANALYSIS_SERVICE_NAME,
                        "severity": "error",
                        "message": "database offline",
                    },
                )()
            ]

    client = _client(log_client_factory=lambda: _Logs())
    _login(client)
    page = client.get(f"/logs?hours=1&service={ANALYSIS_SERVICE_NAME}")
    assert page.status_code == 200
    assert "database offline" in page.text

    def broken():
        raise RailwayLogError("未配置 RAILWAY_API_TOKEN")

    client = _client(log_client_factory=broken)
    _login(client)
    failed = client.get("/logs")
    assert "未配置 RAILWAY_API_TOKEN" in failed.text
    assert client.get("/").status_code == 200


def test_railway_client_parses_error_logs_without_echoing_the_token():
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        requests.append(body)
        assert request.headers["project-access-token"] == "super-secret-token"
        assert "authorization" not in request.headers
        if "ProjectServices" in body["query"]:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "project": {
                            "services": {
                                "edges": [
                                    {"node": {"id": ANALYSIS_ID, "name": ANALYSIS_SERVICE_NAME}},
                                    {"node": {"id": INGESTION_ID, "name": INGESTION_SERVICE_NAME}},
                                ]
                            }
                        }
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "environmentLogs": [
                        {
                            "timestamp": "2026-12-02T11:59:00Z",
                            "severity": "error",
                            "message": json.dumps({"level": "ERROR", "message": "crawl failed"}),
                            "tags": {"serviceId": INGESTION_ID},
                        },
                        {
                            "timestamp": "2026-12-02T11:00:00Z",
                            "severity": "info",
                            "message": "ignore me",
                            "tags": {"serviceId": ANALYSIS_ID},
                        },
                    ]
                }
            },
        )

    client = RailwayLogClient(
        token="super-secret-token",
        project_id="project",
        environment_id="environment",
        transport=httpx.MockTransport(handler),
    )
    lines = client.fetch_error_logs(hours=6, service_name="all", now=NOW.replace(tzinfo=None))
    assert [line.message for line in lines] == ["crawl failed"]
    assert lines[0].service_name == INGESTION_SERVICE_NAME
    log_query = requests[1]
    assert f"@service:{ANALYSIS_ID}" in log_query["variables"]["filter"]
    assert "@level:error" in log_query["variables"]["filter"]
    assert "super-secret-token" not in json.dumps(log_query)

    denied = RailwayLogClient(
        token="super-secret-token",
        project_id="project",
        environment_id="environment",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"errors": [{"message": "bad token super-secret-token"}]},
            )
        ),
    )
    with pytest.raises(RailwayLogError) as exc_info:
        denied.fetch_error_logs(hours=6, now=NOW)
    assert "super-secret-token" not in str(exc_info.value)

    parsed = parse_environment_logs(
        {
            "data": {
                "environmentLogs": [
                    {
                        "timestamp": "2026-12-02T11:00:00Z",
                        "severity": "",
                        "message": '{"level":"ERROR","message":"still an error"}',
                        "tags": {"serviceId": ANALYSIS_ID},
                    }
                ]
            }
        },
        {ANALYSIS_SERVICE_NAME: ANALYSIS_ID},
    )
    assert parsed[0].message == "still an error"


def _prompt_client(tmp_path: Path):
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "analysis_prompt.md").write_text("分析原文\n", encoding="utf-8")
    (prompts_dir / "market_summary_prompt.md").write_text("市场原文\n", encoding="utf-8")
    data_manager = DataManager(StorageConfig(database_path=str(tmp_path / "console.db")))
    storage = ConsoleStorage(data_manager, SQLiteDataSourceRepository(data_manager))
    client = TestClient(
        create_console_app(
            password="secret",
            storage=storage,
            log_client_factory=_forbid_logs,
            prompts_dir=prompts_dir,
        )
    )
    return client, storage, data_manager, prompts_dir


def test_prompts_page_requires_login_and_lists_saves_and_rejects_bad_text(tmp_path: Path):
    client, storage, data_manager, prompts_dir = _prompt_client(tmp_path)
    try:
        locked = client.get("/prompts", follow_redirects=False)
        assert locked.status_code == 303
        assert locked.headers["location"] == "/login"

        _login(client)
        page = client.get("/prompts")
        assert page.status_code == 200
        assert "提示词" in page.text
        assert "新闻分析" in page.text
        assert "市场快照" in page.text
        assert "分析原文" in page.text
        assert 'href="/prompts"' in client.get("/").text

        empty = client.post("/prompts/analysis_prompt.md", data={"body": "   "})
        assert empty.status_code == 422
        assert "提示词不能为空" in empty.text
        assert (
            prompts_dir.joinpath("analysis_prompt.md").read_text(encoding="utf-8") == "分析原文\n"
        )

        missing = client.post("/prompts/missing_prompt.md", data={"body": "不会写入"})
        assert missing.status_code == 404
        assert "未知的提示词" in missing.text

        saved = client.post(
            "/prompts/analysis_prompt.md",
            data={"body": "分析已改"},
            follow_redirects=True,
        )
        assert saved.status_code == 200
        assert "提示词已保存" in saved.text
        assert "分析已改" in saved.text
        assert prompts_dir.joinpath("analysis_prompt.md").read_text(encoding="utf-8") == "分析已改"
        assert data_manager.get_prompt_document("analysis_prompt.md") == "分析已改"
        listed, list_error = storage.list_prompts(prompts_dir)
        assert list_error is None
        assert listed[0]["body"] == "分析已改"

        replaced = client.post(
            "/prompts/analysis_prompt.md",
            data={"body": "分析第二版"},
            follow_redirects=True,
        )
        assert "分析第二版" in replaced.text
        assert "分析已改" not in replaced.text
    finally:
        data_manager.close()


def test_saved_prompt_overrides_the_file_for_analysis(tmp_path: Path):
    prompt = tmp_path / "analysis_prompt.md"
    prompt.write_text("file copy", encoding="utf-8")
    data_manager = DataManager(StorageConfig(database_path=str(tmp_path / "prompts.db")))
    bind_prompt_documents(data_manager)
    try:
        assert load_prompt_text(prompt) == "file copy"
        data_manager.save_prompt_document("analysis_prompt.md", "saved copy")
        assert load_prompt_text(prompt) == "saved copy"
        assert CategoryParser(str(prompt))._load_prompt_file() == "saved copy"
    finally:
        unbind_prompt_documents()
        data_manager.close()
        assert load_prompt_text(prompt) == "file copy"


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


def _watchlist_client(tmp_path: Path):
    data_manager = DataManager(StorageConfig(database_path=str(tmp_path / "watchlist-console.db")))
    storage = ConsoleStorage(data_manager, SQLiteDataSourceRepository(data_manager))
    client = _client(storage)
    return client, storage, data_manager


def _watchlist_payload(document):
    return [item.to_dict() for item in document.items]


def _item_named(items, name):
    matches = [item for item in items if item.name == name]
    assert len(matches) == 1, f"expected one item named {name}"
    return matches[0]


def test_watchlist_page_requires_login_and_lists_defaults(tmp_path: Path):
    client, storage, data_manager = _watchlist_client(tmp_path)
    try:
        locked = client.get("/watchlist", follow_redirects=False)
        assert locked.status_code == 303
        assert locked.headers["location"] == "/login"

        _login(client)
        page = client.get("/watchlist")
        assert page.status_code == 200
        assert "观察名单" in page.text
        assert "Nvidia" in page.text
        assert "QQQ" in page.text
        assert 'href="/watchlist"' in client.get("/").text
        assert "setInterval" not in page.text
        assert "yahoo" not in page.text.lower()
        assert "binance" not in page.text.lower()
        document = storage.get_watchlist()
        assert f"当前版本 {document.version}" in page.text
    finally:
        data_manager.close()


def test_watchlist_save_updates_aliases_and_independent_toggles(tmp_path: Path):
    client, storage, data_manager = _watchlist_client(tmp_path)
    try:
        _login(client)
        document = storage.get_watchlist()
        items = _watchlist_payload(document)
        nvidia = next(item for item in items if item["symbol"] == "NVDA")
        nvidia["aliases"] = ["英伟达"]
        nvidia["news_enabled"] = True
        nvidia["market_enabled"] = False
        qqq = next(item for item in items if item["symbol"] == "QQQ")
        qqq["news_enabled"] = False
        qqq["market_enabled"] = True

        saved = client.post(
            "/watchlist",
            data={
                "action": "save",
                "version": str(document.version),
                "items_json": json.dumps(items),
            },
            follow_redirects=True,
        )
        assert saved.status_code == 200
        assert "观察名单已保存" in saved.text
        latest = storage.get_watchlist()
        saved_nvidia = _item_named(latest.items, "Nvidia")
        saved_qqq = _item_named(latest.items, "QQQ")
        assert saved_nvidia.aliases == ("英伟达",)
        assert saved_nvidia.news_enabled is True
        assert saved_nvidia.market_enabled is False
        assert saved_qqq.news_enabled is False
        assert saved_qqq.market_enabled is True
        assert "英伟达" in saved.text
    finally:
        data_manager.close()


def test_watchlist_batch_add_dedupes_and_keeps_existing_settings(tmp_path: Path):
    client, storage, data_manager = _watchlist_client(tmp_path)
    try:
        _login(client)
        document = storage.get_watchlist()
        items = _watchlist_payload(document)
        nvidia = next(item for item in items if item["symbol"] == "NVDA")
        nvidia["aliases"] = ["GPU"]
        nvidia["news_enabled"] = False
        nvidia["market_enabled"] = True

        drafted = client.post(
            "/watchlist",
            data={
                "action": "batch_add",
                "version": str(document.version),
                "items_json": json.dumps(items),
                "batch_market": "us",
                "batch_codes": "NVDA, TSLA\nNVDA",
            },
        )
        assert drafted.status_code == 200
        assert "已加入 1 个代码" in drafted.text
        assert "已跳过" in drafted.text
        assert "NVDA" in drafted.text
        assert "Watchlist item" not in drafted.text
        assert "TSLA" in drafted.text
        assert "GPU" in drafted.text
        unchanged = storage.get_watchlist()
        assert unchanged.version == document.version
        assert all(item.symbol != "TSLA" for item in unchanged.items)

        saved = client.post(
            "/watchlist",
            data={
                "action": "save",
                "version": str(document.version),
                "items_json": json.dumps(
                    items
                    + [
                        {
                            "id": "wl-tsla",
                            "name": "TSLA",
                            "aliases": [],
                            "market": "us",
                            "symbol": "TSLA",
                            "news_enabled": True,
                            "market_enabled": True,
                        }
                    ]
                ),
            },
            follow_redirects=True,
        )
        assert "观察名单已保存" in saved.text
        latest = storage.get_watchlist()
        saved_nvidia = _item_named(latest.items, "Nvidia")
        assert saved_nvidia.aliases == ("GPU",)
        assert saved_nvidia.news_enabled is False
        assert saved_nvidia.market_enabled is True
        assert any(item.symbol == "TSLA" for item in latest.items)
    finally:
        data_manager.close()


def test_watchlist_invalid_save_keeps_draft_and_item_errors(tmp_path: Path):
    client, storage, data_manager = _watchlist_client(tmp_path)
    try:
        _login(client)
        document = storage.get_watchlist()
        items = _watchlist_payload(document)
        items.append(
            {
                "id": "wl-broken",
                "name": "Broken Co",
                "aliases": [],
                "market": "us",
                "symbol": "",
                "news_enabled": True,
                "market_enabled": True,
            }
        )
        items[0]["name"] = ""

        failed = client.post(
            "/watchlist",
            data={
                "action": "save",
                "version": str(document.version),
                "items_json": json.dumps(items),
            },
        )
        assert failed.status_code == 422
        assert "草稿已保留" in failed.text
        assert "Broken Co：开启行情监控时需要代码" in failed.text
        assert "名称不能为空" in failed.text
        assert "Watchlist item" not in failed.text
        latest = storage.get_watchlist()
        assert latest.version == document.version
        assert all(item.id != "wl-broken" for item in latest.items)

        bad_aliases = _watchlist_payload(document)
        bad_aliases[0]["aliases"] = 123
        bad_aliases[0]["name"] = "Alias Draft"
        alias_failed = client.post(
            "/watchlist",
            data={
                "action": "save",
                "version": str(document.version),
                "items_json": json.dumps(bad_aliases),
            },
        )
        assert alias_failed.status_code == 422
        assert "草稿已保留" in alias_failed.text
        assert "Alias Draft" in alias_failed.text
        assert "别名必须是列表" in alias_failed.text
        latest = storage.get_watchlist()
        assert latest.version == document.version
        assert all(item.name != "Alias Draft" for item in latest.items)
    finally:
        data_manager.close()


def test_watchlist_stale_version_asks_to_refresh(tmp_path: Path):
    client, storage, data_manager = _watchlist_client(tmp_path)
    try:
        _login(client)
        document = storage.get_watchlist()
        first_items = _watchlist_payload(document)[:1]
        saved = client.post(
            "/watchlist",
            data={
                "action": "save",
                "version": str(document.version),
                "items_json": json.dumps(first_items),
            },
            follow_redirects=True,
        )
        assert "观察名单已保存" in saved.text

        stale = client.post(
            "/watchlist",
            data={
                "action": "save",
                "version": str(document.version),
                "items_json": json.dumps(_watchlist_payload(document)),
            },
        )
        assert stale.status_code == 409
        assert "请刷新" in stale.text
        assert "Nvidia" in stale.text
        latest = storage.get_watchlist()
        assert latest.version == document.version + 1
        assert len(latest.items) == 1
    finally:
        data_manager.close()


def test_watchlist_pause_and_empty_save_do_not_refill_defaults(tmp_path: Path):
    client, storage, data_manager = _watchlist_client(tmp_path)
    try:
        _login(client)
        document = storage.get_watchlist()
        items = _watchlist_payload(document)
        nvidia = next(item for item in items if item["symbol"] == "NVDA")
        nvidia["news_enabled"] = False
        nvidia["market_enabled"] = False

        paused = client.post(
            "/watchlist",
            data={
                "action": "save",
                "version": str(document.version),
                "items_json": json.dumps(items),
            },
            follow_redirects=True,
        )
        assert "观察名单已保存" in paused.text
        latest = storage.get_watchlist()
        saved_nvidia = _item_named(latest.items, "Nvidia")
        assert saved_nvidia.news_enabled is False
        assert saved_nvidia.market_enabled is False
        assert "已暂停" in paused.text

        cleared = client.post(
            "/watchlist",
            data={
                "action": "save",
                "version": str(latest.version),
                "items_json": "[]",
            },
            follow_redirects=True,
        )
        assert "观察名单已保存" in cleared.text
        empty = storage.get_watchlist()
        assert empty.items == ()
        page = client.get("/watchlist")
        assert "名单是空的" in page.text
        assert storage.get_watchlist().items == ()
    finally:
        data_manager.close()
