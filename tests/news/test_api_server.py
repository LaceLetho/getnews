from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, TypedDict, cast
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from crypto_news_analyzer import api_server
from crypto_news_analyzer.domain.models import (
    AnalysisRequest,
    DataSource,
    IngestionJob,
)
from crypto_news_analyzer.models import StorageConfig
from crypto_news_analyzer.storage.data_manager import DataManager
from crypto_news_analyzer.storage.repositories import (
    SQLiteAnalysisRepository,
    SQLiteDataSourceRepository,
)


class _LoggedRow(TypedDict):
    chat_id: str
    time_window_hours: int
    items_count: int
    success: bool
    error_message: Optional[str]
    execution_time: datetime


class _CachedMessage(TypedDict):
    title: str
    body: str
    category: str
    time: str
    recipient_key: Optional[str]
    sent_at: datetime


def _authorized_headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-api-key"}


def _analyze_request(hours: int = 1, user_id: str = "user-123") -> dict[str, object]:
    return {"hours": hours, "user_id": user_id}


CHAT_REPORT = "# Chat Report"
INTERLEAVED_DOCUMENT = (
    "12月30日13:00|虚拟币|BTC+0.42%|ETH-0.18%|HYPE-1.20%\n"
    "12月30日13:02|*某条消息标题*\n"
    "正文\n"
    "12月30日13:02|example\n"
    "12月30日13:30|股票|0700.HK+0.15%\n"
    "12月30日14:00|虚拟币|BTC-0.11%|ETH+0.05%\n"
    "12月30日14:00|股票|NVDA-1.05%\n"
    "\n"
    "---\n"
    "\n"
    "报告中的时区是北京时间（UTC+8）\n"
    "报告中的标的涨跌幅是 1 小时内的涨跌幅"
)


def _rss_datasource_request(
    name: str = "CoinDesk",
    tags: Optional[list[str]] = None,
    url: str = "https://www.coindesk.com/arc/outboundfeeds/rss/",
) -> dict[str, object]:
    return {
        "source_type": "rss",
        "name": name,
        "tags": tags or [],
        "config_payload": {
            "name": name,
            "url": url,
            "description": "Industry news",
        },
    }


def _x_datasource_request(
    name: str = "Whale Watch",
    tags: Optional[list[str]] = None,
    url: str = "https://x.com/i/lists/1234567890",
    source_subtype: str = "list",
) -> dict[str, object]:
    return {
        "source_type": "x",
        "tags": tags or [],
        "config_payload": {
            "name": name,
            "url": url,
            "type": source_subtype,
        },
    }


def _rest_api_datasource_request(
    name: str = "Newswire API",
    tags: Optional[list[str]] = None,
    endpoint: str = "https://api.example.com/news",
    method: str = "GET",
    headers: Optional[dict[str, object]] = None,
    params: Optional[dict[str, object]] = None,
) -> dict[str, object]:
    return {
        "source_type": "rest_api",
        "tags": tags or [],
        "config_payload": {
            "name": name,
            "endpoint": endpoint,
            "method": method,
            "headers": headers or {},
            "params": params or {},
            "response_mapping": {
                "title_field": "title",
                "content_field": "body",
                "url_field": "url",
                "time_field": "published_at",
            },
        },
    }


class _FakeDataManager:
    def __init__(self, database_url: Optional[str] = None):
        self.database_url = database_url
        self.logged_rows: list[_LoggedRow] = []

    def log_analysis_execution(
        self,
        chat_id: str,
        time_window_hours: int,
        items_count: int,
        success: bool,
        error_message: Optional[str] = None,
    ) -> None:
        self.logged_rows.append(
            {
                "chat_id": chat_id,
                "time_window_hours": time_window_hours,
                "items_count": items_count,
                "success": success,
                "error_message": error_message,
                "execution_time": datetime.now(timezone.utc),
            }
        )

    def get_last_successful_analysis_time(self, chat_id: str) -> Optional[datetime]:
        for row in reversed(self.logged_rows):
            if row["chat_id"] == chat_id and row["success"]:
                return row["execution_time"]
        return None


class _FakeCacheManager:
    def __init__(self):
        self.cached_messages: list[_CachedMessage] = []

    def cache_sent_messages(
        self,
        messages: list[dict[str, object]],
        recipient_key: Optional[str] = None,
    ) -> int:
        sent_at = datetime.now(timezone.utc)
        for message in messages:
            self.cached_messages.append(
                {
                    "title": cast(str, message["title"]),
                    "body": cast(str, message["body"]),
                    "category": cast(str, message["category"]),
                    "time": cast(str, message["time"]),
                    "recipient_key": recipient_key,
                    "sent_at": sent_at,
                }
            )
        return len(messages)

    def get_recipient_cached_titles(
        self, recipient_key: str, since: datetime, until: datetime
    ) -> list[str]:
        return [
            str(message["title"])
            for message in self.cached_messages
            if message["recipient_key"] == recipient_key and since <= message["sent_at"] <= until
        ]

    def age_cached_messages(self, hours: int) -> None:
        for message in self.cached_messages:
            message["sent_at"] = cast(datetime, message["sent_at"]) - timedelta(hours=hours)


