"""
测试结构化输出管理器

测试StructuredOutputManager类的核心功能，包括：
- 结构化输出强制
- 输出格式验证
- 错误恢复机制
- 多种库支持
"""

import pytest
import json
from unittest.mock import Mock, MagicMock, patch
from types import SimpleNamespace
from pydantic import ValidationError

from crypto_news_analyzer.analyzers.structured_output_manager import (
    StructuredOutputManager,
    StructuredAnalysisResult,
    BatchAnalysisResult,
    ValidationResult,
    StructuredOutputLibrary,
)
from crypto_news_analyzer.utils.errors import ContentFilterError


class TestStructuredAnalysisResult:
    """测试StructuredAnalysisResult数据模型"""

    def test_valid_result_creation(self):
        """测试创建有效的结果对象"""
        result = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="大户动向",
            surprise_score=85,
            title="某巨鲸地址转移10000 ETH到交易所",
            body="某巨鲸地址转移10000 ETH到交易所",
            source="https://example.com/news/123",
        )

        assert result.time == "2024-01-01 12:00"
        assert result.category == "大户动向"
        assert result.surprise_score == 85
        assert result.title == "某巨鲸地址转移10000 ETH到交易所"
        assert result.body == "某巨鲸地址转移10000 ETH到交易所"
        assert result.source == ["https://example.com/news/123"]
        assert result.tick == []

    def test_tick_list_is_normalized(self):
        """tick 收成去重大写代码列表。"""
        result = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="Stock",
            surprise_score=85,
            title="英伟达发布超预期指引",
            body="数据中心收入高于市场预期。",
            source="https://example.com/news/123",
            tick=[" nvda ", "BTC", "NVDA", ""],
        )

        assert result.tick == ["NVDA", "BTC"]

    def test_tick_accepts_single_string(self):
        """单个 tick 字符串也会收成列表。"""
        result = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="Stock",
            surprise_score=85,
            title="英伟达发布超预期指引",
            body="数据中心收入高于市场预期。",
            source="https://example.com/news/123",
            tick="nvda",
        )

        assert result.tick == ["NVDA"]

    def test_missing_tick_defaults_to_empty_list(self):
        """模型漏写 tick 时结果仍可解析。"""
        result = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="MacroLiquidity",
            surprise_score=70,
            title="美联储意外加息",
            body="隔夜利率路径被重新定价。",
            source="https://example.com/news/123",
        )

        assert result.tick == []

    def test_surprise_score_validation(self):
        """测试surprise_score的范围验证"""
        # 有效范围
        result = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="测试",
            surprise_score=0,
            title="测试",
            body="测试",
            source="https://example.com",
        )
        assert result.surprise_score == 0

        result = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="测试",
            surprise_score=100,
            title="测试",
            body="测试",
            source="https://example.com",
        )
        assert result.surprise_score == 100

        # 无效范围
        with pytest.raises(ValidationError):
            StructuredAnalysisResult(
                time="2024-01-01 12:00",
                category="测试",
                surprise_score=-1,
                title="测试",
                body="测试",
                source="https://example.com",
            )

        with pytest.raises(ValidationError):
            StructuredAnalysisResult(
                time="2024-01-01 12:00",
                category="测试",
                surprise_score=101,
                title="测试",
                body="测试",
                source="https://example.com",
            )

    def test_empty_field_validation(self):
        """测试空字段验证"""
        # 空时间
        with pytest.raises(ValidationError):
            StructuredAnalysisResult(
                time="",
                category="测试",
                surprise_score=50,
                title="测试",
                body="测试",
                source="https://example.com",
            )

        # 空分类
        with pytest.raises(ValidationError):
            StructuredAnalysisResult(
                time="2024-01-01 12:00",
                category="",
                surprise_score=50,
                title="测试",
                body="测试",
                source="https://example.com",
            )

        # 空标题
        with pytest.raises(ValidationError):
            StructuredAnalysisResult(
                time="2024-01-01 12:00",
                category="测试",
                surprise_score=50,
                title="",
                body="测试",
                source="https://example.com",
            )

        # 空正文
        with pytest.raises(ValidationError):
            StructuredAnalysisResult(
                time="2024-01-01 12:00",
                category="测试",
                surprise_score=50,
                title="测试",
                body="",
                source="https://example.com",
            )

    def test_source_url_validation(self):
        """测试source URL验证"""
        # 有效URL
        result = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="测试",
            surprise_score=50,
            title="测试",
            body="测试",
            source="https://example.com/news",
        )
        assert result.source == ["https://example.com/news"]

        result = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="测试",
            surprise_score=50,
            title="测试",
            body="测试",
            source="http://example.com/news",
        )
        assert result.source == ["http://example.com/news"]

        # 无效URL
        with pytest.raises(ValidationError):
            StructuredAnalysisResult(
                time="2024-01-01 12:00",
                category="测试",
                surprise_score=50,
                title="测试",
                body="测试",
                source="not-a-url",
            )


