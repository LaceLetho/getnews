"""
LLM分析器测试

测试四步分析流程的实现。
"""

import pytest
from datetime import datetime
from typing import Any, Dict
from unittest.mock import Mock, patch
from crypto_news_analyzer.analyzers.llm_analyzer import LLMAnalyzer
from crypto_news_analyzer.analyzers.market_snapshot_service import MarketSnapshot
from crypto_news_analyzer.analyzers.structured_output_manager import (
    StructuredAnalysisResult,
    BatchAnalysisResult,
)
from crypto_news_analyzer.config.llm_registry import ModelConfig, resolve_model_runtime
from crypto_news_analyzer.models import ContentItem
from crypto_news_analyzer.utils.errors import ContentFilterError


@pytest.fixture
def mock_content_items():
    """创建模拟内容项"""
    return [
        ContentItem(
            id="test1",
            title="比特币突破50000美元",
            content="比特币价格今日突破50000美元大关，创下新高。",
            url="https://example.com/news/1",
            publish_time=datetime(2024, 1, 1, 12, 0),
            source_name="测试源1",
            source_type="rss",
        ),
        ContentItem(
            id="test2",
            title="以太坊升级完成",
            content="以太坊成功完成最新升级，网络性能显著提升。",
            url="https://example.com/news/2",
            publish_time=datetime(2024, 1, 1, 13, 0),
            source_name="测试源2",
            source_type="x",
        ),
        ContentItem(
            id="test3",
            title="SEC批准比特币ETF",
            content="美国证券交易委员会批准首个比特币现货ETF。",
            url="https://example.com/news/3",
            publish_time=datetime(2024, 1, 1, 14, 0),
            source_name="测试源3",
            source_type="rss",
        ),
    ]


@pytest.fixture
def mock_market_snapshot():
    """创建模拟市场快照"""
    return MarketSnapshot(
        content="当前市场处于上涨趋势，投资者情绪乐观。",
        timestamp=datetime(2024, 1, 1, 10, 0),
        source="mock",
        quality_score=0.85,
        is_valid=True,
    )


