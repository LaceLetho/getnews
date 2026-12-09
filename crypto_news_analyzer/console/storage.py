"""Database access for the console. Connections are opened per call and closed."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, cast

from ..datasource_payloads import validate_datasource_create_payload
from ..domain.models import DataSource
from ..prompt_documents import (
    prompt_views,
    resolve_prompt_file,
    validate_prompt_body,
)
from .health import SourceHealth, classify_source_health

logger = logging.getLogger(__name__)
HEALTH_WINDOW = timedelta(hours=24)


class ConsoleStorage:
    """Read and change datasources plus crawl health for one request at a time."""

    def __init__(self, data_manager: Any, repository: Any):
        self.data_manager = data_manager
        self.repository = repository

    @classmethod
    def from_config(cls, config_path: str) -> "ConsoleStorage":
        from ..config.manager import ConfigManager
        from ..storage.data_manager import DataManager
        from ..storage.repositories import SQLiteDataSourceRepository

        config_manager = ConfigManager(config_path)
        config_manager.load_config()
        data_manager = DataManager(config_manager.get_storage_config())
        repository = SQLiteDataSourceRepository(data_manager)
        return cls(data_manager, repository)

    def list_datasources(self) -> List[DataSource]:
        return list(self.repository.list())

    def create_datasource(self, payload: Dict[str, Any]) -> DataSource:
        validated = validate_datasource_create_payload(payload)
        return cast(DataSource, self.repository.save(validated.to_domain_datasource()))

    def delete_datasource(self, datasource_id: str) -> bool:
        return bool(self.repository.delete(datasource_id))

    def list_prompts(self, prompts_dir: Path) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        try:
            saved = self.data_manager.list_prompt_documents()
            return prompt_views(prompts_dir, saved), None
        except Exception as exc:
            logger.error("读取提示词失败: %s", type(exc).__name__)
            return [], "读取提示词失败，请稍后重试"

    def save_prompt(self, prompts_dir: Path, name: str, body: str) -> None:
        path = resolve_prompt_file(prompts_dir, name)
        text = validate_prompt_body(body)
        self.data_manager.save_prompt_document(name, text)
        try:
            path.write_text(text, encoding="utf-8")
        except OSError:
            logger.warning("提示词已写入数据库，写回文件失败 %s", name)

    def load_source_health(self, now: datetime) -> Tuple[List[SourceHealth], Optional[str]]:
        try:
            since = now - HEALTH_WINDOW
            published_now = _as_utc(now)
            statuses = self.data_manager.get_recent_crawl_statuses(since)
            activity_rows = self.data_manager.get_content_activity_since(since)
            published_rows = self.data_manager.count_published_items_by_source(
                published_now - HEALTH_WINDOW,
                published_now,
            )
            datasources = self.list_datasources()
            activity = {
                (row["source_type"], row["source_name"]): row["last_created_at"]
                for row in activity_rows
            }
            published_counts = {
                (row["source_type"], row["source_name"]): row["item_count"]
                for row in published_rows
            }
            rows = classify_source_health(
                [(item.source_type, item.name) for item in datasources],
                statuses,
                activity,
                now,
                published_counts,
            )
            return rows, None
        except Exception as exc:
            logger.error("读取爬取状态失败: %s", type(exc).__name__)
            return [], "读取爬取状态失败，请稍后重试"


class LazyConsoleStorage:
    """Open the database on the first page that needs it, not at process start."""

    def __init__(self, config_path: str):
        self._config_path = config_path
        self._inner: Optional[ConsoleStorage] = None

    def _storage(self) -> ConsoleStorage:
        if self._inner is None:
            self._inner = ConsoleStorage.from_config(self._config_path)
        return self._inner

    def list_datasources(self) -> List[DataSource]:
        return self._storage().list_datasources()

    def create_datasource(self, payload: Dict[str, Any]) -> DataSource:
        return self._storage().create_datasource(payload)

    def delete_datasource(self, datasource_id: str) -> bool:
        return self._storage().delete_datasource(datasource_id)

    def list_prompts(self, prompts_dir: Path) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        return self._storage().list_prompts(prompts_dir)

    def save_prompt(self, prompts_dir: Path, name: str, body: str) -> None:
        self._storage().save_prompt(prompts_dir, name, body)

    def load_source_health(self, now: datetime) -> Tuple[List[SourceHealth], Optional[str]]:
        return self._storage().load_source_health(now)


def _as_utc(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)