class TestBatchAnalysisResult:
    """测试BatchAnalysisResult数据模型"""

    def test_empty_batch_result(self):
        """测试空批量结果（所有内容被过滤）"""
        batch = BatchAnalysisResult(results=[])
        assert batch.results == []
        assert len(batch.results) == 0

    def test_batch_with_multiple_results(self):
        """测试包含多个结果的批量结果"""
        results = [
            StructuredAnalysisResult(
                time="2024-01-01 12:00",
                category="大户动向",
                surprise_score=85,
                title="测试1",
                body="测试1",
                source="https://example.com/1",
            ),
            StructuredAnalysisResult(
                time="2024-01-01 13:00",
                category="安全事件",
                surprise_score=95,
                title="测试2",
                body="测试2",
                source="https://example.com/2",
            ),
        ]

        batch = BatchAnalysisResult(results=results)
        assert len(batch.results) == 2
        assert batch.results[0].category == "大户动向"
        assert batch.results[1].category == "安全事件"


class TestStructuredOutputManager:
    """测试StructuredOutputManager类"""

    def test_initialization(self):
        """测试初始化"""
        manager = StructuredOutputManager(library="instructor")
        assert manager.library == StructuredOutputLibrary.INSTRUCTOR
        assert manager.output_schema is not None

    def test_unsupported_library_fallback(self):
        """测试不支持的库回退到默认库"""
        manager = StructuredOutputManager(library="unsupported")
        assert manager.library == StructuredOutputLibrary.INSTRUCTOR

    def test_get_supported_libraries(self):
        """测试获取支持的库列表"""
        manager = StructuredOutputManager()
        libraries = manager.get_supported_libraries()
        assert "instructor" in libraries
        assert "native_json" in libraries

    def test_get_output_schema(self):
        """测试获取输出schema"""
        manager = StructuredOutputManager()
        schema = manager.get_output_schema()

        assert "properties" in schema
        assert "time" in schema["properties"]
        assert "category" in schema["properties"]
        assert "surprise_score" in schema["properties"]
        assert "title" in schema["properties"]
        assert "body" in schema["properties"]
        assert "source" in schema["properties"]
        assert "tick" in schema["properties"]

    def test_setup_output_schema(self):
        """测试设置自定义schema"""
        manager = StructuredOutputManager()

        custom_schema = {"custom": "schema"}
        manager.setup_output_schema(custom_schema)
        assert manager.output_schema == custom_schema

        # 重置为默认
        manager.setup_output_schema(None)
        assert "properties" in manager.output_schema

    def test_validate_output_structure_single_valid(self):
        """测试验证单个有效结果"""
        manager = StructuredOutputManager()

        response = {
            "time": "2024-01-01 12:00",
            "category": "大户动向",
            "surprise_score": 85,
            "title": "测试标题",
            "body": "测试内容",
            "source": "https://example.com/news",
        }

        result = manager.validate_output_structure(response)
        assert not result.errors
        assert len(result.errors) == 0

    def test_validate_output_structure_single_invalid(self):
        """测试验证单个无效结果"""
        manager = StructuredOutputManager()

        # 缺少必需字段
        response = {
            "time": "2024-01-01 12:00",
            "category": "大户动向",
            # 缺少其他字段
        }

        result = manager.validate_output_structure(response)
        assert result.errors
        assert len(result.errors) > 0

    def test_validate_output_structure_batch_valid(self):
        """测试验证批量有效结果"""
        manager = StructuredOutputManager()

        response = {
            "results": [
                {
                    "time": "2024-01-01 12:00",
                    "category": "大户动向",
                    "surprise_score": 85,
                    "title": "测试1",
                    "body": "内容1",
                    "source": "https://example.com/1",
                },
                {
                    "time": "2024-01-01 13:00",
                    "category": "安全事件",
                    "surprise_score": 95,
                    "title": "测试2",
                    "body": "内容2",
                    "source": "https://example.com/2",
                },
            ]
        }

        result = manager.validate_output_structure(response)
        assert not result.errors
        assert len(result.errors) == 0

    def test_validate_output_structure_batch_empty(self):
        """测试验证空批量结果"""
        manager = StructuredOutputManager()

        response = {"results": []}

        result = manager.validate_output_structure(response)
        assert not result.errors
        assert len(result.warnings) > 0  # 应该有警告

    def test_validate_output_structure_batch_invalid(self):
        """测试验证批量无效结果"""
        manager = StructuredOutputManager()

        response = {
            "results": [
                {
                    "time": "2024-01-01 12:00",
                    "category": "大户动向",
                    "surprise_score": 150,  # 超出范围
                    "title": "测试",
                    "body": "测试",
                    "body": "测试",
                    "source": "https://example.com",
                }
            ]
        }

        result = manager.validate_output_structure(response)
        assert result.errors
        assert len(result.errors) > 0

    def test_create_example_response_single(self):
        """测试创建单个示例响应"""
        manager = StructuredOutputManager()
        example = manager.create_example_response(batch_mode=False)

        assert "time" in example
        assert "category" in example
        assert "surprise_score" in example
        assert "title" in example
        assert "body" in example
        assert "source" in example
        assert "tick" in example

    def test_create_example_response_batch(self):
        """测试创建批量示例响应"""
        manager = StructuredOutputManager()
        example = manager.create_example_response(batch_mode=True)

        assert "results" in example
        assert isinstance(example["results"], list)
        assert len(example["results"]) > 0

    def test_extract_json_from_markdown(self):
        """测试从markdown代码块提取JSON"""
        manager = StructuredOutputManager()

        # 带json标记的代码块
        text = """
这是一些文本
```json
{
    "time": "2024-01-01 12:00",
    "category": "测试",
    "surprise_score": 50,
    "title": "测试",
    "body": "测试内容",
    "source": "https://example.com"
}
```
更多文本
"""

        json_str = manager._extract_json_from_markdown(text)
        assert json_str is not None
        data = json.loads(json_str)
        assert data["category"] == "测试"

        # 不带json标记的代码块
        text2 = """
```
{
    "time": "2024-01-01 12:00",
    "category": "测试2",
    "surprise_score": 60,
    "title": "测试2",
    "body": "内容2",
    "source": "https://example.com"
}
```
"""

        json_str2 = manager._extract_json_from_markdown(text2)
        assert json_str2 is not None
        data2 = json.loads(json_str2)
        assert data2["category"] == "测试2"

    def test_handle_malformed_response_with_markdown(self):
        """测试处理包含markdown的格式错误响应"""
        manager = StructuredOutputManager()

        response = """
这是一些解释文本
```json
{
    "time": "2024-01-01 12:00",
    "category": "大户动向",
    "surprise_score": 85,
    "title": "测试标题",
    "body": "测试内容",
    "source": "https://example.com/news"
}
```
"""

        result = manager.handle_malformed_response(response, batch_mode=False)
        assert result is not None
        assert isinstance(result, StructuredAnalysisResult)
        assert result.category == "大户动向"

    def test_handle_malformed_response_invalid(self):
        """测试处理无法恢复的格式错误响应"""
        manager = StructuredOutputManager()

        response = "这不是有效的JSON"

        result = manager.handle_malformed_response(response, batch_mode=False)
        assert result is None

    def test_setup_instructor_client_openai(self):
        """测试设置OpenAI instructor客户端"""
        manager = StructuredOutputManager(library="instructor")

        # 测试当instructor未安装时的错误处理
        # 由于instructor已安装，我们只测试客户端类型检测逻辑
        mock_client = Mock()
        mock_client.__class__.__name__ = "OpenAI"

        # 这个测试验证方法存在且可以被调用
        # 实际的instructor集成将在集成测试中验证
        assert hasattr(manager, "setup_instructor_client")
        assert callable(manager.setup_instructor_client)

    def test_build_json_instruction_single(self):
        """测试构建单个结果的JSON指令"""
        manager = StructuredOutputManager()
        instruction = manager._build_json_instruction(batch_mode=False)

        assert "time" in instruction
        assert "category" in instruction
        assert "surprise_score" in instruction
        assert "title" in instruction
        assert "body" in instruction
        assert "source" in instruction

    def test_build_json_instruction_batch(self):
        """测试构建批量结果的JSON指令"""
        manager = StructuredOutputManager()
        instruction = manager._build_json_instruction(batch_mode=True)

        assert "results" in instruction
        assert "[]" in instruction  # 提到空列表

    def test_add_json_instruction_to_messages_with_system(self):
        """测试向已有系统消息添加JSON指令"""
        manager = StructuredOutputManager()

        messages = [
            {"role": "system", "content": "你是一个助手"},
            {"role": "user", "content": "分析这个"},
        ]

        instruction = "JSON格式要求"
        result = manager._add_json_instruction_to_messages(messages, instruction)

        assert len(result) == 2
        assert "JSON格式要求" in result[0]["content"]
        assert "你是一个助手" in result[0]["content"]

    def test_add_json_instruction_to_messages_without_system(self):
        """测试向没有系统消息的消息列表添加JSON指令"""
        manager = StructuredOutputManager()

        messages = [{"role": "user", "content": "分析这个"}]

        instruction = "JSON格式要求"
        result = manager._add_json_instruction_to_messages(messages, instruction)

        assert len(result) == 2
        assert result[0]["role"] == "system"
        assert "JSON格式要求" in result[0]["content"]