class _FakeCommandHandler:
    def __init__(self, uses_webhook: bool = False):
        self._uses_webhook = uses_webhook
        self.initialize_webhook_called = False
        self.shutdown_webhook_called = False
        self.handled_updates: list[dict[str, object]] = []
        self.last_secret_token: Optional[str] = None

    def uses_webhook(self) -> bool:
        return self._uses_webhook

    async def initialize_webhook(self) -> str:
        self.initialize_webhook_called = True
        return "https://example.com/telegram/webhook"

    async def shutdown_webhook(self) -> None:
        self.shutdown_webhook_called = True

    def get_webhook_secret_token(self) -> str:
        return "expected-secret"

    async def handle_webhook_update(
        self,
        update_data: dict[str, object],
        secret_token: Optional[str] = None,
    ) -> None:
        if secret_token != "expected-secret":
            raise PermissionError("Invalid Telegram webhook secret token")
        self.last_secret_token = secret_token
        self.handled_updates.append(update_data)


class _FakeController:
    def __init__(
        self,
        analysis_repository: Optional[SQLiteAnalysisRepository] = None,
        datasource_repository: Optional[SQLiteDataSourceRepository] = None,
        command_handler: Optional[object] = None,
        storage_config: Optional[StorageConfig] = None,
    ):
        self.analysis_repository = analysis_repository
        self.datasource_repository = datasource_repository
        self.command_handler = command_handler
        self.storage_config = storage_config or StorageConfig()
        self.data_manager = _FakeDataManager(database_url=self.storage_config.database_url)
        self.cache_manager = _FakeCacheManager()
        self.analyze_calls: list[dict[str, object]] = []
        self.failed_user_ids: set[str] = set()

        self.config_manager = Mock()
        self.config_manager.get_analysis_config.return_value = {
            "max_analysis_window_hours": 24,
            "min_analysis_window_hours": 1,
        }

        self.initialize_system_called = False
        self.start_scheduler_called = False
        self.stop_scheduler_called = False
        self.start_command_listener_called = False
        self.stop_command_listener_called = False

    @staticmethod
    def _normalize_manual_recipient_key(manual_source: str, recipient_id: str) -> str:
        return f"{manual_source}:{str(recipient_id).strip()}"

    def initialize_system(self) -> bool:
        self.initialize_system_called = True
        return True

    def start_scheduler(self) -> None:
        self.start_scheduler_called = True

    def stop_scheduler(self) -> None:
        self.stop_scheduler_called = True

    def start_command_listener(self) -> None:
        self.start_command_listener_called = True

    def stop_command_listener(self) -> None:
        self.stop_command_listener_called = True

    def _record_manual_analysis_success(
        self,
        recipient_key: str,
        time_window_hours: int,
        items_count: int,
    ) -> None:
        self.data_manager.log_analysis_execution(
            chat_id=recipient_key,
            time_window_hours=time_window_hours,
            items_count=items_count,
            success=True,
        )

    def _persist_manual_analysis_success(
        self,
        recipient_key: str,
        time_window_hours: int,
        items_count: int,
        final_report_messages: Optional[list[dict[str, object]]] = None,
    ) -> None:
        if final_report_messages:
            self.cache_manager.cache_sent_messages(
                final_report_messages,
                recipient_key=recipient_key,
            )

        self._record_manual_analysis_success(
            recipient_key=recipient_key,
            time_window_hours=time_window_hours,
            items_count=items_count,
        )

    def analyze_by_time_window(
        self,
        chat_id: str,
        time_window_hours: int,
        manual_source: str = "telegram",
    ) -> dict[str, object]:
        recipient_key = self._normalize_manual_recipient_key(manual_source, chat_id)
        now = datetime.now(timezone.utc)
        historical_titles = self.cache_manager.get_recipient_cached_titles(
            recipient_key,
            since=now - timedelta(hours=48),
            until=now - timedelta(hours=time_window_hours),
        )
        self.analyze_calls.append(
            {
                "chat_id": chat_id,
                "manual_source": manual_source,
                "historical_titles": historical_titles,
            }
        )

        if chat_id in self.failed_user_ids:
            self.data_manager.log_analysis_execution(
                chat_id=recipient_key,
                time_window_hours=time_window_hours,
                items_count=0,
                success=False,
                error_message=f"forced failure for {chat_id}",
            )
            return {
                "success": False,
                "report_content": "",
                "document_content": "",
                "items_processed": 0,
                "errors": [f"forced failure for {chat_id}"],
                "final_report_messages": [],
            }

        call_count = sum(1 for call in self.analyze_calls if call["chat_id"] == chat_id)
        title = f"title-{chat_id}-run-{call_count}"
        return {
            "success": True,
            "report_content": f"# Report {chat_id} run {call_count}",
            "document_content": f"{INTERLEAVED_DOCUMENT}\n{chat_id}-run-{call_count}",
            "items_processed": 1,
            "errors": [],
            "final_report_messages": [
                {
                    "title": title,
                    "body": f"body-{title}",
                    "category": "Test Category",
                    "time": "Fri, 27 Mar 2026 00:00:00 +0000",
                }
            ],
        }


