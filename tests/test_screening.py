"""Screening injection, old-template overlay, and score-contract removal."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from crypto_news_analyzer.analyzers.llm_analyzer import LLMAnalyzer
from crypto_news_analyzer.analyzers.structured_output_manager import (
    BatchAnalysisResult,
    IndexedAnalysisResult,
    StructuredAnalysisResult,
    StructuredOutputManager,
)
from crypto_news_analyzer.config.llm_registry import LLMConfig, validate_llm_config_payload
from crypto_news_analyzer.console.app import create_console_app
from crypto_news_analyzer.console.storage import ConsoleStorage
from crypto_news_analyzer.execution_coordinator import MainController
from crypto_news_analyzer.market_data.market_alerts import MarketAlert, MarketAlertResult
from crypto_news_analyzer.models import ContentItem, StorageConfig
from crypto_news_analyzer.prompt_documents import (
    bind_prompt_documents,
    inspect_analysis_prompt,
    load_effective_analysis_prompt,
    load_prompt_text,
    overlay_analysis_prompt,
    unbind_prompt_documents,
)
from crypto_news_analyzer.reporters.telegram_formatter import TelegramFormatter
from crypto_news_analyzer.storage.data_manager import DataManager
from crypto_news_analyzer.storage.repositories import SQLiteDataSourceRepository
from crypto_news_analyzer.utils.errors import ContentFilterError
from crypto_news_analyzer.watchlist import (
    WatchlistDocument,
    default_watchlist_items,
    snapshot_watchlist,
    validate_watchlist_items,
)

OLD_ANALYSIS_PROMPT = """# Role
你是一名辅助用户进行小时级波段交易的首席情报官。你**宁缺毋滥**。

# Core Directives
1. 无情过滤
   - 丢弃没有超出预期的消息。如：预期内的财报数据、预期内的业务数据。

# 科技股观察名单
- Alphabet / Google（GOOGL）
- Nvidia（NVDA）
- Apple（AAPL）
- Apple (AAPL)

# Category Definitions
- **Stock:** 观察名单公司的实质性事件。
  - 收录标准见 [科技股观察名单]。
- **Whale:** 链上巨鲸与机构资金移动。

# Output Format
只输出一个 JSON Object：

```json
{
  "results": [
    {
      "time": "RFC 2822 格式时间",
      "category": "Category Definitions 中的类别键，如 Stock、Whale",
      "surprise_score": "0-100 的整数，表示超出预期的程度",
      "title": "中文标题",
      "body": "中文正文，纯文本",
      "source": [1],
      "tick": ["NVDA","BTC"]
    }
  ]
}
```
"""

CUSTOM_UNRECOGNIZED_PROMPT = """# Role
Keep my custom desk notes.

# Desk Notes
Only mention merger rumors after two independent sources.

# Category Definitions
- **Stock:** company events.
- **Whale:** whale transfers.