class TestValidationResult:
    """测试ValidationResult数据类"""

    def test_valid_result(self):
        """测试有效的验证结果"""
        result = ValidationResult(errors=[], warnings=[])

        assert not result.errors
        assert len(result.errors) == 0
        assert len(result.warnings) == 0

    def test_invalid_result_with_errors(self):
        """测试包含错误的验证结果"""
        result = ValidationResult(errors=["错误1", "错误2"], warnings=["警告1"])

        assert result.errors
        assert len(result.errors) == 2
        assert len(result.warnings) == 1


class TestDeepSeekWebSearch:
    def test_force_structured_response_declares_server_web_search(self):
        manager = StructuredOutputManager()
        payload = {
            "results": [
                {
                    "time": "Wed, 25 Mar 2026 17:36:34 +0800",
                    "category": "BlackSwan",
                    "surprise_score": 78,
                    "title": "标题",
                    "body": "正文",
                    "source": ["https://example.com", "https://example.com/detail"],
                }
            ]
        }
        message = SimpleNamespace(
            content=json.dumps(payload, ensure_ascii=False),
            reasoning_content=None,
            tool_calls=None,
        )
        create_mock = Mock(
            return_value=SimpleNamespace(
                choices=[SimpleNamespace(message=message)],
                usage=SimpleNamespace(
                    prompt_tokens=3,
                    completion_tokens=2,
                    total_tokens=5,
                    cached_tokens=0,
                ),
            )
        )
        llm_client = SimpleNamespace(
            _provider="deepseek",
            chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock)),
        )

        result = manager.force_structured_response(
            llm_client=llm_client,
            messages=[{"role": "user", "content": "analyze"}],
            model="deepseek-flash",
            temperature=0.2,
            batch_mode=True,
            enable_web_search=True,
            extra_body={"reasoning_effort": "high"},
        )

        assert isinstance(result, BatchAnalysisResult)
        call_kwargs = create_mock.call_args.kwargs
        assert call_kwargs["tools"] == [{"type": "deepseek_web_search"}]
        assert call_kwargs["reasoning_effort"] == "high"
        assert "response_format" not in call_kwargs

    def test_unrecoverable_parse_failure_logs_request_and_raw_response(self, caplog):
        manager = StructuredOutputManager(config={"llm_config": {"enable_debug_logging": False}})
        raw_response = json.dumps(
            {
                "results": [
                    {
                        "time": "Mon, 28 Dec 2026 20:24 +0800",
                        "category": "Regulation",
                        "surprise_score": 55,
                        "title": "越南财政部向 SCEX 颁发首张加密资产交易所牌照",
                        "body": "越南财政部向 SCEX 颁发牌照。",
                    }
                ]
            },
            ensure_ascii=False,
        )
        message = SimpleNamespace(
            content=raw_response,
            reasoning_content=None,
            tool_calls=None,
        )
        llm_client = SimpleNamespace(
            _provider="deepseek",
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=Mock(
                        return_value=SimpleNamespace(
                            choices=[SimpleNamespace(message=message)],
                            usage=None,
                        )
                    )
                )
            ),
        )
        messages = [
            {"role": "system", "content": "SYSTEM_PROMPT_MARKER"},
            {"role": "user", "content": "USER_PROMPT_MARKER"},
        ]

        with caplog.at_level("ERROR"):
            with pytest.raises(ValueError, match="无法解析为有效 JSON"):
                manager.force_structured_response(
                    llm_client=llm_client,
                    messages=messages,
                    model="deepseek-flash",
                    temperature=0.2,
                    batch_mode=True,
                    enable_web_search=True,
                )

        error_text = "\n".join(
            record.getMessage() for record in caplog.records if record.levelname == "ERROR"
        )
        assert "发给LLM的原始消息" in error_text
        assert "SYSTEM_PROMPT_MARKER" in error_text
        assert "USER_PROMPT_MARKER" in error_text
        assert "LLM返回的原始消息" in error_text
        assert "越南财政部向 SCEX 颁发首张加密资产交易所牌照" in error_text

    def test_successful_parse_does_not_log_raw_exchange_as_error(self, caplog):
        manager = StructuredOutputManager(config={"llm_config": {"enable_debug_logging": False}})
        payload = {
            "results": [
                {
                    "time": "Wed, 25 Mar 2026 17:36:34 +0800",
                    "category": "BlackSwan",
                    "surprise_score": 78,
                    "title": "标题",
                    "body": "正文",
                    "source": ["https://example.com"],
                }
            ]
        }
        message = SimpleNamespace(
            content=json.dumps(payload, ensure_ascii=False),
            reasoning_content=None,
            tool_calls=None,
        )
        llm_client = SimpleNamespace(
            _provider="deepseek",
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=Mock(
                        return_value=SimpleNamespace(
                            choices=[SimpleNamespace(message=message)],
                            usage=None,
                        )
                    )
                )
            ),
        )

        with caplog.at_level("ERROR"):
            manager.force_structured_response(
                llm_client=llm_client,
                messages=[{"role": "user", "content": "USER_PROMPT_MARKER"}],
                model="deepseek-flash",
                temperature=0.2,
                batch_mode=True,
                enable_web_search=True,
            )

        error_text = "\n".join(
            record.getMessage() for record in caplog.records if record.levelname == "ERROR"
        )
        assert "发给LLM的原始消息" not in error_text
        assert "LLM返回的原始消息" not in error_text