class TestLLMAnalyzer:
    """LLM分析器测试类"""

    def _make_content_item(self, item_id: str, title: str) -> ContentItem:
        return ContentItem(
            id=item_id,
            title=title,
            content=f"{title} 的详细内容",
            url=f"https://example.com/{item_id}",
            publish_time=datetime(2024, 1, 1, 12, 0),
            source_name="测试源",
            source_type="rss",
        )

    def _make_result(self, title: str, source: str) -> StructuredAnalysisResult:
        return StructuredAnalysisResult(
            time="Mon, 01 Jan 2024 12:00:00 +0000",
            category="Whale",
            surprise_score=80,
            title=title,
            body=f"{title} 的正文",
            source=source,
        )

    def _make_llm_config(self) -> Dict[str, Any]:
        return {
            "llm_config": {
                "model": {
                    "provider": "kimi",
                    "name": "kimi-k2.5",
                    "options": {},
                },
                "fallback_models": [
                    {
                        "provider": "grok",
                        "name": "grok-4-1-fast-reasoning",
                        "options": {},
                    }
                ],
                "market_model": {
                    "provider": "grok",
                    "name": "grok-4-1-fast-reasoning",
                    "options": {},
                },
            }
        }

    def test_initialization_mock_mode(self):
        """测试模拟模式初始化"""
        analyzer = LLMAnalyzer(mock_mode=True)

        assert analyzer.mock_mode is True
        assert analyzer.market_snapshot_service is not None
        assert analyzer.structured_output_manager is not None

    def test_initialization_with_api_keys(self):
        """测试使用API密钥初始化"""
        analyzer = LLMAnalyzer(
            provider_credentials={"kimi": "test_kimi_key", "grok": "test_grok_key"}, mock_mode=False
        )

        assert analyzer.provider_credentials["grok"] == "test_grok_key"
        assert analyzer.provider_credentials["kimi"] == "test_kimi_key"
        assert analyzer.KIMI_API_KEY == "test_kimi_key"
        assert analyzer.GROK_API_KEY == "test_grok_key"

    @patch("crypto_news_analyzer.analyzers.llm_analyzer.build_logged_openai_client")
    def test_opencode_go_initialization_uses_generic_openai_client_flow(self, mock_client_factory):
        runtime = resolve_model_runtime(
            ModelConfig(provider="opencode-go", name="kimi-k2.5", options={})
        )

        analyzer = LLMAnalyzer(
            provider_credentials={"opencode-go": "test-opencode-key"},
            model=runtime,
            mock_mode=False,
        )

        mock_client_factory.assert_called_once_with(
            api_key="test-opencode-key",
            base_url="https://opencode.ai/zen/go/v1",
            default_headers={"User-Agent": "opencode-go-client/1.0"},
        )
        assert analyzer.analysis_provider == "opencode-go"
        assert analyzer.analysis_api_key == "test-opencode-key"
        assert analyzer.client is mock_client_factory.return_value
        assert analyzer.client is not None
        assert getattr(analyzer.client, "_provider") == "opencode-go"
        assert analyzer._supports_web_search(runtime) is False

    def test_deepseek_provider_defaults_to_high_reasoning_and_web_search(self):
        runtime = resolve_model_runtime(
            ModelConfig(provider="deepseek", name="deepseek-flash", options={})
        )
        analyzer = LLMAnalyzer(model=runtime, mock_mode=True)

        assert analyzer._build_model_extra_body(runtime) == {"reasoning_effort": "high"}
        assert analyzer._supports_web_search(runtime) is True

    def test_grok_model_name_passthrough_enables_search_and_high_reasoning(self):
        runtime = resolve_model_runtime(
            ModelConfig(provider="grok", name="grok-4.7-latest", options={})
        )
        analyzer = LLMAnalyzer(model=runtime, mock_mode=True)

        assert analyzer._build_model_extra_body(runtime) == {"reasoning": {"effort": "high"}}
        assert analyzer._supports_web_search(runtime) is True

    def test_deepseek_thinking_level_high_maps_to_enabled(self):
        runtime = resolve_model_runtime(
            ModelConfig(
                provider="opencode-go",
                name="deepseek-v4-pro",
                options={"thinking_level": "high"},
            )
        )
        analyzer = LLMAnalyzer(model=runtime, mock_mode=True)

        assert analyzer._build_model_extra_body(runtime) == {"thinking": {"type": "high"}}

    def test_deepseek_thinking_level_disabled_stays_disabled(self):
        runtime = resolve_model_runtime(
            ModelConfig(
                provider="opencode-go",
                name="deepseek-v4-pro",
                options={"thinking_level": "disabled"},
            )
        )
        analyzer = LLMAnalyzer(model=runtime, mock_mode=True)

        assert analyzer._build_model_extra_body(runtime) == {"thinking": {"type": "disabled"}}

    def test_get_market_snapshot_mock_mode(self):
        """测试获取市场快照（模拟模式）"""
        analyzer = LLMAnalyzer(mock_mode=True)

        snapshot = analyzer.get_market_snapshot(use_cached=False)

        assert snapshot is not None
        assert snapshot.source == "mock"
        assert snapshot.is_valid is True
        assert len(snapshot.content) > 0

    def test_get_market_snapshot_caching(self):
        """测试市场快照缓存"""
        analyzer = LLMAnalyzer(mock_mode=True)

        # 第一次获取
        snapshot1 = analyzer.get_market_snapshot(use_cached=False)

        # 第二次获取（使用缓存）
        snapshot2 = analyzer.get_market_snapshot(use_cached=True)

        # 应该是同一个对象
        assert snapshot1 is snapshot2

    def test_build_static_system_prompt(self):
        """测试构建静态系统提示词（不包含动态内容）"""
        analyzer = LLMAnalyzer(mock_mode=True)

        system_prompt = analyzer._build_static_system_prompt()

        assert system_prompt is not None
        assert len(system_prompt) > 0
        # 静态提示词不应包含占位符
        assert "${Grok_Summary_Here}" not in system_prompt
        assert "${outdated_news}" not in system_prompt

    def test_build_user_prompt_with_context(self, mock_content_items, mock_market_snapshot):
        """测试构建包含动态上下文的用户提示词"""
        analyzer = LLMAnalyzer(mock_mode=True)

        user_prompt = analyzer._build_user_prompt_with_context(
            mock_content_items, mock_market_snapshot
        )

        assert user_prompt is not None
        assert len(user_prompt) > 0
        # 用户提示词应包含市场快照
        assert "# Current Market Context" in user_prompt
        assert mock_market_snapshot.content in user_prompt
        # 用户提示词应包含缓存消息部分
        assert "# Outdated News" in user_prompt
        # 用户提示词应包含待分析内容
        assert "比特币突破50000美元" in user_prompt
        # 第二条是X内容，标题会被跳过，但内容应该在
        assert "以太坊成功完成最新升级" in user_prompt
        assert "SEC批准比特币ETF" in user_prompt
        # 当前时间在新闻和输出要求之后，避免改写可缓存前缀
        json_instruction = "请按照要求输出JSON格式的分析结果。"
        assert json_instruction in user_prompt
        assert user_prompt.index("# Current Time") > user_prompt.index(json_instruction)
        assert user_prompt.strip().splitlines()[-2] == "# Current Time"

    def test_disabled_market_summary_skips_fetch_and_context(
        self, mock_content_items, mock_market_snapshot
    ):
        """关闭 market_summary 时不获取快照，也不拼接 Current Market Context。"""
        analyzer = LLMAnalyzer(mock_mode=True, market_summary_enabled=False)
        analyzer.get_market_snapshot = Mock(
            side_effect=AssertionError("should not fetch market snapshot")
        )

        results = analyzer.analyze_content_batch(mock_content_items)

        analyzer.get_market_snapshot.assert_not_called()
        assert isinstance(results, list)

        user_prompt = analyzer._build_user_prompt_with_context(
            mock_content_items, mock_market_snapshot
        )
        assert "# Current Market Context" not in user_prompt
        assert mock_market_snapshot.content not in user_prompt
        assert "# Outdated News" in user_prompt
        assert "比特币突破50000美元" in user_prompt

    def test_analyze_content_batch_mock_mode(self, mock_content_items):
        """测试批量分析（模拟模式）"""
        analyzer = LLMAnalyzer(mock_mode=True)

        results = analyzer.analyze_content_batch(mock_content_items)

        assert isinstance(results, list)
        # 模拟模式会过滤部分内容
        assert len(results) <= len(mock_content_items)

        # 验证结果格式
        for result in results:
            assert isinstance(result, StructuredAnalysisResult)
            assert result.time is not None
            assert result.category is not None
            assert 0 <= result.surprise_score <= 100
            assert result.summary is not None
            assert result.source is not None

    def test_analyze_content_batch_empty_list(self):
        """测试批量分析空列表"""
        analyzer = LLMAnalyzer(mock_mode=True)

        results = analyzer.analyze_content_batch([])

        assert results == []

    def test_get_dynamic_categories(self):
        """测试提取动态分类"""
        analyzer = LLMAnalyzer(mock_mode=True)

        mock_results = [
            StructuredAnalysisResult(
                time="2024-01-01 12:00",
                category="Whale",
                surprise_score=85,
                title="测试1",
                body="测试1",
                source="https://example.com/1",
            ),
            StructuredAnalysisResult(
                time="2024-01-01 13:00",
                category="Fed",
                surprise_score=90,
                title="测试2",
                body="测试2",
                source="https://example.com/2",
            ),
            StructuredAnalysisResult(
                time="2024-01-01 14:00",
                category="Whale",
                surprise_score=75,
                title="测试3",
                body="测试3",
                source="https://example.com/3",
            ),
        ]

        categories = analyzer.get_dynamic_categories(mock_results)

        assert isinstance(categories, list)
        assert len(categories) == 2
        assert "Whale" in categories
        assert "Fed" in categories

    def test_should_ignore_content(self):
        """测试内容过滤"""
        analyzer = LLMAnalyzer(mock_mode=True)

        # 空内容应该被忽略
        assert analyzer.should_ignore_content("") is True
        assert analyzer.should_ignore_content("   ") is True

        # 太短的内容应该被忽略
        assert analyzer.should_ignore_content("短") is True

        # 正常内容不应该被忽略
        assert analyzer.should_ignore_content("这是一条正常的新闻内容，包含足够的信息。") is False

    def test_clear_cache(self):
        """测试清除缓存"""
        analyzer = LLMAnalyzer(mock_mode=True)

        # 获取快照以创建缓存
        analyzer.get_market_snapshot(use_cached=False)

        # 验证缓存存在
        cache_info = analyzer.get_cache_info()
        assert cache_info["has_cached_snapshot"] is True

        # 清除缓存
        analyzer.clear_cache()

        # 验证缓存已清除
        cache_info = analyzer.get_cache_info()
        assert cache_info["has_cached_snapshot"] is False

    def test_get_cache_info(self):
        """测试获取缓存信息"""
        analyzer = LLMAnalyzer(mock_mode=True)

        # 初始状态
        cache_info = analyzer.get_cache_info()
        assert cache_info["has_cached_snapshot"] is False
        assert cache_info["has_cached_prompt"] is False

        # 获取快照后
        snapshot = analyzer.get_market_snapshot(use_cached=False)
        cache_info = analyzer.get_cache_info()
        assert cache_info["has_cached_snapshot"] is True
        assert cache_info["snapshot_source"] == "mock"

    def test_update_config(self):
        """测试更新配置"""
        analyzer = LLMAnalyzer(mock_mode=True)

        # 初始值
        assert analyzer.temperature == 0.5
        assert analyzer.batch_size == 8

        # 更新配置
        analyzer.update_config(temperature=0.5, batch_size=20, max_tokens=2000)

        # 验证更新
        assert analyzer.temperature == 0.5
        assert analyzer.batch_size == 20
        assert analyzer.max_tokens == 2000

    def test_handle_empty_batch_response(self):
        """测试处理空批次响应"""
        analyzer = LLMAnalyzer(mock_mode=True)

        results = analyzer.handle_empty_batch_response()

        assert results == []

    def test_classify_content_dynamic_mock_mode(self):
        """测试动态分类单条内容（模拟模式）"""
        analyzer = LLMAnalyzer(mock_mode=True)

        result = analyzer.classify_content_dynamic(
            content="比特币价格突破新高", market_context="市场处于上涨趋势"
        )

        assert isinstance(result, StructuredAnalysisResult)
        assert result.category is not None
        assert 0 <= result.surprise_score <= 100

    def test_batch_processing_with_multiple_batches(self, mock_content_items):
        """测试多批次处理"""
        analyzer = LLMAnalyzer(mock_mode=True, batch_size=2)

        # 创建更多内容项以触发多批次处理
        items = mock_content_items * 3  # 9个项目，批次大小为2

        results = analyzer.analyze_content_batch(items)

        assert isinstance(results, list)
        # 验证结果数量合理
        assert len(results) <= len(items)

    def test_batch_outdated_news_propagates_prior_batch_titles(self, mock_market_snapshot):
        analyzer = LLMAnalyzer(mock_mode=False, batch_size=2)
        analyzer.client = Mock()
        analyzer._log_final_prompt = Mock()
        analyzer._log_llm_response = Mock()

        items = [
            self._make_content_item("batch-1-a", "原始输入标题 1"),
            self._make_content_item("batch-1-b", "原始输入标题 2"),
            self._make_content_item("batch-2-a", "第二批输入标题 1"),
            self._make_content_item("batch-2-b", "第二批输入标题 2"),
        ]
        batch_results = [
            BatchAnalysisResult(
                results=[
                    self._make_result("批次一最终标题 A", "https://example.com/batch-1-a"),
                    self._make_result("批次一最终标题 B", "https://example.com/batch-1-b"),
                ]
            ),
            BatchAnalysisResult(
                results=[
                    self._make_result("批次二最终标题", "https://example.com/batch-2-a"),
                ]
            ),
        ]
        captured_user_prompts = []

        def capture_and_return(*args, **kwargs):
            captured_user_prompts.append(kwargs["messages"][1]["content"])
            return batch_results.pop(0)

        analyzer.structured_output_manager.force_structured_response = Mock(
            side_effect=capture_and_return
        )

        results = analyzer._analyze_batch_with_structured_output(
            items=items,
            system_prompt="system prompt",
            market_snapshot=mock_market_snapshot,
            historical_titles=["手动历史标题"],
        )

        assert len(results) == 3
        assert "# Outdated News\n- 手动历史标题" in captured_user_prompts[0]
        assert "- 手动历史标题" in captured_user_prompts[1]
        assert "- 批次一最终标题 A" in captured_user_prompts[1]
        assert "- 批次一最终标题 B" in captured_user_prompts[1]
        assert "原始输入标题 1" not in captured_user_prompts[1]
        assert "原始输入标题 2" not in captured_user_prompts[1]

    def test_batch_outdated_news_uses_only_emitted_final_titles(self, mock_market_snapshot):
        analyzer = LLMAnalyzer(mock_mode=False, batch_size=1)
        analyzer.client = Mock()
        analyzer._log_final_prompt = Mock()
        analyzer._log_llm_response = Mock()

        items = [
            self._make_content_item("batch-1", "第一批原始输入标题"),
            self._make_content_item("batch-2", "第二批原始输入标题"),
        ]
        batch_results = [
            BatchAnalysisResult(
                results=[
                    self._make_result("第一批实际输出标题", "https://example.com/batch-1"),
                ]
            ),
            BatchAnalysisResult(results=[]),
        ]
        captured_user_prompts = []

        def capture_and_return(*args, **kwargs):
            captured_user_prompts.append(kwargs["messages"][1]["content"])
            return batch_results.pop(0)

        analyzer.structured_output_manager.force_structured_response = Mock(
            side_effect=capture_and_return
        )

        analyzer._analyze_batch_with_structured_output(
            items=items,
            system_prompt="system prompt",
            market_snapshot=mock_market_snapshot,
            historical_titles=[],
        )

        assert "- 第一批实际输出标题" in captured_user_prompts[1]
        assert "第一批原始输入标题" not in captured_user_prompts[1]

    def test_deepseek_flash_splits_batch_below_user_input_limit(self, mock_market_snapshot):
        """条数未超 batch_size，但用户输入超过模型上限时要拆成多次请求。"""
        runtime = resolve_model_runtime(
            ModelConfig(provider="deepseek", name="deepseek-flash", options={})
        )
        analyzer = LLMAnalyzer(mock_mode=False, batch_size=200, model=runtime)
        analyzer.client = Mock()
        analyzer._log_final_prompt = Mock()
        analyzer._log_llm_response = Mock()
        analyzer.structured_output_manager.force_structured_response = Mock(
            return_value=BatchAnalysisResult(results=[])
        )

        items = [
            ContentItem(
                id=f"long-{index}",
                title=f"长文标题 {index}",
                content="中" * 8000,
                url=f"https://example.com/long-{index}",
                publish_time=datetime(2024, 1, 1, 12, 0),
                source_name="测试源",
                source_type="rss",
            )
            for index in range(4)
        ]

        analyzer._analyze_batch_with_structured_output(
            items=items,
            system_prompt="system prompt",
            market_snapshot=mock_market_snapshot,
            historical_titles=[],
        )

        calls = analyzer.structured_output_manager.force_structured_response.call_args_list
        assert len(calls) >= 2
        for call in calls:
            prompt = call.kwargs["messages"][1]["content"]
            assert prompt.count("--- 消息") < len(items)

    def test_single_item_over_user_input_limit_is_truncated(self, mock_market_snapshot):
        """单条正文本身超过模型输入上限时，截断后再发送，而不是整批失败。"""
        runtime = resolve_model_runtime(
            ModelConfig(provider="deepseek", name="deepseek-flash", options={})
        )
        analyzer = LLMAnalyzer(mock_mode=False, batch_size=10, model=runtime)
        analyzer.client = Mock()
        analyzer._log_final_prompt = Mock()
        analyzer._log_llm_response = Mock()
        analyzer.structured_output_manager.force_structured_response = Mock(
            return_value=BatchAnalysisResult(results=[])
        )
        content = "中" * 200_000
        items = [
            ContentItem(
                id="huge-1",
                title="超长正文",
                content=content,
                url="https://example.com/huge-1",
                publish_time=datetime(2024, 1, 1, 12, 0),
                source_name="测试源",
                source_type="rss",
            )
        ]

        analyzer._analyze_batch_with_structured_output(
            items=items,
            system_prompt="system prompt",
            market_snapshot=mock_market_snapshot,
            historical_titles=[],
        )

        calls = analyzer.structured_output_manager.force_structured_response.call_args_list
        assert len(calls) == 1
        prompt = calls[0].kwargs["messages"][1]["content"]
        assert content not in prompt
        assert "[truncated]" in prompt

    def test_user_input_too_long_error_retries_smaller_batches(self, mock_market_snapshot):
        """接口仍返回 input too long 时，缩小批次重试，不能把这批新闻丢掉。"""
        runtime = resolve_model_runtime(
            ModelConfig(provider="opencode-go", name="deepseek-v4-pro", options={})
        )
        analyzer = LLMAnalyzer(mock_mode=False, batch_size=4, model=runtime)
        analyzer.client = Mock()
        analyzer._log_final_prompt = Mock()
        analyzer._log_llm_response = Mock()

        titles = [f"短讯标题 {index}" for index in range(4)]
        items = [
            self._make_content_item(f"short-{index}", title) for index, title in enumerate(titles)
        ]
        successful_prompts = []

        def respond(*args, **kwargs):
            prompt = kwargs["messages"][1]["content"]
            if prompt.count("--- 消息") > 2:
                raise RuntimeError(
                    "Error code: 400 - user input too long, 71187 tokens exceeds max 32768 tokens"
                )
            successful_prompts.append(prompt)
            return BatchAnalysisResult(results=[])

        analyzer.structured_output_manager.force_structured_response = Mock(side_effect=respond)

        analyzer._analyze_batch_with_structured_output(
            items=items,
            system_prompt="system prompt",
            market_snapshot=mock_market_snapshot,
            historical_titles=[],
        )

        assert len(successful_prompts) >= 2
        joined = "\n".join(successful_prompts)
        for title in titles:
            assert title in joined

    def test_analyze_content_batch_sends_items_from_oldest_to_newest(self):
        """分批请求 LLM 时，原始消息按发布时间从旧到新发送。"""
        analyzer = LLMAnalyzer(mock_mode=False, batch_size=2, market_summary_enabled=False)
        analyzer.client = Mock()
        analyzer._log_final_prompt = Mock()
        analyzer._log_llm_response = Mock()

        items = [
            ContentItem(
                id="newest",
                title="最新消息",
                content="最新消息正文",
                url="https://example.com/newest",
                publish_time=datetime(2024, 1, 1, 14, 0),
                source_name="测试源",
                source_type="rss",
            ),
            ContentItem(
                id="middle",
                title="中间消息",
                content="中间消息正文",
                url="https://example.com/middle",
                publish_time=datetime(2024, 1, 1, 13, 0),
                source_name="测试源",
                source_type="rss",
            ),
            ContentItem(
                id="oldest",
                title="最旧消息",
                content="最旧消息正文",
                url="https://example.com/oldest",
                publish_time=datetime(2024, 1, 1, 12, 0),
                source_name="测试源",
                source_type="rss",
            ),
        ]
        captured_user_prompts = []

        def capture_and_return(*args, **kwargs):
            captured_user_prompts.append(kwargs["messages"][1]["content"])
            return BatchAnalysisResult(results=[])

        analyzer.structured_output_manager.force_structured_response = Mock(
            side_effect=capture_and_return
        )

        analyzer.analyze_content_batch(items)

        assert len(captured_user_prompts) == 2
        first_prompt = captured_user_prompts[0]
        second_prompt = captured_user_prompts[1]
        assert first_prompt.index("最旧消息") < first_prompt.index("中间消息")
        assert "最新消息" not in first_prompt
        assert "最新消息" in second_prompt
        assert "最旧消息" not in second_prompt
        assert "中间消息" not in second_prompt

    def test_format_user_prompt_for_logging_extracts_message_from_json(self):
        analyzer = LLMAnalyzer(mock_mode=True)

        raw_prompt = (
            '{"timestamp": "2026-03-28T04:15:17.%fZ", '
            '"level": "INFO", '
            '"message": "第一行\\n\\n--- 消息 1 ---\\n内容: 示例内容"}'
        )

        formatted = analyzer._format_user_prompt_for_logging(raw_prompt)

        assert formatted == "第一行\n\n--- 消息 1 ---\n内容: 示例内容"

    def test_format_user_prompt_for_logging_keeps_plain_text(self):
        analyzer = LLMAnalyzer(mock_mode=True)

        raw_prompt = "# News\n内容: 普通提示词"

        formatted = analyzer._format_user_prompt_for_logging(raw_prompt)

        assert formatted == raw_prompt

    def test_format_user_prompt_for_logging_truncates_long_text(self):
        analyzer = LLMAnalyzer(mock_mode=True)

        raw_prompt = "A" * 5000 + "B" * 5000

        formatted = analyzer._format_user_prompt_for_logging(raw_prompt)

        assert "... [日志截断，省略 2000 字符] ..." in formatted
        assert formatted.startswith("A" * 4000)
        assert formatted.endswith("B" * 4000)
        assert len(formatted) > 8000

    def test_format_user_prompt_for_logging_keeps_full_text_when_debug_enabled(self):
        analyzer = LLMAnalyzer(
            mock_mode=True,
            config={"llm_config": {"enable_debug_logging": True}},
        )

        raw_prompt = "A" * 5000 + "B" * 5000

        formatted = analyzer._format_user_prompt_for_logging(raw_prompt)

        assert formatted == raw_prompt

    @patch("crypto_news_analyzer.analyzers.llm_analyzer.build_logged_openai_client")
    def test_kimi_content_filter_fallback_uses_configured_grok_with_search(
        self,
        mock_client_factory,
        mock_market_snapshot,
    ):
        llm_config = self._make_llm_config()
        analyzer = LLMAnalyzer(
            provider_credentials={"kimi": "test-kimi-key", "grok": "test-grok-key"},
            mock_mode=False,
            batch_size=1,
            model=resolve_model_runtime(ModelConfig(provider="kimi", name="kimi-k2.5", options={})),
            market_model=resolve_model_runtime(
                ModelConfig(provider="grok", name="grok-4-1-fast-reasoning", options={})
            ),
            config=llm_config,
        )
        analyzer.client = Mock()
        analyzer._log_final_prompt = Mock()
        analyzer._log_llm_response = Mock()

        items = [self._make_content_item("batch-1", "第一批输入标题")]
        fallback_result = BatchAnalysisResult(
            results=[
                self._make_result("Grok 备用输出标题", "https://example.com/batch-1"),
            ]
        )

        analyzer.structured_output_manager.force_structured_response = Mock(
            side_effect=[
                ContentFilterError("Kimi rejected", model="kimi-k2.5"),
                fallback_result,
            ]
        )

        results = analyzer._analyze_batch_with_structured_output(
            items=items,
            system_prompt="system prompt",
            market_snapshot=mock_market_snapshot,
            historical_titles=[],
        )

        assert len(results) == 1
        assert results[0].title == "Grok 备用输出标题"
        assert analyzer.structured_output_manager.force_structured_response.call_count == 2

        fallback_call = analyzer.structured_output_manager.force_structured_response.call_args_list[
            1
        ]
        assert fallback_call.kwargs["model"] == "grok-4-1-fast-reasoning"
        assert fallback_call.kwargs["enable_web_search"] is True
        assert fallback_call.kwargs["llm_client"] is mock_client_factory.return_value
        assert analyzer._last_used_model == "Kimi (主模型) -> Grok (备用模型)"

    @patch("crypto_news_analyzer.analyzers.llm_analyzer.OpenAI")
    def test_kimi_content_filter_fallback_grok_failure_raises(
        self,
        mock_openai_cls,
        mock_market_snapshot,
    ):
        llm_config = self._make_llm_config()
        analyzer = LLMAnalyzer(
            provider_credentials={"kimi": "test-kimi-key", "grok": "test-grok-key"},
            mock_mode=False,
            batch_size=1,
            model=resolve_model_runtime(ModelConfig(provider="kimi", name="kimi-k2.5", options={})),
            market_model=resolve_model_runtime(
                ModelConfig(provider="grok", name="grok-4-1-fast-reasoning", options={})
            ),
            config=llm_config,
        )
        analyzer.client = Mock()
        analyzer._log_final_prompt = Mock()
        analyzer._log_llm_response = Mock()

        items = [self._make_content_item("batch-1", "第一批输入标题")]
        analyzer.structured_output_manager.force_structured_response = Mock(
            side_effect=[
                ContentFilterError("Kimi rejected", model="kimi-k2.5"),
                RuntimeError("insufficient balance"),
            ]
        )

        with pytest.raises(RuntimeError, match="insufficient balance"):
            analyzer._analyze_batch_with_structured_output(
                items=items,
                system_prompt="system prompt",
                market_snapshot=mock_market_snapshot,
                historical_titles=[],
            )

    def test_opencode_go_kimi_named_model_does_not_enable_web_search(
        self,
        mock_market_snapshot,
    ):
        runtime = resolve_model_runtime(
            ModelConfig(provider="opencode-go", name="kimi-k2.5", options={})
        )
        analyzer = LLMAnalyzer(
            provider_credentials={"opencode-go": "test-opencode-key"},
            mock_mode=False,
            batch_size=1,
            model=runtime,
        )
        analyzer.client = Mock()
        analyzer._log_final_prompt = Mock()
        analyzer._log_llm_response = Mock()

        analyzer.structured_output_manager.force_structured_response = Mock(
            return_value=BatchAnalysisResult(results=[])
        )

        analyzer._analyze_batch_with_structured_output(
            items=[self._make_content_item("batch-1", "第一批输入标题")],
            system_prompt="system prompt",
            market_snapshot=mock_market_snapshot,
            historical_titles=[],
        )

        call = analyzer.structured_output_manager.force_structured_response.call_args
        assert call.kwargs["model"] == "kimi-k2.5"
        assert call.kwargs["enable_web_search"] is False


