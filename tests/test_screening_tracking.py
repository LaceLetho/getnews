"""Batch source mapping and reviewable screening-run records."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import Mock, patch

from crypto_news_analyzer.analyzers.llm_analyzer import LLMAnalyzer
from crypto_news_analyzer.analyzers.structured_output_manager import (
    IndexedAnalysisResult,
    IndexedBatchAnalysisResult,
    StructuredAnalysisResult,
    resolve_indexed_analysis_results,
)
from crypto_news_analyzer.execution_coordinator import MainController
from crypto_news_analyzer.models import ContentItem, StorageConfig
from crypto_news_analyzer.reporters.report_generator import (
    categorize_analysis_results,
    create_analyzed_data,
    create_report_generator,
)
from crypto_news_analyzer.screening import format_screening_rate_lines
from crypto_news_analyzer.storage.data_manager import DataManager
from crypto_news_analyzer.watchlist import validate_watchlist_items

SHARED_URL = "https://example.com/shared-story"


def _content_item(
    item_id: str,
    title: str,
    *,
    hours_ago: int = 1,
    url: Optional[str] = None,
) -> ContentItem:
    return ContentItem(
        id=item_id,
        title=title,
        content=f"{title} 的详细正文不应写入筛选记录",
        url=url or f"https://example.com/{item_id}",
        publish_time=datetime.now(timezone.utc) - timedelta(hours=hours_ago),
        source_name="测试源",
        source_type="rss",
    )


def _indexed_result(source, title="标题") -> IndexedAnalysisResult:
    return IndexedAnalysisResult(
        time="Mon, 01 Jan 2024 12:00:00 +0000",
        category="Stock",
        title=title,
        body="正文",
        source=source,
    )


def _event(
    title: str,
    source,
    *,
    source_item_ids: Optional[List[str]] = None,
    category: str = "Stock",
) -> StructuredAnalysisResult:
    payload: Dict[str, Any] = {
        "time": "Thu, 01 Jan 2026 04:00:00 +0000",
        "category": category,
        "title": title,
        "body": "正文",
        "source": source,
    }
    result = StructuredAnalysisResult(**payload)
    if source_item_ids is not None:
        result.source_item_ids = list(source_item_ids)
    return result


def _watchlist_item(item_id: str, name: str, symbol: str) -> Dict[str, Any]:
    return {
        "id": item_id,
        "name": name,
        "aliases": [],
        "market": "us",
        "symbol": symbol,
        "news_enabled": True,
        "market_enabled": True,
    }


def _controller_with_store(tmp_path: Path) -> MainController:
    config_file = tmp_path / "config.jsonc"
    config_file.write_text(
        """
{
  "execution_interval": 10,
  "time_window_hours": 6,
  "storage": {
    "database_path": ":memory:",
    "retention_days": 30,
    "max_storage_mb": 1000,
    "cleanup_frequency": "daily"
  },
  "llm_config": {},
  "rss_sources": [],
  "x_sources": [],
  "rest_api_sources": []
}
""".strip(),
        encoding="utf-8",
    )
    controller = MainController(str(config_file))
    controller._initialized = True
    controller.config_manager = Mock()
    controller.config_manager.get_time_window_hours.return_value = 6
    controller.config_manager.config_data = {"llm_config": {}, "market_alerts": {}}
    controller.data_manager = DataManager(
        StorageConfig(database_path=str(tmp_path / "tracking.db"))
    )
    controller.content_repository = Mock()
    controller.llm_analyzer = Mock()
    controller.llm_analyzer.get_model_info.return_value = "deepseek-chat"
    controller.llm_analyzer.analysis_prompt_path = Path("prompts/analysis_prompt.md")
    controller.llm_analyzer.last_failed_batch_count = 0
    controller.llm_analyzer.last_invalid_sources = []
    controller.report_generator = create_report_generator()
    return controller


def _live_analyzer(prompt_path: Path) -> LLMAnalyzer:
    analyzer = LLMAnalyzer(
        mock_mode=False,
        batch_size=4,
        market_summary_enabled=False,
        analysis_prompt_path=str(prompt_path),
    )
    analyzer.client = Mock()
    analyzer._log_final_prompt = Mock()
    analyzer._log_llm_response = Mock()
    return analyzer


def test_resolve_batch_index_maps_content_item_id_and_url() -> None:
    items = [
        _content_item("id-a", "第一条", hours_ago=3),
        _content_item("id-b", "第二条", hours_ago=2),
        _content_item("id-c", "第三条", hours_ago=1),
    ]

    resolved = resolve_indexed_analysis_results(
        [_indexed_result(source=[2, 1], title="合并事件")],
        items,
    )

    assert len(resolved) == 1
    assert resolved[0].source == [
        "https://example.com/id-b",
        "https://example.com/id-a",
    ]
    assert resolved[0].source_item_ids == ["id-b", "id-a"]


def test_duplicate_urls_resolve_by_actual_batch_index() -> None:
    items = [
        _content_item("dup-1", "重复链接甲", url=SHARED_URL),
        _content_item("dup-2", "重复链接乙", url=SHARED_URL),
        _content_item("unique", "独立消息"),
    ]

    resolved = resolve_indexed_analysis_results(
        [
            _indexed_result(source=[2], title="第二条重复链接"),
            _indexed_result(source=[1], title="第一条重复链接"),
        ],
        items,
    )

    assert [item.title for item in resolved] == ["第二条重复链接", "第一条重复链接"]
    assert resolved[0].source_item_ids == ["dup-2"]
    assert resolved[1].source_item_ids == ["dup-1"]
    assert resolved[0].source == [SHARED_URL]
    assert resolved[1].source == [SHARED_URL]


def test_invalid_source_numbers_are_recorded_without_dropping_valid_mapping() -> None:
    items = [_content_item("id-a", "第一条"), _content_item("id-b", "第二条")]

    resolved = resolve_indexed_analysis_results(
        [
            _indexed_result(source=[9], title="坏编号"),
            _indexed_result(source=[2, 8], title="部分有效"),
        ],
        items,
    )

    assert [item.title for item in resolved] == ["部分有效"]
    assert resolved[0].source_item_ids == ["id-b"]
    assert resolved[0].invalid_sources == [8]


def test_split_batch_disorder_and_merge_map_against_each_sub_batch(tmp_path: Path) -> None:
    prompt_path = tmp_path / "analysis_prompt.md"
    prompt_path.write_text("# Role\nStatic contract only.\n", encoding="utf-8")
    analyzer = _live_analyzer(prompt_path)
    items = [
        _content_item("oldest", "最旧", hours_ago=4),
        _content_item("older", "较旧", hours_ago=3),
        _content_item("newer", "较新", hours_ago=2),
        _content_item("newest", "最新", hours_ago=1),
    ]

    def too_long_then_split(*args, **kwargs):
        prompt = kwargs["messages"][1]["content"]
        if prompt.count("--- 消息") > 2:
            raise RuntimeError(
                "Error code: 400 - user input too long, 71187 tokens exceeds max 32768 tokens"
            )
        if "https://example.com/oldest" in prompt:
            return IndexedBatchAnalysisResult(
                results=[
                    _indexed_result(source=[2, 1], title="前半合并"),
                ]
            )
        return IndexedBatchAnalysisResult(
            results=[
                _indexed_result(source=[2], title="后半第二条"),
                _indexed_result(source=[1], title="后半第一条"),
            ]
        )

    analyzer.structured_output_manager.force_structured_response = Mock(
        side_effect=too_long_then_split
    )
    results = analyzer.analyze_content_batch(items)

    assert [item.title for item in results] == ["前半合并", "后半第二条", "后半第一条"]
    assert results[0].source_item_ids == ["older", "oldest"]
    assert results[0].source == [
        "https://example.com/older",
        "https://example.com/oldest",
    ]
    assert results[1].source_item_ids == ["newest"]
    assert results[2].source_item_ids == ["newer"]
    assert analyzer.last_failed_batch_count == 0


def test_analysis_stage_builds_report_from_event_set_not_zip(tmp_path: Path) -> None:
    controller = _controller_with_store(tmp_path)
    items = [
        _content_item("src-aaa", "第一条", hours_ago=3, url="https://example.com/news/a"),
        _content_item("src-bbb", "第二条", hours_ago=2, url="https://example.com/news/b"),
        _content_item("src-ccc", "第三条", hours_ago=1, url="https://example.com/news/c"),
    ]
    controller.content_repository.get_recent_content_items.return_value = items
    controller.llm_analyzer.analyze_content_batch.return_value = [
        _event(
            "第三条事件",
            ["https://example.com/news/c"],
            source_item_ids=["src-ccc"],
            category="Whale",
        ),
        _event(
            "合并事件",
            ["https://example.com/news/a", "https://example.com/news/b"],
            source_item_ids=["src-aaa", "src-bbb"],
            category="Stock",
        ),
    ]
    try:
        with patch(
            "crypto_news_analyzer.execution_coordinator.detect_market_alerts",
            return_value=None,
        ):
            result = controller._execute_analysis_stage(items)

        events = [
            event
            for category_events in result["categorized_items"].values()
            for event in category_events
        ]
        assert result["success"] is True
        assert [event.title for event in events] == ["第三条事件", "合并事件"]
        assert len(result["analysis_results"]) == 2
        report = controller.report_generator.generate_telegram_report(
            create_analyzed_data(
                categorized_items=result["categorized_items"],
                analysis_results=result["analysis_results"],
                time_window_hours=6,
            ),
            None,
        )
        assert "第三条事件" in report
        assert "合并事件" in report
        assert "src-aaa" not in report
        assert "src-bbb" not in report
        assert "src-ccc" not in report
    finally:
        controller.data_manager.close()


def test_internal_ids_are_absent_from_model_schema_and_user_report() -> None:
    schema = StructuredAnalysisResult.model_json_schema()
    indexed_schema = IndexedAnalysisResult.model_json_schema()
    event = _event(
        "用户可见标题",
        ["https://example.com/item-1"],
        source_item_ids=["secret-internal-id"],
    )
    report = create_report_generator().generate_telegram_report(
        create_analyzed_data(
            categorized_items=categorize_analysis_results([event]),
            analysis_results=[event],
            time_window_hours=6,
        ),
        None,
    )
    dumped = event.model_dump()

    assert "source_item_ids" not in schema.get("properties", {})
    assert "invalid_sources" not in schema.get("properties", {})
    assert "source_item_ids" not in indexed_schema.get("properties", {})
    assert "secret-internal-id" not in report
    assert "source_item_ids" not in dumped
    assert dumped["source"] == ["https://example.com/item-1"]


def test_screening_run_persists_reviewable_fields_without_news_bodies(
    tmp_path: Path,
) -> None:
    controller = _controller_with_store(tmp_path)
    items = [
        _content_item("item-1", "第一条", hours_ago=2),
        _content_item("item-2", "第二条", hours_ago=1),
    ]
    controller.data_manager.add_content_items(items)
    controller.content_repository.get_recent_content_items.return_value = items
    current = controller.data_manager.get_watchlist()
    controller.data_manager.save_watchlist(
        current.version,
        validate_watchlist_items([_watchlist_item("wl-nvda", "Nvidia", "NVDA")]),
    )
    controller.llm_analyzer.analyze_content_batch.return_value = [
        _event(
            "合并后的事件",
            ["https://example.com/item-1", "https://example.com/item-2"],
            source_item_ids=["item-1", "item-2"],
        )
    ]
    controller.llm_analyzer.last_invalid_sources = [9]
    try:
        with (
            patch(
                "crypto_news_analyzer.execution_coordinator.detect_market_alerts",
                return_value=Mock(alerts=[], lines=["NVDA 1h +3.2%"]),
            ),
            patch(
                "crypto_news_analyzer.execution_coordinator.format_market_alerts",
                return_value="NVDA 1h +3.2%",
            ),
        ):
            result = controller._execute_analysis_stage(items)

        run_id = result["screening_run_id"]
        stored = controller.data_manager.get_screening_run(run_id)
        review = controller.data_manager.review_screening_run(run_id)
        payload = json.dumps(stored, ensure_ascii=False)

        assert stored["time_window_hours"] == 6
        assert stored["model"] == "deepseek-chat"
        assert stored["watchlist_version"] >= 1
        assert stored["watchlist_snapshot"]["items"][0]["symbol"] == "NVDA"
        assert stored["template_summary"]["sha256"]
        assert stored["market_alerts"] == "NVDA 1h +3.2%"
        assert stored["input_ids"] == ["item-1", "item-2"]
        assert stored["events"] == [{"title": "合并后的事件", "source_ids": ["item-1", "item-2"]}]
        assert stored["invalid_sources"] == [9]
        assert stored["failed_batch_count"] == 0
        assert stored["compression_rate"] == 0.5
        assert stored["source_coverage"] == 1.0
        assert stored["counted_as_evaluation"] is True
        assert "详细正文不应写入筛选记录" not in payload
        assert "body" not in stored
        assert review["run_id"] == run_id
        assert [source["id"] for source in review["sources"]] == ["item-1", "item-2"]
        assert review["events"][0]["title"] == "合并后的事件"
        assert review["events"][0]["source_ids"] == ["item-1", "item-2"]
    finally:
        controller.data_manager.close()


def test_empty_input_has_no_rate(tmp_path: Path) -> None:
    controller = _controller_with_store(tmp_path)
    controller.content_repository.get_recent_content_items.return_value = []
    try:
        result = controller._execute_analysis_stage([])
        stored = controller.data_manager.get_screening_run(result["screening_run_id"])

        assert result["success"] is True
        assert stored["input_ids"] == []
        assert stored["compression_rate"] is None
        assert stored["source_coverage"] is None
        assert stored["counted_as_evaluation"] is False
        assert "miss_rate" not in stored
    finally:
        controller.data_manager.close()


def test_valid_empty_result_uses_input_denominator_and_failed_batches_do_not(
    tmp_path: Path,
) -> None:
    controller = _controller_with_store(tmp_path)
    items = [
        _content_item("item-1", "第一条", hours_ago=2),
        _content_item("item-2", "第二条", hours_ago=1),
    ]
    controller.content_repository.get_recent_content_items.return_value = items
    try:
        controller.llm_analyzer.analyze_content_batch.return_value = []
        controller.llm_analyzer.last_failed_batch_count = 0
        with patch(
            "crypto_news_analyzer.execution_coordinator.detect_market_alerts",
            return_value=None,
        ):
            empty_result = controller._execute_analysis_stage(items)
        empty_run = controller.data_manager.get_screening_run(empty_result["screening_run_id"])

        controller.llm_analyzer.analyze_content_batch.return_value = [
            _event("残留事件", ["https://example.com/item-1"], source_item_ids=["item-1"])
        ]
        controller.llm_analyzer.last_failed_batch_count = 1
        with patch(
            "crypto_news_analyzer.execution_coordinator.detect_market_alerts",
            return_value=None,
        ):
            failed_result = controller._execute_analysis_stage(items)
        failed_run = controller.data_manager.get_screening_run(failed_result["screening_run_id"])

        summary = controller.data_manager.summarize_screening_evaluations()

        assert empty_run["event_count"] == 0
        assert empty_run["compression_rate"] == 1.0
        assert empty_run["source_coverage"] == 0.0
        assert empty_run["failed_batch_count"] == 0
        assert empty_run["counted_as_evaluation"] is True
        assert failed_run["failed_batch_count"] == 1
        assert failed_run["counted_as_evaluation"] is False
        assert failed_run["complete"] is False
        assert summary["evaluation_count"] == 1
        assert summary["average_compression_rate"] == 1.0
        assert summary["average_source_coverage"] == 0.0
        assert "miss_rate" not in summary
        assert "miss_rate" not in empty_run
    finally:
        controller.data_manager.close()


def test_screening_run_write_failure_only_warns(tmp_path: Path) -> None:
    controller = _controller_with_store(tmp_path)
    items = [_content_item("item-1", "第一条")]
    controller.content_repository.get_recent_content_items.return_value = items
    controller.llm_analyzer.analyze_content_batch.return_value = [
        _event("仍应成功", ["https://example.com/item-1"], source_item_ids=["item-1"])
    ]
    controller.data_manager.save_screening_run = Mock(side_effect=RuntimeError("disk full"))
    try:
        with (
            patch(
                "crypto_news_analyzer.execution_coordinator.detect_market_alerts",
                return_value=None,
            ),
            patch.object(controller.logger, "warning") as warning,
        ):
            result = controller._execute_analysis_stage(items)

        assert result["success"] is True
        assert result["categorized_items"]
        warning.assert_called()
        assert any("筛选记录" in str(call) for call in warning.call_args_list)
    finally:
        controller.data_manager.close()


def test_retention_cleanup_deletes_old_screening_runs(tmp_path: Path) -> None:
    manager = DataManager(StorageConfig(database_path=str(tmp_path / "retention.db")))
    try:
        manager.save_screening_run(
            {
                "id": "old-run",
                "time_window_hours": 6,
                "model": "deepseek-chat",
                "watchlist_version": 1,
                "watchlist_snapshot": {"version": 1, "items": []},
                "template_summary": {"sha256": "abc", "needs_review": False, "char_count": 12},
                "market_alerts": None,
                "input_ids": ["item-1"],
                "events": [{"title": "旧事件", "source_ids": ["item-1"]}],
                "invalid_sources": [],
                "failed_batch_count": 0,
                "input_count": 1,
                "event_count": 1,
                "compression_rate": 0.0,
                "source_coverage": 1.0,
                "complete": True,
                "counted_as_evaluation": True,
            }
        )
        cutoff = (datetime.now() - timedelta(days=40)).isoformat()
        with manager._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                manager._sql("UPDATE screening_runs SET created_at = ? WHERE id = ?"),
                (cutoff, "old-run"),
            )
            conn.commit()

        deleted = manager.cleanup_old_data(retention_days=30)
        assert deleted >= 1
        assert manager.get_screening_run("old-run") is None
    finally:
        manager.close()


def test_screening_migration_creates_screening_runs_table() -> None:
    migration_sql = Path("migrations/postgresql/016_watchlist_and_screening.sql").read_text(
        encoding="utf-8"
    )

    assert "CREATE TABLE IF NOT EXISTS screening_runs" in migration_sql
    assert "compression_rate" in migration_sql
    assert "source_coverage" in migration_sql
    assert "watchlist_snapshot" in migration_sql


def test_url_list_resolution_still_returns_urls_for_legacy_callers() -> None:
    resolved = resolve_indexed_analysis_results(
        [_indexed_result(source=[1, 3])],
        [
            "https://example.com/news/1",
            "https://example.com/news/2",
            "https://example.com/news/3",
        ],
    )

    assert resolved[0].source == [
        "https://example.com/news/1",
        "https://example.com/news/3",
    ]


def test_postgres_screening_run_insert_casts_json_columns(tmp_path: Path) -> None:
    manager = DataManager(StorageConfig(database_path=str(tmp_path / "jsonb.db")))
    captured: Dict[str, Any] = {}

    @contextmanager
    def fake_connection() -> Iterator[Mock]:
        conn = Mock()
        cursor = Mock()
        conn.cursor.return_value = cursor

        def execute(sql: str, params: Any = None) -> None:
            captured["sql"] = sql
            captured["params"] = params

        cursor.execute.side_effect = execute
        yield conn

    try:
        manager.backend = "postgres"
        manager._get_connection = fake_connection  # type: ignore[method-assign]
        manager.save_screening_run(
            {
                "id": "pg-run",
                "time_window_hours": 6,
                "model": "deepseek-chat",
                "watchlist_version": 1,
                "watchlist_snapshot": {"version": 1, "items": []},
                "template_summary": {"sha256": "abc"},
                "market_alerts": None,
                "input_ids": ["item-1"],
                "events": [{"title": "事件", "source_ids": ["item-1"]}],
                "invalid_sources": [],
                "failed_batch_count": 0,
                "input_count": 1,
                "event_count": 1,
                "compression_rate": 0.0,
                "source_coverage": 1.0,
                "complete": True,
                "counted_as_evaluation": True,
            }
        )
    finally:
        manager.backend = "sqlite"
        manager.close()

    sql = captured["sql"]
    assert sql.count("%s::jsonb") == 5
    assert "INSERT INTO screening_runs" in sql


def test_analyze_content_batch_resets_previous_fallback_model(tmp_path: Path) -> None:
    prompt_path = tmp_path / "analysis_prompt.md"
    prompt_path.write_text("# Role\nStatic contract only.\n", encoding="utf-8")
    analyzer = LLMAnalyzer(
        mock_mode=False,
        batch_size=2,
        market_summary_enabled=False,
        analysis_prompt_path=str(prompt_path),
    )
    analyzer.client = Mock()
    analyzer._log_final_prompt = Mock()
    analyzer._log_llm_response = Mock()
    analyzer._last_used_model = "kimi (主模型) -> grok (备用模型)"
    analyzer.structured_output_manager.force_structured_response = Mock(
        return_value=IndexedBatchAnalysisResult(results=[])
    )

    analyzer.analyze_content_batch([_content_item("item-1", "后续主模型任务")])

    assert analyzer._last_used_model != "kimi (主模型) -> grok (备用模型)"
    assert "备用模型" not in analyzer.get_model_info()


def test_analysis_stage_does_not_reuse_previous_fallback_model(tmp_path: Path) -> None:
    controller = _controller_with_store(tmp_path)
    items = [_content_item("item-1", "第一条")]
    controller.content_repository.get_recent_content_items.return_value = items
    controller.llm_analyzer._last_used_model = "kimi (主模型) -> grok (备用模型)"
    controller.llm_analyzer.get_model_info.side_effect = (
        lambda: controller.llm_analyzer._last_used_model or "deepseek-chat"
    )
    controller.llm_analyzer.analyze_content_batch.return_value = [
        _event("仍应成功", ["https://example.com/item-1"], source_item_ids=["item-1"])
    ]
    try:
        with patch(
            "crypto_news_analyzer.execution_coordinator.detect_market_alerts",
            return_value=None,
        ):
            result = controller._execute_analysis_stage(items)
        stored = controller.data_manager.get_screening_run(result["screening_run_id"])
        assert stored["model"] == "deepseek-chat"
    finally:
        controller.data_manager.close()


def test_format_screening_rate_lines_uses_chinese_labels_and_unavailable() -> None:
    assert format_screening_rate_lines(0.5, 1.0) == "压缩率: 50.0%\n原文覆盖率: 100.0%"
    assert format_screening_rate_lines(None, None) == "压缩率: 不可用\n原文覆盖率: 不可用"
    assert "漏报率" not in format_screening_rate_lines(0.25, 0.5)


def test_analysis_stage_exposes_display_rates_for_complete_runs(tmp_path: Path) -> None:
    controller = _controller_with_store(tmp_path)
    items = [
        _content_item("item-1", "第一条", hours_ago=2),
        _content_item("item-2", "第二条", hours_ago=1),
    ]
    controller.content_repository.get_recent_content_items.return_value = items
    controller.llm_analyzer.analyze_content_batch.return_value = [
        _event(
            "合并后的事件",
            ["https://example.com/item-1", "https://example.com/item-2"],
            source_item_ids=["item-1", "item-2"],
        )
    ]
    try:
        with patch(
            "crypto_news_analyzer.execution_coordinator.detect_market_alerts",
            return_value=None,
        ):
            result = controller._execute_analysis_stage(items)

        assert result["success"] is True
        assert result["screening_complete"] is True
        assert result["compression_rate"] == 0.5
        assert result["source_coverage"] == 1.0
    finally:
        controller.data_manager.close()


def test_analysis_stage_hides_rates_when_input_empty_or_run_incomplete(
    tmp_path: Path,
) -> None:
    controller = _controller_with_store(tmp_path)
    items = [
        _content_item("item-1", "第一条", hours_ago=2),
        _content_item("item-2", "第二条", hours_ago=1),
    ]
    controller.content_repository.get_recent_content_items.return_value = []
    try:
        empty_result = controller._execute_analysis_stage([])
        assert empty_result["compression_rate"] is None
        assert empty_result["source_coverage"] is None

        controller.content_repository.get_recent_content_items.return_value = items
        controller.llm_analyzer.analyze_content_batch.return_value = [
            _event("残留事件", ["https://example.com/item-1"], source_item_ids=["item-1"])
        ]
        controller.llm_analyzer.last_failed_batch_count = 1
        with patch(
            "crypto_news_analyzer.execution_coordinator.detect_market_alerts",
            return_value=None,
        ):
            incomplete = controller._execute_analysis_stage(items)

        stored = controller.data_manager.get_screening_run(incomplete["screening_run_id"])
        assert stored["complete"] is False
        assert stored["compression_rate"] is not None
        assert incomplete["screening_complete"] is False
        assert incomplete["compression_rate"] is None
        assert incomplete["source_coverage"] is None
    finally:
        controller.data_manager.close()


def test_analysis_stage_hides_rates_when_screening_persist_fails(tmp_path: Path) -> None:
    controller = _controller_with_store(tmp_path)
    items = [_content_item("item-1", "第一条")]
    controller.content_repository.get_recent_content_items.return_value = items
    controller.llm_analyzer.analyze_content_batch.return_value = [
        _event("事件", ["https://example.com/item-1"], source_item_ids=["item-1"])
    ]
    controller.data_manager.save_screening_run = Mock(side_effect=RuntimeError("write failed"))
    try:
        with patch(
            "crypto_news_analyzer.execution_coordinator.detect_market_alerts",
            return_value=None,
        ):
            result = controller._execute_analysis_stage(items)

        assert result["success"] is True
        assert result["screening_run_id"] is None
        assert result["compression_rate"] is None
        assert result["source_coverage"] is None
    finally:
        controller.data_manager.close()


def test_analyze_by_time_window_copies_screening_rates(tmp_path: Path) -> None:
    controller = _controller_with_store(tmp_path)
    items = [
        _content_item("item-1", "第一条", hours_ago=2),
        _content_item("item-2", "第二条", hours_ago=1),
    ]
    controller.content_repository.get_content_items_since = Mock(return_value=items)
    controller.analysis_repository = Mock()
    controller.analysis_repository.get_last_successful_analysis.return_value = None
    controller.llm_analyzer.analyze_content_batch.return_value = [
        _event(
            "合并后的事件",
            ["https://example.com/item-1", "https://example.com/item-2"],
            source_item_ids=["item-1", "item-2"],
        )
    ]
    controller._execute_reporting_stage = Mock(
        return_value={
            "success": True,
            "report_content": "report",
            "document_content": "document",
            "errors": [],
        }
    )
    try:
        with patch(
            "crypto_news_analyzer.execution_coordinator.detect_market_alerts",
            return_value=None,
        ):
            result = controller.analyze_by_time_window(chat_id="chat_1", time_window_hours=6)

        assert result["success"] is True
        assert result["compression_rate"] == 0.5
        assert result["source_coverage"] == 1.0
        assert result["screening_run_id"]
    finally:
        controller.data_manager.close()


def test_coordinate_workflow_appends_rates_to_scheduled_telegram_report(
    tmp_path: Path,
) -> None:
    controller = _controller_with_store(tmp_path)
    controller._execute_crawling_stage = Mock(
        return_value={
            "success": True,
            "content_items": [_content_item("item-1", "第一条")],
            "crawl_status": Mock(),
            "errors": [],
        }
    )
    controller._execute_analysis_stage = Mock(
        return_value={
            "success": True,
            "categorized_items": {"Stock": [Mock()]},
            "analysis_results": [Mock()],
            "errors": [],
            "compression_rate": 0.5,
            "source_coverage": 1.0,
        }
    )
    controller._execute_reporting_stage = Mock(
        return_value={
            "success": True,
            "report_content": "scheduled report",
            "document_content": "download document",
            "errors": [],
        }
    )
    controller._execute_sending_stage = Mock(return_value={"success": True, "errors": []})
    try:
        result = controller.coordinate_workflow()
        sent_report = controller._execute_sending_stage.call_args.args[0]
        sent_document = controller._execute_sending_stage.call_args.kwargs["document_content"]

        assert result["success"] is True
        assert "scheduled report" in sent_report
        assert "压缩率: 50.0%" in sent_report
        assert "原文覆盖率: 100.0%" in sent_report
        assert "漏报率" not in sent_report
        assert sent_document == "download document"
        assert "压缩率" not in sent_document
    finally:
        controller.data_manager.close()