class TestKimiIntegration:
    """测试Kimi模型集成相关功能"""

    def test_force_with_kimi_web_search_multi_round_tool_call_flow(self):
        manager = StructuredOutputManager()

        tool_call = SimpleNamespace(
            id="call_1",
            function=SimpleNamespace(name="$web_search", arguments='{"query":"btc etf latest"}'),
            model_dump=lambda: {
                "id": "call_1",
                "type": "function",
                "function": {"name": "$web_search", "arguments": '{"query":"btc etf latest"}'},
            },
        )

        first_message = SimpleNamespace(
            content="", reasoning_content=None, refusal=None, tool_calls=[tool_call]
        )
        first_response = SimpleNamespace(
            choices=[SimpleNamespace(message=first_message)],
            usage=SimpleNamespace(
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
                input_tokens_details={"cached_tokens": 2},
            ),
        )

        final_payload = {
            "results": [
                {
                    "time": "Wed, 25 Mar 2026 17:36:34 +0800",
                    "category": "BlackSwan",
                    "surprise_score": 78,
                    "title": "标题",
                    "body": "正文",
                    "source": ["https://example.com", "https://example.com/detail"],
                }
            ]
        }
        second_message = SimpleNamespace(
            content=json.dumps(final_payload, ensure_ascii=False),
            reasoning_content=None,
            refusal=None,
            tool_calls=None,
        )
        second_response = SimpleNamespace(
            choices=[SimpleNamespace(message=second_message)],
            usage=SimpleNamespace(
                prompt_tokens=20,
                completion_tokens=10,
                total_tokens=30,
                input_tokens_details={"cached_tokens": 3},
            ),
        )

        create_mock = Mock(side_effect=[first_response, second_response])
        llm_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
        )

        result = manager._force_with_kimi_web_search(
            llm_client=llm_client,
            messages=[{"role": "user", "content": "analyze this"}],
            model="kimi-k2.5",
            temperature=0.1,
            batch_mode=True,
        )

        assert isinstance(result, BatchAnalysisResult)
        assert len(result.results) == 1
        assert result.results[0].category == "BlackSwan"
        assert create_mock.call_count == 2

        second_call_kwargs = create_mock.call_args_list[1].kwargs
        first_call_kwargs = create_mock.call_args_list[0].kwargs
        assert first_call_kwargs["response_format"] == {"type": "json_object"}
        assert first_call_kwargs["extra_body"] == {"thinking": {"type": "high"}}
        assert second_call_kwargs["response_format"] == {"type": "json_object"}
        assert second_call_kwargs["tools"][0]["function"]["name"] == "$web_search"
        assert second_call_kwargs["messages"][-1]["role"] == "tool"
        assert second_call_kwargs["messages"][-1]["content"] == '{"query":"btc etf latest"}'

    def test_force_with_kimi_web_search_refusal_raises_content_filter(self):
        manager = StructuredOutputManager()

        refusal_message = SimpleNamespace(
            content="",
            reasoning_content=None,
            refusal="Request rejected by policy",
            tool_calls=None,
        )
        refusal_response = SimpleNamespace(
            choices=[SimpleNamespace(message=refusal_message)], usage=None
        )
        llm_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=Mock(return_value=refusal_response))
            )
        )

        with pytest.raises(ContentFilterError) as exc_info:
            manager._force_with_kimi_web_search(
                llm_client=llm_client,
                messages=[{"role": "user", "content": "analyze this"}],
                model="kimi-k2.5",
                temperature=0.1,
                batch_mode=True,
            )

        assert exc_info.value.details["model"] == "kimi-k2.5"
        assert exc_info.value.details["source"] == "message.refusal"

    def test_build_kimi_web_search_tools(self):
        manager = StructuredOutputManager()

        tools = manager._build_kimi_web_search_tools()

        assert len(tools) == 1
        assert tools[0]["type"] == "builtin_function"
        assert tools[0]["function"]["name"] == "$web_search"

    def test_is_kimi_policy_refusal(self):
        manager = StructuredOutputManager()

        assert manager._is_kimi_policy_refusal("Request rejected by policy")
        assert manager._is_kimi_policy_refusal("content_filter triggered")
        assert manager._is_kimi_policy_refusal("considered high risk content")
        assert not manager._is_kimi_policy_refusal("temporary network failure")

    def test_raise_kimi_content_filter_error(self):
        manager = StructuredOutputManager()

        with pytest.raises(ContentFilterError) as exc_info:
            manager._raise_kimi_content_filter_error(
                model="kimi-k2.5",
                error_text="Request rejected by policy",
                details={"source": "message.refusal"},
            )

        assert exc_info.value.details["model"] == "kimi-k2.5"
        assert exc_info.value.details["source"] == "message.refusal"
        assert "original_error" in exc_info.value.details

    def test_clean_kimi_thinking(self):
        """测试清理Kimi thinking标签"""
        manager = StructuredOutputManager()

        # 带thinking内容的响应
        text = """
============= Kimi Thinking =============
用户希望我分析一系列新闻和社交媒体消息...
消息1看起来是meme币...
============= End Thinking =============

{
    "time": "2024-01-01 12:00",
    "category": "测试",
    "surprise_score": 50,
    "title": "测试标题",
    "body": "测试内容",
    "source": "https://example.com"
}
"""

        result = manager._clean_kimi_thinking(text)
        assert "============= Kimi Thinking =============" not in result
        assert "============= End Thinking =============" not in result
        assert '"category": "测试"' in result

    def test_clean_kimi_final_thinking(self):
        """测试清理Kimi Final Thinking标签"""
        manager = StructuredOutputManager()

        text = """
============= Kimi Final Thinking =============
我需要输出JSON格式...
============= End Final Thinking =============

{"results": []}
"""

        result = manager._clean_kimi_thinking(text)
        assert "============= Kimi Final Thinking =============" not in result
        assert "============= End Final Thinking =============" not in result
        assert '{"results": []}' in result

    def test_clean_kimi_thinking_empty(self):
        """测试清理空或None输入"""
        manager = StructuredOutputManager()

        assert manager._clean_kimi_thinking("") == ""
        assert manager._clean_kimi_thinking(None) is None

    def test_handle_malformed_response_with_kimi_thinking(self):
        """测试处理包含Kimi thinking的格式错误响应"""
        manager = StructuredOutputManager()

        response = """
============= Kimi Thinking =============
分析这条新闻...
============= End Thinking =============

```json
{
    "time": "2024-01-01 12:00",
    "category": "大户动向",
    "surprise_score": 85,
    "title": "测试标题",
    "body": "测试内容",
    "source": "https://example.com/news"
}
```
"""

        result = manager.handle_malformed_response(response, batch_mode=False)
        assert result is not None
        assert isinstance(result, StructuredAnalysisResult)
        assert result.category == "大户动向"

    def test_handle_malformed_response_with_kimi_batch(self):
        """测试处理包含Kimi thinking的批量格式错误响应"""
        manager = StructuredOutputManager()

        response = """
============= Kimi Thinking =============
批量分析这些新闻...
============= End Thinking =============

```json
{
    "results": [
        {
            "time": "2024-01-01 12:00",
            "category": "大户动向",
            "surprise_score": 85,
            "title": "测试1",
            "body": "内容1",
            "source": "https://example.com/1"
        }
    ]
}
```
"""

        result = manager.handle_malformed_response(response, batch_mode=True)
        assert result is not None
        assert isinstance(result, BatchAnalysisResult)
        assert len(result.results) == 1
        assert result.results[0].category == "大户动向"

    def test_handle_malformed_response_with_kimi_final_thinking_only_batch(self):
        manager = StructuredOutputManager()

        response = """
============= Kimi Final Thinking =============
============= End Final Thinking =============
"""

        result = manager.handle_malformed_response(response, batch_mode=True)
        assert result is not None
        assert isinstance(result, BatchAnalysisResult)
        assert result.results == []

    def test_handle_malformed_response_empty_batch_returns_empty(self):
        manager = StructuredOutputManager()

        result = manager.handle_malformed_response("", batch_mode=True)
        assert result is not None
        assert isinstance(result, BatchAnalysisResult)
        assert result.results == []

    def test_handle_malformed_response_with_prefixed_markdown_array(self):
        manager = StructuredOutputManager()

        response = """基于分析，我筛选出以下重要消息：

```json
[
  {
    "time": "Wed, 25 Mar 2026 17:36:34 +0800",
    "category": "BlackSwan",
    "surprise_score": 78,
    "title": "标题",
    "body": "正文",
    "source": "https://example.com"
  }
]
```
说明文字
"""

        result = manager.handle_malformed_response(response, batch_mode=True)
        assert result is not None
        assert isinstance(result, BatchAnalysisResult)
        assert len(result.results) == 1
        assert result.results[0].category == "BlackSwan"

    def test_extract_json_from_raw_text_with_prefix_suffix(self):
        manager = StructuredOutputManager()

        text = '说明：请看结果\n{"results":[{"time":"Mon, 15 Jan 2024 14:30:00 +0000","category":"Whale","surprise_score":85,"title":"t","body":"b","source":"https://example.com"}]}\n附加说明'
        extracted = manager._extract_json_from_raw_text(text)

        assert extracted is not None
        parsed = json.loads(extracted)
        assert "results" in parsed
        assert len(parsed["results"]) == 1

    def test_handle_malformed_response_prefers_schema_valid_json_candidate(self):
        manager = StructuredOutputManager()

        response = """说明文字 {"note":"not analysis payload"}
{"results":[{"time":"Mon, 15 Jan 2024 14:30:00 +0000","category":"Whale","surprise_score":85,"title":"t","body":"b","source":"https://example.com"}]}
"""

        result = manager.handle_malformed_response(response, batch_mode=True)
        assert result is not None
        assert isinstance(result, BatchAnalysisResult)
        assert len(result.results) == 1
        assert result.results[0].category == "Whale"

    def test_clean_grok_tags_with_empty(self):
        """测试清理Grok标签时处理空输入"""
        manager = StructuredOutputManager()

        assert manager._clean_grok_tags("") == ""
        assert manager._clean_grok_tags(None) is None

    def test_clean_grok_tags_removes_render_tags(self):
        """测试清理Grok render标签"""
        manager = StructuredOutputManager()

        text = """<grok:render reference="123">一些引用内容</grok:render>
{
    "time": "2024-01-01 12:00",
    "category": "测试",
    "surprise_score": 50,
    "title": "测试",
    "body": "测试",
    "body": "测试",
    "source": "https://example.com"
}"""

        result = manager._clean_grok_tags(text)
        assert "<grok:render" not in result
        assert "</grok:render>" not in result
        assert '"category": "测试"' in result