@pytest.fixture(autouse=True)
def api_key_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("API_KEY", "test-api-key")


@pytest.fixture
def db_analysis_repository(tmp_path: Path):
    db_path = tmp_path / "api_server_jobs.db"
    data_manager = DataManager(StorageConfig(database_path=str(db_path)))
    repository = SQLiteAnalysisRepository(data_manager)
    yield {"repo": repository, "db_path": db_path, "manager": data_manager}
    data_manager.close()


@pytest.fixture
def db_datasource_repository(tmp_path: Path):
    db_path = tmp_path / "api_server_datasources.db"
    data_manager = DataManager(StorageConfig(database_path=str(db_path)))
    repository = SQLiteDataSourceRepository(data_manager)
    yield {"repo": repository, "db_path": db_path, "manager": data_manager}
    data_manager.close()


def _build_test_app(
    monkeypatch: pytest.MonkeyPatch,
    controller: _FakeController,
    enable_scheduler: bool = False,
    enable_telegram: bool = False,
):
    monkeypatch.setattr(api_server, "MainController", lambda *_args, **_kwargs: controller)
    return api_server.create_api_server(
        "./config.jsonc",
        enable_scheduler=enable_scheduler,
        enable_telegram=enable_telegram,
    )


def _app_state(client: TestClient) -> api_server.AppState:
    app = cast(object, client.app)
    state = getattr(app, "state")
    return cast(api_server.AppState, getattr(state, "app_state"))


def _enqueue_and_run_job(
    client: TestClient,
    user_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> str:
    app_state = _app_state(client)
    monkeypatch.setattr(app_state.analyze_executor, "submit", lambda *_args, **_kwargs: None)
    response = client.post(
        "/analyze",
        headers=_authorized_headers(),
        json=_analyze_request(hours=1, user_id=user_id),
    )
    assert response.status_code == 202
    job_id = str(response.json()["job_id"])
    api_server._run_analyze_job(job_id, app_state)
    return job_id


def test_health_check_reports_initialized_state(monkeypatch: pytest.MonkeyPatch):
    app = _build_test_app(monkeypatch, _FakeController())

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "healthy", "initialized": True}


def test_analyze_requires_valid_api_key(monkeypatch: pytest.MonkeyPatch):
    app = _build_test_app(monkeypatch, _FakeController())

    with TestClient(app) as client:
        response = client.post("/analyze", json=_analyze_request(hours=1))

    assert response.status_code == 401


def test_analyze_returns_service_unavailable_when_controller_missing(
    monkeypatch: pytest.MonkeyPatch,
):
    app = _build_test_app(monkeypatch, _FakeController())

    with TestClient(app) as client:
        _app_state(client).controller = None
        response = client.post(
            "/analyze",
            headers=_authorized_headers(),
            json=_analyze_request(hours=1),
        )

    assert response.status_code == 503
    assert response.json() == {"detail": "System not initialized"}


def test_analyze_caps_requested_window_and_enqueues_job(
    monkeypatch: pytest.MonkeyPatch,
):
    app = _build_test_app(monkeypatch, _FakeController())
    captured: dict[str, object] = {}

    def _fake_enqueue(
        hours: int, user_id: str, state: api_server.AppState
    ) -> api_server.AnalyzeJobRecord:
        captured["hours"] = hours
        captured["user_id"] = user_id
        captured["controller_matches_state"] = state.controller is not None
        return api_server.AnalyzeJobRecord(
            job_id="job-123",
            user_id=user_id,
            status="queued",
            time_window_hours=hours,
            created_at="2026-03-26T00:00:00+00:00",
        )

    monkeypatch.setattr(api_server, "enqueue_analyze_job", _fake_enqueue)

    with TestClient(app) as client:
        response = client.post(
            "/analyze",
            headers=_authorized_headers(),
            json=_analyze_request(hours=72, user_id="  user_123  "),
        )

    assert response.status_code == 202
    assert captured == {
        "hours": 24,
        "user_id": "user_123",
        "controller_matches_state": True,
    }
    assert response.json() == {
        "success": True,
        "job_id": "job-123",
        "status": "queued",
        "time_window_hours": 24,
        "status_url": "/analyze/job-123",
        "result_url": "/analyze/job-123/result",
        "warning": (
            "Requested 72h exceeds the maximum of 24h; " "analysis window has been capped to 24h"
        ),
    }


def test_analyze_rejects_request_below_min_window(monkeypatch: pytest.MonkeyPatch):
    fake_controller = _FakeController()
    fake_controller.config_manager.get_analysis_config.return_value = {
        "max_analysis_window_hours": 24,
        "min_analysis_window_hours": 2,
    }
    app = _build_test_app(monkeypatch, fake_controller)

    with TestClient(app) as client:
        response = client.post(
            "/analyze",
            headers=_authorized_headers(),
            json=_analyze_request(hours=1),
        )

    assert response.status_code == 400
    assert response.json() == {"detail": "Hours must be at least 2"}


