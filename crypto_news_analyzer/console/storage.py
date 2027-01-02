"""Database access for the console. Connections are opened per call and closed."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, cast

from ..datasource_payloads import validate_datasource_create_payload
from ..domain.models import DataSource
from ..prompt_documents import (
    prompt_views,
    resolve_prompt_file,
    validate_prompt_body,
)
from ..watchlist import (
    ALLOWED_MARKETS,
    WatchlistDocument,
    WatchlistItemInput,
    WatchlistValidationError,
    validate_watchlist_items,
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

    def get_watchlist(self) -> WatchlistDocument:
        return cast(WatchlistDocument, self.data_manager.get_watchlist())

    def save_watchlist(
        self,
        expected_version: int,
        items: Sequence[WatchlistItemInput],
    ) -> WatchlistDocument:
        return cast(
            WatchlistDocument,
            self.data_manager.save_watchlist(expected_version, items),
        )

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

    def get_watchlist(self) -> WatchlistDocument:
        return self._storage().get_watchlist()

    def save_watchlist(
        self,
        expected_version: int,
        items: Sequence[WatchlistItemInput],
    ) -> WatchlistDocument:
        return self._storage().save_watchlist(expected_version, items)

    def load_source_health(self, now: datetime) -> Tuple[List[SourceHealth], Optional[str]]:
        return self._storage().load_source_health(now)


def _as_utc(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


MARKET_LABELS = {
    "us": "美股",
    "hk": "港股",
    "kr": "韩股",
    "crypto": "加密货币",
}


def watchlist_item_view(item: Any) -> Dict[str, Any]:
    """Return a template-friendly mapping for one watchlist item or draft."""
    if hasattr(item, "to_dict"):
        payload = item.to_dict()
    elif isinstance(item, dict):
        payload = dict(item)
    else:
        payload = {}
    aliases = payload.get("aliases")
    if aliases is None:
        aliases = []
    if isinstance(aliases, str):
        alias_text = aliases
        alias_list = _split_aliases(aliases)
    elif isinstance(aliases, (list, tuple)):
        alias_list = [str(alias) for alias in aliases]
        alias_text = ", ".join(alias_list)
    else:
        alias_list = []
        alias_text = str(aliases)
    symbol = payload.get("symbol")
    return {
        "id": str(payload.get("id") or ""),
        "name": str(payload.get("name") or ""),
        "aliases": alias_list,
        "aliases_text": alias_text,
        "market": str(payload.get("market") or "us"),
        "symbol": "" if symbol is None else str(symbol),
        "news_enabled": bool(payload.get("news_enabled")),
        "market_enabled": bool(payload.get("market_enabled")),
        "paused": not bool(payload.get("news_enabled")) and not bool(payload.get("market_enabled")),
        "error": payload.get("error"),
    }


def parse_watchlist_items_payload(raw: Any) -> List[Dict[str, Any]]:
    """Parse the posted watchlist draft.

    Args:
        raw: JSON text or an already decoded list.

    Returns:
        Draft item mappings in posted order.

    Raises:
        WatchlistValidationError: If the payload is not a list of objects.
    """
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise WatchlistValidationError("观察名单草稿无法解析") from exc
    else:
        parsed = raw
    if not isinstance(parsed, list):
        raise WatchlistValidationError("观察名单必须是列表")
    items: List[Dict[str, Any]] = []
    for index, item in enumerate(parsed):
        if not isinstance(item, dict):
            raise WatchlistValidationError(f"第 {index + 1} 项必须是对象")
        items.append(dict(item))
    return items


def inspect_watchlist_draft(
    raw_items: Sequence[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Keep the posted draft and collect per-item validation errors.

    Uses the shared watchlist validator. Does not persist anything.
    """
    views: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    prepared: List[Dict[str, Any]] = []

    for index, raw_item in enumerate(raw_items):
        draft = _coerce_draft_item(raw_item, index)
        prepared.append(draft)
        view = watchlist_item_view(draft)
        try:
            validate_watchlist_items([draft])
        except WatchlistValidationError as exc:
            message = _watchlist_error_text(str(exc), index, str(draft.get("name") or ""))
            view["error"] = message
            errors.append({"index": index, "id": draft.get("id"), "message": message})
        views.append(view)

    if not errors:
        try:
            validate_watchlist_items(prepared)
        except WatchlistValidationError as exc:
            message = _watchlist_error_text(str(exc), None)
            errors.append({"index": None, "id": None, "message": message})
            _attach_duplicate_errors(views, prepared, message)

    return views, errors