class TestLLMAnalyzerIntegration:
    """LLM分析器集成测试"""

    def test_four_step_workflow_mock_mode(self, mock_content_items):
        """测试四步工作流（模拟模式）"""
        analyzer = LLMAnalyzer(mock_mode=True)

        # 第一步：获取市场快照
        snapshot = analyzer.get_market_snapshot(use_cached=False)
        assert snapshot is not None
        assert snapshot.is_valid is True

        # 第二步：合并提示词
        system_prompt = analyzer.merge_prompts_with_snapshot(snapshot)
        assert system_prompt is not None
        assert snapshot.content in system_prompt

        # 第三步和第四步：批量分析
        results = analyzer.analyze_content_batch(mock_content_items, use_cached_snapshot=True)
        assert isinstance(results, list)

        # 验证结果
        for result in results:
            assert isinstance(result, StructuredAnalysisResult)
            assert result.category is not None
            assert 0 <= result.surprise_score <= 100

    def test_dynamic_category_extraction(self, mock_content_items):
        """测试动态分类提取"""
        analyzer = LLMAnalyzer(mock_mode=True)

        # 分析内容
        results = analyzer.analyze_content_batch(mock_content_items)

        # 提取分类
        categories = analyzer.get_dynamic_categories(results)

        # 验证分类是动态的（不硬编码）
        assert isinstance(categories, list)
        assert len(categories) > 0

        # 验证所有结果的分类都在提取的分类列表中
        for result in results:
            assert result.category in categories


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