def test_analyze_status_returns_job_state(
    monkeypatch: pytest.MonkeyPatch,
    db_analysis_repository,
):
    repo = cast(SQLiteAnalysisRepository, db_analysis_repository["repo"])
    repo.save(
        AnalysisRequest(
            id="job-123",
            recipient_key="api:user-123",
            time_window_hours=6,
            created_at=datetime.fromisoformat("2026-03-26T00:00:00+00:00"),
            status="running",
            started_at=datetime.fromisoformat("2026-03-26T00:00:03+00:00"),
            source="api",
        )
    )

    app = _build_test_app(monkeypatch, _FakeController(analysis_repository=repo))
    with TestClient(app) as client:
        response = client.get("/analyze/job-123", headers=_authorized_headers())

    assert response.status_code == 200
    assert response.json() == {
        "success": False,
        "job_id": "job-123",
        "status": "running",
        "time_window_hours": 6,
        "created_at": "2026-03-26T00:00:00+00:00",
        "started_at": "2026-03-26T00:00:03+00:00",
        "completed_at": None,
        "items_processed": 0,
        "error": None,
        "result_available": False,
    }


def test_analyze_result_returns_queued_payload(
    monkeypatch: pytest.MonkeyPatch,
    db_analysis_repository,
):
    repo = cast(SQLiteAnalysisRepository, db_analysis_repository["repo"])
    repo.save(
        AnalysisRequest(
            id="job-123",
            recipient_key="api:user-123",
            time_window_hours=2,
            created_at=datetime.fromisoformat("2026-03-26T00:00:00+00:00"),
            status="queued",
            source="api",
        )
    )
    app = _build_test_app(monkeypatch, _FakeController(analysis_repository=repo))

    with TestClient(app) as client:
        response = client.get("/analyze/job-123/result", headers=_authorized_headers())

    assert response.status_code == 200
    assert response.json() == {
        "success": False,
        "job_id": "job-123",
        "status": "queued",
        "report": "",
        "items_processed": 0,
        "time_window_hours": 2,
        "error": None,
    }


def test_analyze_result_returns_completed_payload(
    monkeypatch: pytest.MonkeyPatch,
    db_analysis_repository,
):
    repo = cast(SQLiteAnalysisRepository, db_analysis_repository["repo"])
    repo.save(
        AnalysisRequest(
            id="job-123",
            recipient_key="api:user-123",
            time_window_hours=2,
            created_at=datetime.fromisoformat("2026-03-26T00:00:00+00:00"),
            status="completed",
            started_at=datetime.fromisoformat("2026-03-26T00:00:03+00:00"),
            completed_at=datetime.fromisoformat("2026-03-26T00:01:00+00:00"),
            result={
                "success": True,
                "report_content": CHAT_REPORT,
                "document_content": INTERLEAVED_DOCUMENT,
                "items_processed": 3,
                "errors": [],
                "final_report_messages": [],
                "success_persisted": True,
            },
            source="api",
        )
    )
    app = _build_test_app(monkeypatch, _FakeController(analysis_repository=repo))

    with TestClient(app) as client:
        response = client.get("/analyze/job-123/result", headers=_authorized_headers())

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "job_id": "job-123",
        "status": "completed",
        "report": INTERLEAVED_DOCUMENT,
        "items_processed": 3,
        "time_window_hours": 2,
        "error": None,
    }
    assert "12月30日13:00|虚拟币|BTC+0.42%|ETH-0.18%|HYPE-1.20%" in response.json()["report"]
    assert "12月30日13:02|example" in response.json()["report"]
    assert response.json()["report"] != CHAT_REPORT


def test_analyze_result_falls_back_to_report_content_for_old_jobs(
    monkeypatch: pytest.MonkeyPatch,
    db_analysis_repository,
):
    repo = cast(SQLiteAnalysisRepository, db_analysis_repository["repo"])
    repo.save(
        AnalysisRequest(
            id="job-old",
            recipient_key="api:user-123",
            time_window_hours=2,
            created_at=datetime.fromisoformat("2026-03-26T00:00:00+00:00"),
            status="completed",
            started_at=datetime.fromisoformat("2026-03-26T00:00:03+00:00"),
            completed_at=datetime.fromisoformat("2026-03-26T00:01:00+00:00"),
            result={
                "success": True,
                "report_content": "# Report",
                "items_processed": 3,
                "errors": [],
                "final_report_messages": [],
                "success_persisted": True,
            },
            source="api",
        )
    )
    app = _build_test_app(monkeypatch, _FakeController(analysis_repository=repo))

    with TestClient(app) as client:
        response = client.get("/analyze/job-old/result", headers=_authorized_headers())

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "job_id": "job-old",
        "status": "completed",
        "report": "# Report",
        "items_processed": 3,
        "time_window_hours": 2,
        "error": None,
    }


def test_analyze_result_falls_back_when_document_content_is_empty(
    monkeypatch: pytest.MonkeyPatch,
    db_analysis_repository,
):
    repo = cast(SQLiteAnalysisRepository, db_analysis_repository["repo"])
    repo.save(
        AnalysisRequest(
            id="job-empty-document",
            recipient_key="api:user-123",
            time_window_hours=2,
            created_at=datetime.fromisoformat("2026-03-26T00:00:00+00:00"),
            status="completed",
            started_at=datetime.fromisoformat("2026-03-26T00:00:03+00:00"),
            completed_at=datetime.fromisoformat("2026-03-26T00:01:00+00:00"),
            result={
                "success": True,
                "report_content": CHAT_REPORT,
                "document_content": "",
                "items_processed": 3,
                "errors": [],
                "final_report_messages": [],
                "success_persisted": True,
            },
            source="api",
        )
    )
    app = _build_test_app(monkeypatch, _FakeController(analysis_repository=repo))

    with TestClient(app) as client:
        response = client.get("/analyze/job-empty-document/result", headers=_authorized_headers())

    assert response.status_code == 200
    assert response.json()["report"] == CHAT_REPORT