def merge_pasted_watchlist_codes(
    raw_items: Sequence[Dict[str, Any]],
    market: str,
    codes_text: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """Add pasted codes to a draft, skipping existing market+code pairs.

    Existing items keep their names, aliases, and toggles.
    """
    views, errors = inspect_watchlist_draft(raw_items)
    market_key = str(market or "").strip().lower()
    notes: List[str] = []
    if market_key not in ALLOWED_MARKETS:
        errors = list(errors)
        errors.append({"index": None, "id": None, "message": "请选择有效的市场后再粘贴代码"})
        return views, errors, notes

    tokens = _split_codes(codes_text)
    if not tokens:
        errors = list(errors)
        errors.append({"index": None, "id": None, "message": "请粘贴至少一个代码"})
        return views, errors, notes

    existing_keys = {
        (str(item.get("market") or "").lower(), str(item.get("symbol") or "").strip().upper())
        for item in raw_items
        if str(item.get("symbol") or "").strip()
    }
    merged = [dict(item) for item in raw_items]
    added = 0
    skipped = 0
    skipped_codes: List[str] = []
    seen_paste = set()

    for token in tokens:
        symbol = token.strip().upper()
        if not symbol:
            continue
        paste_key = (market_key, symbol)
        if paste_key in seen_paste or paste_key in existing_keys:
            skipped += 1
            if symbol not in skipped_codes:
                skipped_codes.append(symbol)
            seen_paste.add(paste_key)
            continue
        seen_paste.add(paste_key)
        merged.append(
            {
                "id": f"wl-{uuid.uuid4().hex[:12]}",
                "name": symbol,
                "aliases": [],
                "market": market_key,
                "symbol": symbol,
                "news_enabled": True,
                "market_enabled": True,
            }
        )
        existing_keys.add(paste_key)
        added += 1

    views, item_errors = inspect_watchlist_draft(merged)
    errors.extend(item_errors)
    if added:
        notes.append(f"已加入 {added} 个代码，保存后生效")
    if skipped:
        listed = "、".join(skipped_codes)
        notes.append(f"已跳过 {skipped} 个重复代码（{listed}），原有设置保持不变")
    if not added and not skipped:
        errors.append({"index": None, "id": None, "message": "没有可加入的代码"})
    return views, errors, notes


def draft_items_for_save(raw_items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalize a valid draft into mappings accepted by the watchlist store."""
    prepared = [_coerce_draft_item(item, index) for index, item in enumerate(raw_items)]
    return [item.to_dict() for item in validate_watchlist_items(prepared)]


def _coerce_draft_item(raw_item: Dict[str, Any], index: int) -> Dict[str, Any]:
    aliases = raw_item.get("aliases")
    if isinstance(aliases, str):
        alias_list = _split_aliases(aliases)
    elif isinstance(aliases, (list, tuple)):
        alias_list = [str(alias) for alias in aliases]
    elif aliases is None:
        alias_list = []
    else:
        alias_list = aliases
    symbol = raw_item.get("symbol")
    if isinstance(symbol, str):
        symbol = symbol.strip() or None
    item_id = str(raw_item.get("id") or "").strip() or f"wl-draft-{index + 1}"
    return {
        "id": item_id,
        "name": str(raw_item.get("name") or ""),
        "aliases": alias_list,
        "market": str(raw_item.get("market") or ""),
        "symbol": symbol,
        "news_enabled": _coerce_bool(raw_item.get("news_enabled")),
        "market_enabled": _coerce_bool(raw_item.get("market_enabled")),
    }


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "on", "yes"}


def _split_aliases(text: str) -> List[str]:
    return [part.strip() for part in str(text or "").split(",") if part.strip()]


def _split_codes(text: str) -> List[str]:
    normalized = str(text or "").replace(",", " ").replace(";", " ").replace("\n", " ")
    return [part for part in normalized.split() if part]


def _watchlist_error_text(message: str, index: Optional[int], name: str = "") -> str:
    label = name.strip() or (f"第 {index + 1} 项" if index is not None else "名单")
    if "needs a symbol when market watching is enabled" in message:
        detail = "开启行情监控时需要代码"
    elif "name cannot be empty" in message:
        detail = "名称不能为空"
    elif "id cannot be empty" in message:
        detail = "ID 不能为空"
    elif "cannot be empty" in message:
        detail = "不能为空"
    elif "unsupported market" in message:
        detail = "市场不受支持"
    elif "Duplicate watchlist id" in message:
        detail = "观察名单 ID 重复"
    elif "Duplicate watchlist symbol" in message:
        detail = "同一市场代码重复"
    elif "aliases must be non-empty strings" in message:
        detail = "别名必须是非空文本"
    elif "aliases must be a list" in message:
        detail = "别名必须是列表"
    elif "symbol must be a string" in message:
        detail = "代码必须是文本"
    elif "must be a boolean" in message:
        detail = "开关必须是布尔值"
    elif "must be an object" in message:
        detail = "必须是对象"
    elif "must be a list" in message:
        detail = "必须是列表"
    else:
        detail = message
    return f"{label}：{detail}"


def _attach_duplicate_errors(
    views: List[Dict[str, Any]],
    prepared: Sequence[Dict[str, Any]],
    message: str,
) -> None:
    seen_ids: Dict[str, int] = {}
    seen_symbols: Dict[Tuple[str, str], int] = {}
    for index, item in enumerate(prepared):
        item_id = str(item.get("id") or "")
        if item_id in seen_ids:
            views[index]["error"] = message
            views[seen_ids[item_id]]["error"] = message
        else:
            seen_ids[item_id] = index
        symbol = item.get("symbol")
        if not symbol:
            continue
        key = (str(item.get("market") or "").lower(), str(symbol).upper())
        if key in seen_symbols:
            views[index]["error"] = message
            views[seen_symbols[key]]["error"] = message
        else:
            seen_symbols[key] = index