class TestOpenCodeGoIntegration:
    """测试 OpenCode Go 兼容分支"""

    def test_force_structured_response_uses_native_json_for_opencode_go(self):
        manager = StructuredOutputManager(library="instructor")
        llm_client = SimpleNamespace(_provider="opencode-go")

        native_json_result = BatchAnalysisResult(results=[])
        manager._force_with_native_json = Mock(return_value=native_json_result)
        manager._force_with_instructor = Mock()

        result = manager.force_structured_response(
            llm_client=llm_client,
            messages=[{"role": "user", "content": "analyze this"}],
            model="kimi-k2.5",
            batch_mode=True,
            extra_body={"thinking": {"type": "enabled"}},
        )

        assert result is native_json_result
        manager._force_with_native_json.assert_called_once_with(
            llm_client,
            [{"role": "user", "content": "analyze this"}],
            "kimi-k2.5",
            3,
            0.1,
            True,
            enable_web_search=False,
            conversation_id=None,
            extra_body={"thinking": {"type": "enabled"}},
        )
        manager._force_with_instructor.assert_not_called()

    def test_force_with_native_json_passes_extra_body(self):
        manager = StructuredOutputManager()

        payload = {
            "results": [
                {
                    "time": "Wed, 25 Mar 2026 17:36:34 +0800",
                    "category": "BlackSwan",
                    "surprise_score": 78,
                    "title": "标题",
                    "body": "正文",
                    "source": ["https://example.com"],
                }
            ]
        }
        response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False))
                )
            ],
        )
        create_mock = Mock(return_value=response)
        llm_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
        )

        result = manager._force_with_native_json(
            llm_client=llm_client,
            messages=[{"role": "system", "content": "Return JSON"}],
            model="kimi-k2.5",
            max_retries=3,
            temperature=0.1,
            batch_mode=True,
            extra_body={"thinking": {"type": "enabled"}},
        )

        assert isinstance(result, BatchAnalysisResult)
        assert len(result.results) == 1
        create_mock.assert_called_once()
        assert create_mock.call_args.kwargs["extra_body"] == {"thinking": {"type": "enabled"}}