@pytest.mark.parametrize("user_id", ["", "   ", "has space", "user!", "中文", "a" * 129])
def test_analyze_user_id_invalid_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    user_id: str,
):
    app = _build_test_app(monkeypatch, _FakeController())

    with TestClient(app) as client:
        response = client.post(
            "/analyze",
            headers=_authorized_headers(),
            json=_analyze_request(hours=1, user_id=user_id),
        )

    assert response.status_code == 422
    assert any(error["loc"] == ["body", "user_id"] for error in response.json()["detail"])


def test_analyze_user_id_same_user_reuses_its_own_dedup_context(
    monkeypatch: pytest.MonkeyPatch,
    db_analysis_repository,
):
    repo = cast(SQLiteAnalysisRepository, db_analysis_repository["repo"])
    fake_controller = _FakeController(analysis_repository=repo)
    app = _build_test_app(monkeypatch, fake_controller)

    with TestClient(app) as client:
        first_job_id = _enqueue_and_run_job(client, "same-user", monkeypatch)
        first_result = client.get(f"/analyze/{first_job_id}/result", headers=_authorized_headers())
        assert first_result.status_code == 200
        fake_controller.cache_manager.age_cached_messages(hours=2)

        second_job_id = _enqueue_and_run_job(client, "same-user", monkeypatch)

        assert fake_controller.analyze_calls[0]["chat_id"] == "same-user"
        assert fake_controller.analyze_calls[0]["manual_source"] == "api"
        assert fake_controller.analyze_calls[0]["historical_titles"] == []
        assert fake_controller.analyze_calls[1]["historical_titles"] == ["title-same-user-run-1"]

        second_result = client.get(
            f"/analyze/{second_job_id}/result", headers=_authorized_headers()
        )
        assert second_result.status_code == 200


def test_analyze_user_id_different_users_remain_isolated(
    monkeypatch: pytest.MonkeyPatch,
    db_analysis_repository,
):
    repo = cast(SQLiteAnalysisRepository, db_analysis_repository["repo"])
    fake_controller = _FakeController(analysis_repository=repo)
    app = _build_test_app(monkeypatch, fake_controller)

    with TestClient(app) as client:
        first_job_id = _enqueue_and_run_job(client, "user-a", monkeypatch)
        first_result = client.get(f"/analyze/{first_job_id}/result", headers=_authorized_headers())
        assert first_result.status_code == 200
        fake_controller.cache_manager.age_cached_messages(hours=2)

        second_job_id = _enqueue_and_run_job(client, "user-b", monkeypatch)

        assert fake_controller.analyze_calls[0]["historical_titles"] == []
        assert fake_controller.analyze_calls[1]["historical_titles"] == []

        second_result = client.get(
            f"/analyze/{second_job_id}/result", headers=_authorized_headers()
        )
        assert second_result.status_code == 200
        assert [
            message["recipient_key"] for message in fake_controller.cache_manager.cached_messages
        ] == [
            "api:user-a",
            "api:user-b",
        ]


def test_analyze_user_id_failed_job_does_not_write_success_history_or_cache(
    monkeypatch: pytest.MonkeyPatch,
    db_analysis_repository,
):
    repo = cast(SQLiteAnalysisRepository, db_analysis_repository["repo"])
    fake_controller = _FakeController(analysis_repository=repo)
    fake_controller.failed_user_ids.add("broken-user")
    app = _build_test_app(monkeypatch, fake_controller)

    with TestClient(app) as client:
        failed_job_id = _enqueue_and_run_job(client, "broken-user", monkeypatch)
        failed_result = client.get(
            f"/analyze/{failed_job_id}/result", headers=_authorized_headers()
        )

    assert failed_result.status_code == 200
    assert failed_result.json()["success"] is False
    assert fake_controller.cache_manager.cached_messages == []
    assert [row["success"] for row in fake_controller.data_manager.logged_rows] == [False]