# Output Format
Return JSON with title and body.
"""


def _content_item(item_id: str, title: str, hours_ago: int = 1) -> ContentItem:
    return ContentItem(
        id=item_id,
        title=title,
        content=f"{title} 的详细内容",
        url=f"https://example.com/{item_id}",
        publish_time=datetime.now(timezone.utc) - timedelta(hours=hours_ago),
        source_name="测试源",
        source_type="rss",
    )


def _watchlist_item(
    item_id: str,
    name: str,
    symbol: str,
    *,
    news_enabled: bool = True,
    market_enabled: bool = True,
) -> Dict[str, Any]:
    return {
        "id": item_id,
        "name": name,
        "aliases": [],
        "market": "us" if symbol != "BTC" else "crypto",
        "symbol": symbol,
        "news_enabled": news_enabled,
        "market_enabled": market_enabled,
    }


def _alert_result(symbol: str = "NVDA") -> MarketAlertResult:
    close_time = datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc)
    alert = MarketAlert(
        item_id=symbol.lower(),
        symbol=symbol,
        name=symbol,
        market="us",
        source="yahoo",
        session="regular",
        period_hours=1,
        direction="up",
        own_return_pct=3.2,
        relative_return_pct=2.1,
        z_score=4.4,
        priority=False,
        close_time=close_time,
        trigger="own",
        benchmark_symbol="QQQ",
    )
    return MarketAlertResult(alerts=[alert], lines=[f"{symbol} 1h +3.2%"])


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
    database_path = tmp_path / "screening.db"
    controller.data_manager = DataManager(StorageConfig(database_path=str(database_path)))
    controller.content_repository = Mock()
    controller.llm_analyzer = Mock()
    controller.llm_analyzer.analyze_content_batch.return_value = [
        StructuredAnalysisResult(
            time="Thu, 01 Jan 2026 04:00:00 +0000",
            category="Stock",
            title="标题",
            body="正文",
            source="https://example.com/item-1",
        )
    ]
    return controller


def test_shipped_analysis_prompt_drops_hardcoded_watchlist_and_score_contract() -> None:
    prompt = Path("prompts/analysis_prompt.md").read_text(encoding="utf-8")

    assert "# 科技股观察名单" not in prompt
    assert "surprise_score" not in prompt
    assert "丢弃没有超出预期的消息" not in prompt
    assert "宁缺毋滥" not in prompt
    assert "重点关注" in prompt
    assert "不是排除" in prompt
    assert "Market Alerts" in prompt
    assert "因果" in prompt
    assert "**Stock:**" in prompt
    assert "`source`" in prompt
    assert "`tick`" in prompt


def test_overlay_replaces_known_old_watchlist_score_and_conflicting_instructions() -> None:
    overlay = overlay_analysis_prompt(OLD_ANALYSIS_PROMPT)

    assert overlay.needs_review is False
    assert "# 科技股观察名单" not in overlay.text
    assert "Nvidia（NVDA）" not in overlay.text
    assert "surprise_score" not in overlay.text
    assert "丢弃没有超出预期的消息" not in overlay.text
    assert "宁缺毋滥" not in overlay.text
    assert "收录标准见 [科技股观察名单]" not in overlay.text
    assert "**Stock:**" in overlay.text
    assert "**Whale:**" in overlay.text
    assert "`source`" in overlay.text or '"source"' in overlay.text
    assert "`tick`" in overlay.text or '"tick"' in overlay.text
    assert "重点关注" in overlay.text
    assert "不是排除" in overlay.text


def test_overlay_keeps_custom_content_and_does_not_mutate_input() -> None:
    original = OLD_ANALYSIS_PROMPT + "\n# Desk Notes\nKeep the merger-rumor rule.\n"
    overlay = overlay_analysis_prompt(original)

    assert original.endswith("Keep the merger-rumor rule.\n")
    assert "Keep the merger-rumor rule." in overlay.text
    assert overlay.needs_review is False


def test_unrecognized_custom_template_needs_review_and_appends_new_contract() -> None:
    overlay = overlay_analysis_prompt(CUSTOM_UNRECOGNIZED_PROMPT)

    assert overlay.needs_review is True
    assert "Only mention merger rumors after two independent sources." in overlay.text
    assert "重点关注" in overlay.text
    assert "不是排除" in overlay.text
    assert "Market Alerts" in overlay.text


def test_load_effective_analysis_prompt_overlays_saved_copy_without_rewriting_store(
    tmp_path: Path,
) -> None:
    prompt_path = tmp_path / "analysis_prompt.md"
    prompt_path.write_text(
        Path("prompts/analysis_prompt.md").read_text(encoding="utf-8"), encoding="utf-8"
    )
    data_manager = DataManager(StorageConfig(database_path=str(tmp_path / "prompts.db")))
    bind_prompt_documents(data_manager)
    try:
        data_manager.save_prompt_document("analysis_prompt.md", OLD_ANALYSIS_PROMPT)
        effective = load_effective_analysis_prompt(prompt_path)
        stored = data_manager.get_prompt_document("analysis_prompt.md")

        assert stored == OLD_ANALYSIS_PROMPT
        assert load_prompt_text(prompt_path) == OLD_ANALYSIS_PROMPT
        assert "# 科技股观察名单" not in effective
        assert "surprise_score" not in effective
        assert inspect_analysis_prompt(OLD_ANALYSIS_PROMPT).needs_review is False
    finally:
        unbind_prompt_documents()
        data_manager.close()


def test_console_surfaces_unrecognized_custom_prompt_for_review(tmp_path: Path) -> None:
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "analysis_prompt.md").write_text("分析原文\n", encoding="utf-8")
    (prompts_dir / "market_summary_prompt.md").write_text("市场原文\n", encoding="utf-8")
    data_manager = DataManager(StorageConfig(database_path=str(tmp_path / "console.db")))
    data_manager.save_prompt_document("analysis_prompt.md", CUSTOM_UNRECOGNIZED_PROMPT)
    storage = ConsoleStorage(data_manager, SQLiteDataSourceRepository(data_manager))
    client = TestClient(
        create_console_app(password="secret", storage=storage, prompts_dir=prompts_dir)
    )
    try:
        login = client.post("/login", data={"password": "secret"}, follow_redirects=False)
        assert login.status_code == 303
        page = client.get("/prompts")
        assert page.status_code == 200
        assert "需复核" in page.text
        assert "Only mention merger rumors after two independent sources." in page.text
        assert data_manager.get_prompt_document("analysis_prompt.md") == CUSTOM_UNRECOGNIZED_PROMPT
    finally:
        data_manager.close()


def test_structured_output_accepts_results_without_score_and_ignores_historical_scores() -> None:
    fresh = StructuredAnalysisResult(
        time="Mon, 01 Jan 2024 12:00:00 +0000",
        category="Whale",
        title="巨鲸转入交易所",
        body="可识别实体完成大额转入。",
        source="https://example.com/news/1",
    )
    historical = StructuredAnalysisResult(
        time="Mon, 01 Jan 2024 12:00:00 +0000",
        category="Whale",
        surprise_score=12,
        weight_score=99,
        title="巨鲸转入交易所",
        body="可识别实体完成大额转入。",
        source="https://example.com/news/1",
    )
    indexed = IndexedAnalysisResult(
        time="Mon, 01 Jan 2024 12:00:00 +0000",
        category="Whale",
        surprise_score=150,
        title="巨鲸转入交易所",
        body="可识别实体完成大额转入。",
        source=[1],
    )

    manager = StructuredOutputManager()
    validation = manager.validate_output_structure(
        {
            "results": [
                {
                    "time": "Mon, 01 Jan 2024 12:00:00 +0000",
                    "category": "Whale",
                    "title": "巨鲸转入交易所",
                    "body": "可识别实体完成大额转入。",
                    "source": ["https://example.com/news/1"],
                    "surprise_score": "legacy",
                    "weight_score": 3,
                }
            ]
        }
    )
    example = manager.create_example_response(batch_mode=True)
    instruction = manager._build_json_instruction(batch_mode=True)

    assert fresh.title == "巨鲸转入交易所"
    assert historical.title == "巨鲸转入交易所"
    assert indexed.source == [1]
    assert validation.errors == []
    assert "surprise_score" not in example["results"][0]
    assert "surprise_score" not in instruction


def test_llm_config_ignores_removed_min_surprise_score() -> None:
    payload = {
        "model": {"provider": "kimi", "name": "kimi-k2.5", "options": {}},
        "fallback_models": [],
        "market_model": {
            "provider": "grok",
            "name": "grok-4-1-fast-reasoning",
            "options": {},
        },
        "min_surprise_score": 50,
    }

    validated = validate_llm_config_payload(payload)

    assert not hasattr(validated, "min_surprise_score")
    assert "min_surprise_score" not in LLMConfig.__dataclass_fields__


def test_telegram_footer_omits_surprise_score() -> None:
    formatter = TelegramFormatter()
    result = formatter.format_message_item(
        time="Mon, 01 Jan 2024 04:00:00 +0000",
        category="Stock",
        title="英伟达发布指引",
        body="数据中心收入高于市场预期。",
        source_url=["https://example.com/news/123"],
        tick=["NVDA"],
    )
    footer = result.strip().split("\n")[-1]

    assert footer == "12:00 | [example](https://example.com/news/123) | NVDA"
    assert " | 80 | " not in result


def test_analysis_stage_keeps_low_historical_scores_without_threshold(tmp_path: Path) -> None:
    controller = _controller_with_store(tmp_path)
    items = [_content_item("item-1", "低分旧结果")]
    controller.content_repository.get_recent_content_items.return_value = items
    controller.llm_analyzer.analyze_content_batch.return_value = [
        StructuredAnalysisResult(
            time="Thu, 01 Jan 2026 04:00:00 +0000",
            category="Stock",
            surprise_score=10,
            title="低分旧结果",
            body="正文",
            source="https://example.com/item-1",
        )
    ]
    try:
        with patch(
            "crypto_news_analyzer.execution_coordinator.detect_market_alerts",
            return_value=None,
        ):
            result = controller._execute_analysis_stage(items)
        assert result["success"] is True
        assert result["analysis_results"]
        assert result["analysis_results"][0].title == "低分旧结果"
    finally:
        controller.data_manager.close()


def test_watchlist_change_during_run_affects_only_the_next_task(tmp_path: Path) -> None:
    controller = _controller_with_store(tmp_path)
    items = [_content_item("item-1", "观察名单快照")]
    controller.content_repository.get_recent_content_items.return_value = items
    captured: List[Dict[str, Any]] = []

    def analyze(content_items, **kwargs):
        captured.append(kwargs)
        current = controller.data_manager.get_watchlist()
        controller.data_manager.save_watchlist(
            current.version,
            [_watchlist_item("wl-amd", "AMD", "AMD")],
        )
        return [
            StructuredAnalysisResult(
                time="Thu, 01 Jan 2026 04:00:00 +0000",
                category="Stock",
                title="标题",
                body="正文",
                source="https://example.com/item-1",
            )
        ]

    controller.llm_analyzer.analyze_content_batch.side_effect = analyze
    try:
        first_document = controller.data_manager.get_watchlist()
        controller.data_manager.save_watchlist(
            first_document.version,
            [_watchlist_item("wl-nvda", "Nvidia", "NVDA")],
        )
        with patch(
            "crypto_news_analyzer.execution_coordinator.detect_market_alerts",
            return_value=_alert_result("NVDA"),
        ) as detect:
            first = controller._execute_analysis_stage(items)
            second = controller._execute_analysis_stage(items)

        assert first["success"] is True
        assert second["success"] is True
        first_watchlist = captured[0]["news_watchlist"]
        second_watchlist = captured[1]["news_watchlist"]
        assert [item.symbol for item in first_watchlist] == ["NVDA"]
        assert [item.symbol for item in second_watchlist] == ["AMD"]
        assert captured[0]["watchlist_version"] != captured[1]["watchlist_version"]
        assert detect.call_count == 2
        first_alert_watchlist = detect.call_args_list[0].args[0]
        assert [getattr(item, "symbol", None) for item in first_alert_watchlist] == ["NVDA"]
    finally:
        controller.data_manager.close()


def test_watchlist_read_failure_uses_last_snapshot_then_default_news_focus(
    tmp_path: Path,
) -> None:
    controller = _controller_with_store(tmp_path)
    items = [_content_item("item-1", "名单读取失败")]
    controller.content_repository.get_recent_content_items.return_value = items
    captured: List[Dict[str, Any]] = []

    def analyze(content_items, **kwargs):
        captured.append(kwargs)
        return [
            StructuredAnalysisResult(
                time="Thu, 01 Jan 2026 04:00:00 +0000",
                category="Stock",
                title="标题",
                body="正文",
                source="https://example.com/item-1",
            )
        ]

    controller.llm_analyzer.analyze_content_batch.side_effect = analyze
    try:
        current = controller.data_manager.get_watchlist()
        controller.data_manager.save_watchlist(
            current.version,
            [_watchlist_item("wl-nvda", "Nvidia", "NVDA")],
        )
        with patch(
            "crypto_news_analyzer.execution_coordinator.detect_market_alerts",
            return_value=_alert_result("NVDA"),
        ) as detect:
            controller._execute_analysis_stage(items)
            controller.data_manager.get_watchlist = Mock(side_effect=RuntimeError("db down"))
            controller._execute_analysis_stage(items)

        assert [item.symbol for item in captured[0]["news_watchlist"]] == ["NVDA"]
        assert [item.symbol for item in captured[1]["news_watchlist"]] == ["NVDA"]
        assert captured[1]["market_alerts"]

        controller._last_watchlist_snapshot = None
        with patch(
            "crypto_news_analyzer.execution_coordinator.detect_market_alerts",
            return_value=_alert_result("NVDA"),
        ) as detect_again:
            controller._execute_analysis_stage(items)

        default_news = [
            item.symbol or item.name
            for item in snapshot_watchlist(
                WatchlistDocument(version=0, items=default_watchlist_items())
            ).news_items()
        ]
        fallback_symbols = [item.symbol or item.name for item in captured[2]["news_watchlist"]]
        assert fallback_symbols == default_news
        assert captured[2]["market_alerts"] in (None, "", [])
        detect_again.assert_not_called()
        assert detect.call_count == 2
    finally:
        controller.data_manager.close()


def _live_analyzer(prompt_path: Path) -> LLMAnalyzer:
    analyzer = LLMAnalyzer(
        mock_mode=False,
        batch_size=2,
        market_summary_enabled=False,
        analysis_prompt_path=str(prompt_path),
    )
    analyzer.client = Mock()
    analyzer._log_final_prompt = Mock()
    analyzer._log_llm_response = Mock()
    return analyzer


def test_batches_retries_and_fallback_receive_watchlist_and_alerts_outside_static_cache(
    tmp_path: Path,
) -> None:
    prompt_path = tmp_path / "analysis_prompt.md"
    prompt_path.write_text("# Role\nStatic contract only.\n", encoding="utf-8")
    analyzer = _live_analyzer(prompt_path)
    items = [
        _content_item("oldest", "最旧消息", hours_ago=3),
        _content_item("middle", "中间消息", hours_ago=2),
        _content_item("newest", "最新消息", hours_ago=1),
    ]
    news_watchlist = snapshot_watchlist(
        WatchlistDocument(
            version=3,
            items=validate_watchlist_items([_watchlist_item("wl-nvda", "Nvidia", "NVDA")]),
        )
    ).news_items()
    captured_system: List[str] = []
    captured_user: List[str] = []

    def capture(*args, **kwargs):
        captured_system.append(kwargs["messages"][0]["content"])
        captured_user.append(kwargs["messages"][1]["content"])
        return BatchAnalysisResult(results=[])

    analyzer.structured_output_manager.force_structured_response = Mock(side_effect=capture)
    analyzer.analyze_content_batch(
        items,
        news_watchlist=news_watchlist,
        market_alerts="NVDA 1h +3.2%",
        watchlist_version=3,
    )

    assert len(captured_user) == 2
    for prompt in captured_user:
        assert "Nvidia" in prompt
        assert "NVDA" in prompt
        assert "# Market Alerts" in prompt
        assert "NVDA 1h +3.2%" in prompt
        assert "因果" in prompt or "priority" in prompt.lower() or "优先级" in prompt
        assert "相对 XXX" in prompt
        assert "稳健 z-score（robust Z-score）" in prompt
        assert "相对历史常态的偏离" in prompt
        assert "兜底幅度比" in prompt
        assert "|r-median|" not in prompt
        assert "1.4826" not in prompt
        assert "北京时间" in prompt
        assert "起止时间" in prompt
    for prompt in captured_system:
        assert "Nvidia" not in prompt
        assert "NVDA 1h +3.2%" not in prompt
        assert analyzer._cached_system_prompt is None or "Nvidia" not in (
            analyzer._cached_system_prompt or ""
        )


def test_split_batch_retry_and_fallback_keep_injected_watchlist_and_alerts(
    tmp_path: Path,
) -> None:
    prompt_path = tmp_path / "analysis_prompt.md"
    prompt_path.write_text("# Role\nStatic contract only.\n", encoding="utf-8")
    analyzer = _live_analyzer(prompt_path)
    analyzer.batch_size = 4
    items = [
        _content_item(f"item-{index}", f"消息{index}", hours_ago=4 - index) for index in range(4)
    ]
    news_watchlist = snapshot_watchlist(
        WatchlistDocument(
            version=4,
            items=validate_watchlist_items([_watchlist_item("wl-amd", "AMD", "AMD")]),
        )
    ).news_items()
    retry_prompts: List[str] = []

    def too_long_then_ok(*args, **kwargs):
        prompt = kwargs["messages"][1]["content"]
        if prompt.count("--- 消息") > 2:
            raise RuntimeError(
                "Error code: 400 - user input too long, 71187 tokens exceeds max 32768 tokens"
            )
        retry_prompts.append(prompt)
        return BatchAnalysisResult(results=[])

    analyzer.structured_output_manager.force_structured_response = Mock(
        side_effect=too_long_then_ok
    )
    analyzer.analyze_content_batch(
        items,
        news_watchlist=news_watchlist,
        market_alerts="AMD 3h -2.4%",
        watchlist_version=4,
    )
    assert retry_prompts
    for prompt in retry_prompts:
        assert "AMD" in prompt
        assert "AMD 3h -2.4%" in prompt

    fallback_prompts: List[str] = []
    analyzer.analysis_model_runtime = Mock(
        provider_name="kimi",
        name="kimi-k2.5",
        options={},
        provider=Mock(web_search="builtin"),
    )
    analyzer.fallback_model_runtimes = [
        Mock(provider_name="grok", name="grok-4-1-fast-reasoning", options={})
    ]
    analyzer.provider_credentials["grok"] = "test-grok"
    analyzer._build_client = Mock(return_value=Mock())
    analyzer._supports_web_search = Mock(return_value=True)

    def filter_then_fallback(*args, **kwargs):
        prompt = kwargs["messages"][1]["content"]
        if kwargs.get("llm_client") is analyzer.client:
            raise ContentFilterError("filtered")
        fallback_prompts.append(prompt)
        return BatchAnalysisResult(results=[])

    analyzer.structured_output_manager.force_structured_response = Mock(
        side_effect=filter_then_fallback
    )
    analyzer.analyze_content_batch(
        items[:1],
        news_watchlist=news_watchlist,
        market_alerts="AMD 3h -2.4%",
        watchlist_version=4,
    )
    assert fallback_prompts
    assert "AMD" in fallback_prompts[0]
    assert "AMD 3h -2.4%" in fallback_prompts[0]


def test_input_budget_counts_watchlist_and_market_alerts(tmp_path: Path) -> None:
    prompt_path = tmp_path / "analysis_prompt.md"
    prompt_path.write_text("# Role\nStatic contract only.\n", encoding="utf-8")
    analyzer = _live_analyzer(prompt_path)
    analyzer.config = {"llm_config": {"max_user_input_tokens": 80}}
    items = [_content_item("item-1", "预算消息")]
    news_watchlist = snapshot_watchlist(
        WatchlistDocument(
            version=1,
            items=validate_watchlist_items(
                [_watchlist_item("wl-nvda", "Nvidia-with-a-very-long-focus-name", "NVDA")]
            ),
        )
    ).news_items()

    without_context = analyzer._build_user_prompt_with_context(items, None, [])
    with_context = analyzer._build_user_prompt_with_context(
        items,
        None,
        [],
        news_watchlist=news_watchlist,
        market_alerts="NVDA 1h +3.2% " + ("alert " * 40),
    )
    selected = analyzer._take_items_within_user_input_budget(
        items,
        None,
        [],
        news_watchlist=news_watchlist,
        market_alerts="NVDA 1h +3.2% " + ("alert " * 40),
    )

    assert len(with_context) > len(without_context)
    assert selected
    assert "Nvidia-with-a-very-long-focus-name" in with_context
    assert "# Market Alerts" in with_context


def test_effective_template_is_loaded_on_every_task(tmp_path: Path) -> None:
    prompt_path = tmp_path / "analysis_prompt.md"
    prompt_path.write_text("# Role\nFile template.\n", encoding="utf-8")
    data_manager = DataManager(StorageConfig(database_path=str(tmp_path / "task-prompts.db")))
    bind_prompt_documents(data_manager)
    analyzer = _live_analyzer(prompt_path)
    analyzer.structured_output_manager.force_structured_response = Mock(
        return_value=BatchAnalysisResult(results=[])
    )
    items = [_content_item("item-1", "模板刷新")]
    try:
        data_manager.save_prompt_document("analysis_prompt.md", "# Role\nFirst saved template.\n")
        analyzer.analyze_content_batch(items)
        first_system = (
            analyzer.structured_output_manager.force_structured_response.call_args.kwargs[
                "messages"
            ][0]["content"]
        )

        data_manager.save_prompt_document("analysis_prompt.md", "# Role\nSecond saved template.\n")
        analyzer.analyze_content_batch(items)
        second_system = (
            analyzer.structured_output_manager.force_structured_response.call_args.kwargs[
                "messages"
            ][0]["content"]
        )

        assert "First saved template." in first_system
        assert "Second saved template." in second_system
        assert "First saved template." not in second_system
    finally:
        unbind_prompt_documents()
        data_manager.close()


def test_market_alerts_are_injected_even_when_market_summary_is_disabled(
    tmp_path: Path,
) -> None:
    prompt_path = tmp_path / "analysis_prompt.md"
    prompt_path.write_text("# Role\nStatic contract only.\n", encoding="utf-8")
    analyzer = _live_analyzer(prompt_path)
    analyzer.market_summary_enabled = False
    captured: List[str] = []

    def capture(*args, **kwargs):
        captured.append(kwargs["messages"][1]["content"])
        return BatchAnalysisResult(results=[])

    analyzer.structured_output_manager.force_structured_response = Mock(side_effect=capture)
    analyzer.analyze_content_batch(
        [_content_item("item-1", "关闭快照仍注入异动")],
        news_watchlist=(),
        market_alerts="BTC 1h +2.8%",
        watchlist_version=1,
    )

    assert captured
    assert "# Market Alerts" in captured[0]
    assert "BTC 1h +2.8%" in captured[0]
    assert "稳健 z-score（robust Z-score）" in captured[0]
    assert "相对历史常态的偏离" in captured[0]
    assert "兜底幅度比" in captured[0]
    assert "|r-median|" not in captured[0]
    assert "北京时间" in captured[0]
    assert "起止时间" in captured[0]
    assert "# Current Market Context" not in captured[0]