class TestGatedLLMLogging:
    """Tests for gated LLM request/response/error logging (enable_debug_logging)."""

    def test_log_parse_error_raw_response_concise_when_debug_off(self, caplog):
        manager = StructuredOutputManager(config={"enable_debug_logging": False})

        with caplog.at_level("ERROR"):
            manager._log_parse_error_raw_response("bad json here", "ParseTest")

        assert "LLM parse error" in caplog.text
        assert "raw length" in caplog.text
        assert "LLM原始响应开始" not in caplog.text

    def test_log_parse_error_raw_response_full_when_debug_on(self, caplog):
        manager = StructuredOutputManager(config={"llm_config": {"enable_debug_logging": True}})

        with caplog.at_level("ERROR"):
            manager._log_parse_error_raw_response("bad json here", "ParseTest")

        assert "LLM原始响应开始" in caplog.text
        assert "bad json here" in caplog.text
        assert "LLM原始响应结束" in caplog.text

    def test_log_parse_error_raw_response_none_input(self, caplog):
        manager = StructuredOutputManager(config={"llm_config": {"enable_debug_logging": True}})

        with caplog.at_level("ERROR"):
            manager._log_parse_error_raw_response(None, "NoneTest")

        assert "(空)" in caplog.text

    def test_force_with_kimi_web_search_uses_log_llm_error_on_json_decode(self):
        manager = StructuredOutputManager(config={"llm_config": {"enable_debug_logging": False}})

        final_payload = "not valid json {{"
        message = SimpleNamespace(
            content=final_payload,
            reasoning_content=None,
            refusal=None,
            tool_calls=None,
        )
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=message)],
            usage=None,
        )
        llm_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=Mock(return_value=response)))
        )

        with pytest.raises(ValueError, match="无法解析为有效 JSON"):
            manager._force_with_kimi_web_search(
                llm_client=llm_client,
                messages=[{"role": "user", "content": "test"}],
                model="kimi-k2.5",
                temperature=0.1,
                batch_mode=False,
            )

    def test_force_with_native_json_uses_log_llm_error_on_json_decode(self):
        manager = StructuredOutputManager(config={"llm_config": {"enable_debug_logging": False}})

        message = SimpleNamespace(content="not valid json {{")
        response = SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)
        create_mock = Mock(return_value=response)
        llm_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
        )

        with pytest.raises(ValueError, match="无法解析响应为有效的JSON"):
            manager._force_with_native_json(
                llm_client=llm_client,
                messages=[{"role": "user", "content": "test"}],
                model="kimi-k2.5",
                max_retries=1,
                temperature=0.1,
                batch_mode=False,
            )

    def test_force_with_instructor_logs_error_on_exception(self):
        manager = StructuredOutputManager(config={"llm_config": {"enable_debug_logging": False}})
        llm_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=Mock(side_effect=RuntimeError("instructor failure"))
                )
            )
        )
        manager.instructor_client = llm_client

        with pytest.raises(RuntimeError, match="instructor failure"):
            manager._force_with_instructor(
                llm_client=llm_client,
                messages=[{"role": "user", "content": "test"}],
                model="gpt-4",
                max_retries=1,
                temperature=0.1,
                batch_mode=False,
            )


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