def test_analyze_job_persists_across_repository_reinitialization(
    monkeypatch: pytest.MonkeyPatch,
    db_analysis_repository,
):
    repo = cast(SQLiteAnalysisRepository, db_analysis_repository["repo"])
    fake_controller = _FakeController(analysis_repository=repo)
    app = _build_test_app(monkeypatch, fake_controller)

    with TestClient(app) as client:
        app_state = _app_state(client)
        monkeypatch.setattr(app_state.analyze_executor, "submit", lambda *_args, **_kwargs: None)

        accepted = client.post(
            "/analyze",
            headers=_authorized_headers(),
            json=_analyze_request(hours=1, user_id="persist-user"),
        )
        assert accepted.status_code == 202
        job_id = accepted.json()["job_id"]

        db_path = cast(Path, db_analysis_repository["db_path"])
        restart_manager = DataManager(StorageConfig(database_path=str(db_path)))
        restart_repo = SQLiteAnalysisRepository(restart_manager)
        _app_state(client).analysis_repository = restart_repo

        status_response = client.get(f"/analyze/{job_id}", headers=_authorized_headers())
        assert status_response.status_code == 200
        assert status_response.json()["job_id"] == job_id
        assert status_response.json()["status"] == "queued"

        api_server._run_analyze_job(job_id, _app_state(client))
        result_response = client.get(f"/analyze/{job_id}/result", headers=_authorized_headers())
        assert result_response.status_code == 200
        assert result_response.json()["success"] is True
        assert result_response.json()["report"] == (f"{INTERLEAVED_DOCUMENT}\npersist-user-run-1")
        assert result_response.json()["report"] != "# Report persist-user run 1"

        restart_manager.close()


def test_datasource_create_list_and_delete_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    db_datasource_repository,
):
    repo = cast(SQLiteDataSourceRepository, db_datasource_repository["repo"])
    app = _build_test_app(monkeypatch, _FakeController(datasource_repository=repo))

    with TestClient(app) as client:
        rss_response = client.post(
            "/datasources",
            headers=_authorized_headers(),
            json=_rss_datasource_request(tags=[" Markets ", "markets", "Layer2"]),
        )
        x_response = client.post(
            "/datasources",
            headers=_authorized_headers(),
            json=_x_datasource_request(tags=["Whales"]),
        )
        rest_response = client.post(
            "/datasources",
            headers=_authorized_headers(),
            json=_rest_api_datasource_request(
                headers={"Authorization": "Bearer super-secret"},
                params={"api_key": "super-secret", "limit": 10},
            ),
        )

        assert rss_response.status_code == 201
        assert x_response.status_code == 201
        assert rest_response.status_code == 201

        rss_body = rss_response.json()
        x_body = x_response.json()
        rest_body = rest_response.json()

        assert rss_body == {
            "success": True,
            "datasource": {
                "id": rss_body["datasource"]["id"],
                "name": "CoinDesk",
                "source_type": "rss",
                "tags": ["layer2", "markets"],
                "config_summary": {
                    "url": "https://www.coindesk.com/arc/outboundfeeds/rss/",
                    "description": "Industry news",
                },
            },
        }
        assert x_body["datasource"]["config_summary"] == {
            "url": "https://x.com/i/lists/1234567890",
            "type": "list",
        }
        assert rest_body["datasource"]["config_summary"] == {
            "endpoint": "https://api.example.com/news",
            "method": "GET",
            "response_mapping": {
                "title_field": "title",
                "content_field": "body",
                "url_field": "url",
                "time_field": "published_at",
            },
            "header_count": 1,
            "param_count": 2,
        }
        assert "super-secret" not in rest_response.text
        assert "Authorization" not in rest_response.text
        assert "api_key" not in rest_response.text

        list_response = client.get("/datasources", headers=_authorized_headers())
        assert list_response.status_code == 200
        assert list_response.json() == {
            "success": True,
            "datasources": [
                {
                    "id": rest_body["datasource"]["id"],
                    "name": "Newswire API",
                    "source_type": "rest_api",
                    "tags": [],
                    "config_summary": rest_body["datasource"]["config_summary"],
                },
                {
                    "id": rss_body["datasource"]["id"],
                    "name": "CoinDesk",
                    "source_type": "rss",
                    "tags": ["layer2", "markets"],
                    "config_summary": rss_body["datasource"]["config_summary"],
                },
                {
                    "id": x_body["datasource"]["id"],
                    "name": "Whale Watch",
                    "source_type": "x",
                    "tags": ["whales"],
                    "config_summary": x_body["datasource"]["config_summary"],
                },
            ],
        }
        assert "super-secret" not in list_response.text
        assert "Authorization" not in list_response.text
        assert "api_key" not in list_response.text

        delete_response = client.delete(
            f"/datasources/{x_body['datasource']['id']}",
            headers=_authorized_headers(),
        )
        assert delete_response.status_code == 204
        assert delete_response.text == ""

        after_delete_response = client.get("/datasources", headers=_authorized_headers())
        assert after_delete_response.status_code == 200
        assert [item["source_type"] for item in after_delete_response.json()["datasources"]] == [
            "rest_api",
            "rss",
        ]


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("post", "/datasources", _rss_datasource_request()),
        ("get", "/datasources", None),
        ("delete", "/datasources/test-id", None),
    ],
)
def test_datasource_endpoints_require_valid_api_key(
    monkeypatch: pytest.MonkeyPatch,
    db_datasource_repository,
    method: str,
    path: str,
    payload: Optional[dict[str, object]],
):
    repo = cast(SQLiteDataSourceRepository, db_datasource_repository["repo"])
    app = _build_test_app(monkeypatch, _FakeController(datasource_repository=repo))

    with TestClient(app) as client:
        request_method = getattr(client, method)
        if payload is None:
            response = request_method(path)
        else:
            response = request_method(path, json=payload)

    assert response.status_code == 401


def test_datasource_create_duplicate_returns_conflict(
    monkeypatch: pytest.MonkeyPatch,
    db_datasource_repository,
):
    repo = cast(SQLiteDataSourceRepository, db_datasource_repository["repo"])
    app = _build_test_app(monkeypatch, _FakeController(datasource_repository=repo))

    with TestClient(app) as client:
        first_response = client.post(
            "/datasources",
            headers=_authorized_headers(),
            json=_rss_datasource_request(),
        )
        second_response = client.post(
            "/datasources",
            headers=_authorized_headers(),
            json=_rss_datasource_request(),
        )

    assert first_response.status_code == 201
    assert second_response.status_code == 409
    assert second_response.json() == {"detail": "Datasource 'rss:CoinDesk' already exists"}


def test_datasource_delete_returns_conflict_when_active_ingestion_job_exists(
    monkeypatch: pytest.MonkeyPatch,
    db_datasource_repository,
):
    repo = cast(SQLiteDataSourceRepository, db_datasource_repository["repo"])
    data_manager = cast(DataManager, db_datasource_repository["manager"])
    datasource = repo.save(
        DataSource.create(
            name="CoinDesk",
            source_type="rss",
            config_payload={
                "name": "CoinDesk",
                "url": "https://www.coindesk.com/arc/outboundfeeds/rss/",
                "description": "Industry news",
            },
        )
    )
    pending_job = IngestionJob.create(source_type="rss", source_name="CoinDesk")
    data_manager.upsert_ingestion_job(
        job_id=pending_job.id,
        source_type=pending_job.source_type,
        source_name=pending_job.source_name,
        scheduled_at=pending_job.scheduled_at,
        status=pending_job.status,
        metadata=pending_job.metadata,
    )

    app = _build_test_app(monkeypatch, _FakeController(datasource_repository=repo))

    with TestClient(app) as client:
        response = client.delete(
            f"/datasources/{datasource.id}",
            headers=_authorized_headers(),
        )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Cannot delete datasource 'rss:CoinDesk' while matching ingestion jobs are active"
    }
    assert repo.get_by_id(datasource.id) is not None


def test_datasource_create_invalid_semantic_payload_returns_unprocessable_entity(
    monkeypatch: pytest.MonkeyPatch,
    db_datasource_repository,
):
    repo = cast(SQLiteDataSourceRepository, db_datasource_repository["repo"])
    app = _build_test_app(monkeypatch, _FakeController(datasource_repository=repo))

    with TestClient(app) as client:
        response = client.post(
            "/datasources",
            headers=_authorized_headers(),
            json=_x_datasource_request(source_subtype="search"),
        )

    assert response.status_code == 422
    assert response.json() == {"detail": "x.type must be one of: list, timeline"}


def test_datasource_create_invalid_structural_payload_returns_validation_error(
    monkeypatch: pytest.MonkeyPatch,
    db_datasource_repository,
):
    repo = cast(SQLiteDataSourceRepository, db_datasource_repository["repo"])
    app = _build_test_app(monkeypatch, _FakeController(datasource_repository=repo))

    with TestClient(app) as client:
        response = client.post(
            "/datasources",
            headers=_authorized_headers(),
            json={
                "source_type": "rss",
                "tags": ["markets"],
            },
        )

    assert response.status_code == 422
    assert any(error["loc"] == ["body", "config_payload"] for error in response.json()["detail"])


def test_create_api_server_lifespan_starts_requested_services_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
):
    fake_controller = _FakeController(command_handler=_FakeCommandHandler())
    app = _build_test_app(
        monkeypatch,
        fake_controller,
        enable_scheduler=False,
        enable_telegram=True,
    )

    with TestClient(app):
        pass

    assert fake_controller.initialize_system_called is True
    assert fake_controller.start_scheduler_called is False
    assert fake_controller.start_command_listener_called is True
    assert fake_controller.stop_scheduler_called is True
    assert fake_controller.stop_command_listener_called is True


def test_create_api_server_lifespan_keeps_scheduler_and_listener_disabled_by_default(
    monkeypatch: pytest.MonkeyPatch,
):
    fake_controller = _FakeController(command_handler=_FakeCommandHandler())
    app = _build_test_app(
        monkeypatch,
        fake_controller,
    )

    with TestClient(app):
        pass

    assert fake_controller.initialize_system_called is True
    assert fake_controller.start_scheduler_called is False
    assert fake_controller.start_command_listener_called is False
    assert fake_controller.stop_scheduler_called is True
    assert fake_controller.stop_command_listener_called is True


def test_create_api_server_lifespan_prefers_telegram_webhook_when_available(
    monkeypatch: pytest.MonkeyPatch,
):
    fake_handler = _FakeCommandHandler(uses_webhook=True)
    fake_controller = _FakeController(command_handler=fake_handler)
    app = _build_test_app(
        monkeypatch,
        fake_controller,
        enable_scheduler=False,
        enable_telegram=True,
    )

    with TestClient(app):
        pass

    assert fake_controller.initialize_system_called is True
    assert fake_controller.start_command_listener_called is False
    assert fake_handler.initialize_webhook_called is True
    assert fake_handler.shutdown_webhook_called is True
    assert fake_controller.stop_command_listener_called is False


def test_telegram_webhook_endpoint_passes_update_to_handler(
    monkeypatch: pytest.MonkeyPatch,
):
    fake_handler = _FakeCommandHandler(uses_webhook=True)
    fake_controller = _FakeController(command_handler=fake_handler)
    monkeypatch.setenv("TELEGRAM_WEBHOOK_PATH", "/telegram/webhook")
    app = _build_test_app(monkeypatch, fake_controller)

    with TestClient(app) as client:
        response = client.post(
            "/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "expected-secret"},
            json={"update_id": 123},
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert fake_handler.handled_updates == [{"update_id": 123}]
    assert fake_handler.last_secret_token == "expected-secret"


def test_telegram_webhook_endpoint_rejects_invalid_secret(
    monkeypatch: pytest.MonkeyPatch,
):
    fake_handler = _FakeCommandHandler(uses_webhook=True)
    fake_controller = _FakeController(command_handler=fake_handler)
    monkeypatch.setenv("TELEGRAM_WEBHOOK_PATH", "/telegram/webhook")
    app = _build_test_app(monkeypatch, fake_controller)

    with TestClient(app) as client:
        response = client.post(
            "/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong-secret"},
            json={"update_id": 123},
        )

    assert response.status_code == 403
    assert response.json() == {"detail": "Invalid Telegram webhook secret token"}


def test_health_check_returns_lightweight_response(monkeypatch: pytest.MonkeyPatch):
    """GET /health returns lightweight JSON without any database access."""
    app = _build_test_app(monkeypatch, _FakeController())

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body == {"status": "healthy", "initialized": True}
    assert isinstance(body["initialized"], bool)


def test_health_check_does_not_probe_database(monkeypatch: pytest.MonkeyPatch):
    """GET /health still returns 200 even when the DB readiness helper fails.

    This proves /health does not invoke check_postgres_ready or any Postgres
    connection check — it only checks whether the controller is attached.
    """
    app = _build_test_app(monkeypatch, _FakeController())

    def _failing_check(*args, **kwargs):
        raise Exception("DB not available")

    monkeypatch.setattr(
        "crypto_news_analyzer.storage.postgres_connection.check_postgres_ready",
        _failing_check,
    )

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "healthy", "initialized": True}


def test_ready_check_reports_database_ready(monkeypatch: pytest.MonkeyPatch):
    postgres_config = StorageConfig(
        backend="postgres",
        database_url="postgresql://user:pass@localhost:5432/testdb",
    )
    app = _build_test_app(monkeypatch, _FakeController(storage_config=postgres_config))

    monkeypatch.setattr(
        "crypto_news_analyzer.api_server.check_postgres_ready",
        lambda *_args, **_kwargs: True,
    )

    with TestClient(app) as client:
        response = client.get("/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["database"] == "ready"
    assert body["initialized"] is True


def test_ready_check_reports_database_unavailable(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "crypto_news_analyzer.api_server.check_postgres_ready",
        lambda *_args, **_kwargs: False,
    )
    postgres_config = StorageConfig(
        backend="postgres",
        database_url="postgresql://user:pass@localhost:5432/testdb",
    )
    app = _build_test_app(monkeypatch, _FakeController(storage_config=postgres_config))

    with TestClient(app) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["database"] == "unavailable"
    assert body["initialized"] is True
    assert "error" in body


def test_ready_check_does_not_leak_credentials(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "crypto_news_analyzer.api_server.check_postgres_ready",
        lambda *_args, **_kwargs: False,
    )
    secret_url = "postgresql://admin:SuperSecret123@db.internal.example.com:5432/production"
    postgres_config = StorageConfig(backend="postgres", database_url=secret_url)
    app = _build_test_app(monkeypatch, _FakeController(storage_config=postgres_config))

    with TestClient(app) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    text = response.text
    assert "SuperSecret123" not in text
    assert "admin:" not in text
    assert "db.internal.example.com" not in text
    assert "postgresql://" not in text
    assert secret_url not in text


def test_ready_check_sanitizes_database_failure(monkeypatch: pytest.MonkeyPatch):
    """GET /ready 503 response body never leaks DATABASE_URL, credentials, or stack traces."""
    monkeypatch.setattr(
        "crypto_news_analyzer.api_server.check_postgres_ready",
        lambda *_args, **_kwargs: False,
    )
    postgres_config = StorageConfig(
        backend="postgres",
        database_url="postgresql://user:pass@localhost:5432/testdb",
    )
    app = _build_test_app(monkeypatch, _FakeController(storage_config=postgres_config))

    with TestClient(app) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    text = response.text.lower()
    for forbidden in ["database_url", "postgres://", "//user:pass@", "password"]:
        assert forbidden not in text, f"Response leaked '{forbidden}'"


def test_ready_check_when_controller_is_none(monkeypatch: pytest.MonkeyPatch):
    """GET /ready returns 503 when controller is not initialized."""
    app = _build_test_app(monkeypatch, _FakeController())

    with TestClient(app) as client:
        _app_state(client).controller = None
        response = client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["database"] == "unavailable"
    assert body["initialized"] is False
    assert "error" in body
