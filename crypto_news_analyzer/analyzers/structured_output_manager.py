"""
结构化输出管理器

使用instructor等工具强制大模型返回结构化数据，确保输出格式的一致性和可解析性。
"""

import json
import logging
from datetime import datetime
from email.utils import format_datetime
from typing import Dict, Any, List, Optional, Sequence, Union
from dataclasses import dataclass
from pathlib import Path
from pydantic import BaseModel, Field, field_validator, model_validator, ValidationError
from pydantic.json_schema import SkipJsonSchema
from enum import Enum

from ..prompt_documents import load_effective_analysis_prompt
from ..utils.llm_logging import (
    is_llm_debug_logging_enabled,
    llm_sdk_debug_logging,
    log_llm_error,
    log_llm_request,
    log_llm_response,
    stringify_request_payload,
    stringify_response_payload,
)
from ..utils.timezone_utils import convert_to_utc8

logger = logging.getLogger(__name__)


def _ignore_historical_score_fields(payload: Dict[str, Any]) -> None:
    """Accept leftover score keys from older model outputs and drop invalid values."""
    payload.pop("weight_score", None)
    if "surprise_score" not in payload:
        return
    score = payload.get("surprise_score")
    if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 100:
        payload["surprise_score"] = None


def normalize_tick_list(value: Any) -> List[str]:
    """把 tick 收成去重后的大写代码列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        items: List[Any] = [value]
    elif isinstance(value, list):
        items = value
    else:
        return []

    normalized: List[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        code = item.strip().upper()
        if code and code not in normalized:
            normalized.append(code)
    return normalized


class StructuredOutputLibrary(Enum):
    """支持的结构化输出库"""

    INSTRUCTOR = "instructor"
    NATIVE_JSON = "native_json"  # 使用原生JSON模式


@dataclass
class ValidationResult:
    """验证结果"""

    errors: List[str]
    warnings: List[str]

    def __post_init__(self):
        if self.errors is None:
            self.errors = []
        if self.warnings is None:
            self.warnings = []


class StructuredAnalysisResult(BaseModel):
    """
    Standard analysis result format.

    Field definitions and business rules are specified in system prompt.
    This model only enforces structure and type constraints.
    """

    model_config = {
        "json_schema_extra": {
            "example": {
                "time": "Mon, 15 Jan 2024 14:30:00 +0000",
                "category": "Whale",
                "title": "某巨鲸地址转移10000 ETH到交易所",
                "body": "该地址在过去24小时内分批转移，目前交易所钱包余额增加显著，可能预示短期抛压",
                "source": [
                    "https://example.com/news/123",
                    "https://example.com/related1",
                ],
                "tick": ["ETH"],
            }
        }
    }

    time: str = Field(..., description="RFC 2822 timestamp")
    category: str = Field(..., description="Event category")
    surprise_score: Optional[int] = Field(
        default=None, description="Ignored historical score field"
    )
    title: str = Field(..., min_length=1, description="Chinese title")
    body: str = Field(..., min_length=1, description="Chinese body content")
    source: List[str] = Field(..., description="Original URLs for this result")
    tick: List[str] = Field(
        default_factory=list,
        description="Stock or crypto tickers strongly related to this result",
    )
    source_item_ids: SkipJsonSchema[List[str]] = Field(
        default_factory=list,
        exclude=True,
        description="Internal ContentItem IDs resolved from the current batch",
    )
    invalid_sources: SkipJsonSchema[List[Any]] = Field(
        default_factory=list,
        exclude=True,
        description="Internal unresolved source refs from the current batch",
    )

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_summary_payload(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data

        normalized = dict(data)
        _ignore_historical_score_fields(normalized)
        summary = normalized.get("summary")
        if isinstance(summary, str):
            summary = summary.strip()

        if summary:
            if not str(normalized.get("title", "")).strip():
                normalized["title"] = summary
            if not str(normalized.get("body", "")).strip():
                normalized["body"] = summary

        source = normalized.get("source")
        related = normalized.pop("related_sources", None)
        urls: List[Any] = []
        if isinstance(source, list):
            urls.extend(source)
        elif source is not None:
            urls.append(source)
        if isinstance(related, list):
            urls.extend(related)
        elif isinstance(related, str) and related.strip():
            urls.append(related)
        if urls:
            normalized["source"] = urls

        return normalized

    @field_validator("time")
    @classmethod
    def validate_time(cls, v: str) -> str:
        """验证时间格式"""
        if not v or not v.strip():
            raise ValueError("时间不能为空")
        return v.strip()

    @field_validator("category")
    @classmethod
    def validate_category(cls, v: str) -> str:
        """验证分类不为空"""
        if not v or not v.strip():
            raise ValueError("分类不能为空")
        return v.strip()

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: str) -> str:
        """验证标题不为空"""
        if not v or not v.strip():
            raise ValueError("标题不能为空")
        return v.strip()

    @field_validator("body")
    @classmethod
    def validate_body(cls, v: str) -> str:
        """验证正文不为空"""
        if not v or not v.strip():
            raise ValueError("正文不能为空")
        return v.strip()

    @field_validator("source")
    @classmethod
    def validate_source(cls, value: List[str]) -> List[str]:
        """验证来源 URL 列表。"""
        if not value:
            raise ValueError("来源URL不能为空")

        validated: List[str] = []
        for url in value:
            if not isinstance(url, str) or not url.strip():
                raise ValueError("来源必须是有效的URL")
            url = url.strip()
            if not (url.startswith("http://") or url.startswith("https://")):
                raise ValueError(f"来源必须是有效的URL: {url}")
            if url not in validated:
                validated.append(url)
        return validated

    @field_validator("tick", mode="before")
    @classmethod
    def validate_tick(cls, value: Any) -> List[str]:
        """验证并规范化关联代码。"""
        return normalize_tick_list(value)

    @property
    def summary(self) -> str:
        return self.body


class BatchAnalysisResult(BaseModel):
    """Batch analysis result container"""

    results: List[StructuredAnalysisResult] = Field(
        default_factory=list,
        description="Analysis results list, can be empty if all content filtered",
    )

    @field_validator("results")
    @classmethod
    def validate_results(cls, v: List[StructuredAnalysisResult]) -> List[StructuredAnalysisResult]:
        """验证结果列表"""
        if v is None:
            return []
        return v


def coerce_source_ref(value: Any) -> Union[int, str]:
    """把模型输出的来源收成消息编号，或保留原文字符串供后续精确匹配。"""
    if isinstance(value, bool) or value is None:
        raise ValueError("来源编号无效")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
        if stripped:
            return stripped
    raise ValueError("来源编号必须是消息编号或 URL")


def coerce_source_list(value: Any) -> List[Union[int, str]]:
    """把 source 收成消息编号列表。单个编号也会包成一项。"""
    if isinstance(value, list):
        items = value
    elif isinstance(value, (int, str)) and not isinstance(value, bool):
        items = [value]
    else:
        raise ValueError("source必须是消息编号列表")

    coerced: List[Union[int, str]] = []
    for item in items:
        try:
            coerced.append(coerce_source_ref(item))
        except ValueError:
            continue
    return coerced


class MessageSourceList:
    """模型输出的 source。JSON Schema 是整数编号数组。"""

    @classmethod
    def __get_pydantic_core_schema__(cls, source_type: Any, handler: Any) -> Any:
        from pydantic_core import core_schema

        item_schema = core_schema.union_schema([core_schema.int_schema(), core_schema.str_schema()])
        return core_schema.no_info_before_validator_function(
            coerce_source_list,
            core_schema.list_schema(item_schema),
        )

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: Any, handler: Any) -> Dict[str, Any]:
        return {
            "type": "array",
            "minItems": 1,
            "items": {"type": "integer", "minimum": 1},
            "description": "1-based message numbers for this result",
        }


class IndexedAnalysisResult(BaseModel):
    """批量分析时模型返回的结果。source 是消息编号列表，还不是 URL。"""

    time: Optional[str] = Field(
        default=None,
        description="Filled from the earliest source publish time after resolution",
    )
    category: str = Field(..., description="Event category")
    surprise_score: Optional[int] = Field(
        default=None, description="Ignored historical score field"
    )
    title: str = Field(..., min_length=1, description="Chinese title")
    body: str = Field(..., min_length=1, description="Chinese body content")
    source: MessageSourceList = Field(..., description="Message numbers for this result")
    tick: List[str] = Field(
        default_factory=list,
        description="Stock or crypto tickers strongly related to this result",
    )

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_summary_payload(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data

        normalized = dict(data)
        _ignore_historical_score_fields(normalized)
        summary = normalized.get("summary")
        if isinstance(summary, str):
            summary = summary.strip()

        if summary:
            if not str(normalized.get("title", "")).strip():
                normalized["title"] = summary
            if not str(normalized.get("body", "")).strip():
                normalized["body"] = summary

        source = normalized.get("source")
        related = normalized.pop("related_sources", None)
        refs: List[Any] = []
        if isinstance(source, list):
            refs.extend(source)
        elif source is not None:
            refs.append(source)
        if isinstance(related, list):
            refs.extend(related)
        elif related is not None:
            refs.append(related)
        if refs:
            normalized["source"] = refs

        return normalized

    @field_validator("time")
    @classmethod
    def strip_optional_time(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            return None
        return value.strip()

    @field_validator("category", "title", "body")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("字段不能为空")
        return value.strip()

    @field_validator("tick", mode="before")
    @classmethod
    def validate_tick(cls, value: Any) -> List[str]:
        return normalize_tick_list(value)


class IndexedBatchAnalysisResult(BaseModel):
    """批量分析的模型原始输出。编号还没有回填成 URL。"""

    results: List[IndexedAnalysisResult] = Field(default_factory=list)

    @field_validator("results")
    @classmethod
    def validate_results(
        cls, value: Optional[List[IndexedAnalysisResult]]
    ) -> List[IndexedAnalysisResult]:
        if value is None:
            return []
        return value


def resolve_indexed_analysis_results(
    results: List[Any],
    sources: Sequence[Any],
    invalid_sources: Optional[List[Any]] = None,
) -> List[StructuredAnalysisResult]:
    """按当前批次的消息编号同时回填 ContentItem.id 和原文 URL。"""
    batch_items = _normalize_batch_sources(sources)
    item_by_number = {item["index"]: item for item in batch_items if item["url"]}
    items_by_url: Dict[str, List[Dict[str, Any]]] = {}
    for item in batch_items:
        url = item["url"]
        if url:
            items_by_url.setdefault(url, []).append(item)
    resolved: List[StructuredAnalysisResult] = []

    for result in results:
        resolved_urls: List[str] = []
        resolved_ids: List[str] = []
        resolved_times: List[datetime] = []
        result_invalid: List[Any] = []
        for ref in _collect_source_refs(result):
            matches = _resolve_source_ref_items(ref, item_by_number, items_by_url)
            if not matches:
                result_invalid.append(ref)
                if invalid_sources is not None:
                    invalid_sources.append(ref)
                continue
            for match in matches:
                url = match["url"]
                item_id = match["id"]
                publish_time = match.get("publish_time")
                if url and url not in resolved_urls:
                    resolved_urls.append(url)
                if item_id and item_id not in resolved_ids:
                    resolved_ids.append(item_id)
                if isinstance(publish_time, datetime):
                    resolved_times.append(publish_time)

        if not resolved_urls:
            logger.warning(
                "丢弃无法回填来源的分析结果: source=%s title=%s",
                result.source,
                result.title,
            )
            continue

        resolved_time = _format_earliest_publish_time(resolved_times) or getattr(
            result, "time", None
        )
        if not resolved_time:
            logger.warning(
                "丢弃无法回填报道时间的分析结果: source=%s title=%s",
                result.source,
                result.title,
            )
            continue

        resolved.append(
            StructuredAnalysisResult(
                time=resolved_time,
                category=result.category,
                surprise_score=result.surprise_score,
                title=result.title,
                body=result.body,
                source=resolved_urls,
                tick=normalize_tick_list(getattr(result, "tick", [])),
                source_item_ids=resolved_ids,
                invalid_sources=result_invalid,
            )
        )

    return resolved


def _collect_source_refs(result: Any) -> List[Any]:
    source = getattr(result, "source", None)
    refs: List[Any] = []
    if isinstance(source, list):
        refs.extend(source)
    elif source is not None:
        refs.append(source)

    return refs


def _normalize_batch_sources(sources: Sequence[Any]) -> List[Dict[str, Any]]:
    """Normalize URL strings or ContentItem-like objects into batch index records."""
    batch_items: List[Dict[str, Any]] = []
    for index, source in enumerate(sources, start=1):
        if isinstance(source, str):
            url = source.strip()
            batch_items.append(
                {"index": index, "id": None, "url": url or None, "publish_time": None}
            )
            continue
        raw_url = getattr(source, "url", None)
        item_id = getattr(source, "id", None)
        publish_time = getattr(source, "publish_time", None)
        batch_items.append(
            {
                "index": index,
                "id": item_id if isinstance(item_id, str) and item_id else None,
                "url": raw_url.strip() if isinstance(raw_url, str) and raw_url.strip() else None,
                "publish_time": publish_time if isinstance(publish_time, datetime) else None,
            }
        )
    return batch_items


def _format_earliest_publish_time(publish_times: Sequence[datetime]) -> Optional[str]:
    """把来源发布时间收成与提示词一致的东八区 RFC 2822 字符串。"""
    if not publish_times:
        return None
    earliest = min(convert_to_utc8(value) for value in publish_times)
    return format_datetime(earliest)


def _resolve_source_ref_items(
    ref: Any,
    item_by_number: Dict[int, Dict[str, Any]],
    items_by_url: Dict[str, List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    if isinstance(ref, str) and ref.isdigit():
        ref = int(ref)
    if isinstance(ref, int) and not isinstance(ref, bool):
        match = item_by_number.get(ref)
        return [match] if match is not None else []
    if isinstance(ref, str):
        return list(items_by_url.get(ref, []))
    return []


def _value_is_source_index(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, str) and value.strip().isdigit()


def _payload_uses_source_indexes(payload: Dict[str, Any]) -> bool:
    for item in payload.get("results") or []:
        if not isinstance(item, dict):
            continue
        if _contains_source_index(item.get("source")) or _contains_source_index(
            item.get("related_sources")
        ):
            return True
    return False


def _contains_source_index(value: Any) -> bool:
    if isinstance(value, list):
        return any(_value_is_source_index(item) for item in value)
    return _value_is_source_index(value)


AnalysisModelResponse = Union[
    StructuredAnalysisResult,
    BatchAnalysisResult,
    IndexedBatchAnalysisResult,
]


class StructuredOutputManager:
    """
    结构化输出管理器

    负责强制大模型返回标准JSON格式，实现输出格式验证和错误恢复机制。
    支持多种结构化输出库的集成（instructor等）。
    """

    def __init__(self, library: str = "instructor", config: Optional[Dict[str, Any]] = None):
        """
        初始化结构化输出管理器

        Args:
            library: 使用的结构化输出库名称，默认为"instructor"
            config: 配置字典，用于读取调试日志等设置
        """
        self.library = self._validate_library(library)
        self.output_schema = self._build_output_schema()
        self.instructor_client = None
        self.config = config or {}

        logger.info(f"初始化结构化输出管理器，使用库: {self.library.value}")

    def _validate_library(self, library: str) -> StructuredOutputLibrary:
        """验证并返回支持的库"""
        try:
            return StructuredOutputLibrary(library.lower())
        except ValueError:
            logger.warning(f"不支持的库 '{library}'，使用默认库 'instructor'")
            return StructuredOutputLibrary.INSTRUCTOR

    def _build_output_schema(self) -> Dict[str, Any]:
        """构建输出数据结构的JSON Schema"""
        return StructuredAnalysisResult.model_json_schema()

    def setup_output_schema(self, schema: Optional[Dict[str, Any]] = None) -> None:
        """
        设置输出数据结构的schema

        Args:
            schema: 自定义的JSON Schema，如果为None则使用默认schema
        """
        if schema is not None:
            self.output_schema = schema
            logger.info("已设置自定义输出schema")
        else:
            self.output_schema = self._build_output_schema()
            logger.info("使用默认输出schema")

    def setup_instructor_client(self, llm_client: Any) -> Any:
        """
        设置instructor客户端

        Args:
            llm_client: LLM客户端（如OpenAI客户端）

        Returns:
            配置好的instructor客户端
        """
        if self.library != StructuredOutputLibrary.INSTRUCTOR:
            logger.warning(f"当前使用的库是 {self.library.value}，不需要instructor客户端")
            return llm_client

        try:
            import instructor

            # 检测客户端类型并使用相应的patch方法
            client_type = type(llm_client).__name__

            if "OpenAI" in client_type:
                self.instructor_client = instructor.from_openai(llm_client)
                logger.info("已配置OpenAI instructor客户端")
            elif "Anthropic" in client_type:
                self.instructor_client = instructor.from_anthropic(llm_client)
                logger.info("已配置Anthropic instructor客户端")
            else:
                # 尝试通用patch
                self.instructor_client = instructor.patch(llm_client)
                logger.info(f"已配置通用instructor客户端 ({client_type})")

            return self.instructor_client

        except ImportError:
            logger.error("未安装instructor库，请运行: pip3 install instructor")
            raise
        except Exception as e:
            logger.error(f"配置instructor客户端失败: {e}")
            raise

    def force_structured_response(
        self,
        llm_client: Any,
        messages: List[Dict[str, str]],
        model: str = "gpt-4",
        max_retries: int = 3,
        temperature: float = 0.1,
        batch_mode: bool = False,
        enable_web_search: bool = False,
        conversation_id: Optional[str] = None,
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> AnalysisModelResponse:
        """
        强制大模型返回结构化响应

        Args:
            llm_client: LLM客户端
            messages: 消息列表
            model: 模型名称
            max_retries: 最大重试次数
            temperature: 温度参数
            batch_mode: 是否批量模式（返回列表）
            enable_web_search: 是否启用web_search工具（仅Grok支持）
            conversation_id: 会话ID（用于提高缓存命中率）
            extra_body: 额外的请求体参数（如thinking_level配置）

        Returns:
            结构化的分析结果

        Raises:
            ValidationError: 验证失败
            Exception: 其他错误
        """
        provider = getattr(llm_client, "_provider", "")

        # 如果启用web_search，根据provider类型选择不同的实现方式
        if enable_web_search:
            if provider == "kimi":
                return self._force_with_kimi_web_search(
                    llm_client,
                    messages,
                    model,
                    temperature,
                    batch_mode,
                    conversation_id,
                    extra_body=extra_body,
                )
            if provider == "deepseek":
                return self._force_with_deepseek_web_search(
                    llm_client,
                    messages,
                    model,
                    temperature,
                    batch_mode,
                    conversation_id,
                    extra_body=extra_body,
                )
            return self._force_with_web_search(
                llm_client,
                messages,
                model,
                temperature,
                batch_mode,
                conversation_id,
                extra_body=extra_body,
            )

        if provider == "opencode-go":
            logger.info("检测到 opencode-go，跳过 instructor，改用原生 JSON 结构化输出")
            return self._force_with_native_json(
                llm_client,
                messages,
                model,
                max_retries,
                temperature,
                batch_mode,
                enable_web_search=False,
                conversation_id=conversation_id,
                extra_body=extra_body,
            )

        # 正常的结构化输出流程
        if self.library == StructuredOutputLibrary.INSTRUCTOR:
            return self._force_with_instructor(
                llm_client,
                messages,
                model,
                max_retries,
                temperature,
                batch_mode,
                enable_web_search=False,
                conversation_id=conversation_id,
            )
        else:
            return self._force_with_native_json(
                llm_client,
                messages,
                model,
                max_retries,
                temperature,
                batch_mode,
                enable_web_search=False,
                conversation_id=conversation_id,
                extra_body=extra_body,
            )

    def _force_with_web_search(
        self,
        llm_client: Any,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float,
        batch_mode: bool,
        conversation_id: Optional[str] = None,
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> AnalysisModelResponse:
        """
        使用web_search工具时的特殊处理

        使用OpenAI client.responses.parse() API
        参考：https://docs.x.ai/developers/model-capabilities/text/structured-outputs
        """
        try:
            logger.info("启用web_search和x_search工具，使用responses.parse() API")

            # 批量分析让模型输出消息编号；单条分析没有「消息 N」编号，仍输出 URL
            response_model = IndexedBatchAnalysisResult if batch_mode else StructuredAnalysisResult

            # 将messages转换为单个input字符串
            # responses.parse API使用input参数而不是messages
            input_text = "\n\n".join([f"{msg['role']}: {msg['content']}" for msg in messages])

            # 构建调用参数
            parse_params = {
                "model": model,
                "input": input_text,
                "tools": [
                    {"type": "web_search", "enable_image_understanding": True},
                    {"type": "x_search", "enable_image_understanding": True},
                ],
                "text_format": response_model,
                "temperature": temperature,
            }
            if extra_body and extra_body.get("reasoning"):
                parse_params["reasoning"] = extra_body["reasoning"]

            debug_enabled = is_llm_debug_logging_enabled(self.config, default=False)
            log_llm_request(
                logger,
                "Structured output web_search LLM request",
                parse_params,
                enabled=debug_enabled,
            )
            logger.info(f"调用responses.parse API，model={model}, tools=[web_search, x_search]")

            # 使用 SDK DEBUG 上下文管理器替换原来的手动 logger 调整
            with llm_sdk_debug_logging(self.config):
                # 使用responses.parse API
                response = llm_client.responses.parse(**parse_params)

            # 获取解析后的结果
            result = response.output_parsed

            # 清理结果中的 Grok 标签
            result = self._clean_result_grok_tags(result)

            log_llm_response(
                logger,
                "Structured output web_search LLM response",
                {"response": response, "result": result},
                enabled=debug_enabled,
            )
            logger.info(f"成功获取web_search结构化响应 (batch_mode={batch_mode})")
            logger.info(f"响应类型: {type(result)}")

            return result

        except AttributeError as e:
            logger.error(f"OpenAI客户端不支持responses.parse API: {e}")
            logger.error("请确保使用的是支持xAI扩展的OpenAI客户端版本")
            log_llm_error(
                logger,
                "Structured output web_search unsupported client error",
                e,
                enabled=is_llm_debug_logging_enabled(self.config, default=False),
            )
            raise
        except Exception as e:
            log_llm_error(
                logger,
                "Structured output web_search LLM error",
                e,
                enabled=is_llm_debug_logging_enabled(self.config, default=False),
            )

            # 尝试获取原始响应内容用于调试（门控完整内容）
            try:
                response_for_recovery = locals().get("response")
                if response_for_recovery is not None:
                    if is_llm_debug_logging_enabled(self.config, default=False):
                        logger.debug("响应对象类型: %s", type(response_for_recovery))
                        logger.debug("响应对象属性: %s", dir(response_for_recovery))
                        if hasattr(response_for_recovery, "output"):
                            logger.debug("原始output: %s", response_for_recovery.output)
                        if hasattr(response_for_recovery, "output_parsed"):
                            logger.debug("output_parsed: %s", response_for_recovery.output_parsed)
                        if hasattr(response_for_recovery, "text"):
                            logger.debug("text: %s", response_for_recovery.text)

                    # 尝试手动解析JSON
                    raw_output = getattr(response_for_recovery, "output", None) or getattr(
                        response_for_recovery, "text", None
                    )
                    if raw_output:
                        logger.info("尝试手动修复JSON...")
                        fixed_result = self.handle_malformed_response(raw_output, batch_mode)
                        if fixed_result:
                            logger.info("成功修复JSON响应")
                            return fixed_result
            except Exception as debug_error:
                log_llm_error(
                    logger,
                    "调试信息提取失败",
                    debug_error,
                    enabled=is_llm_debug_logging_enabled(self.config, default=False),
                )

            raw_output = None
            response_for_recovery = locals().get("response")
            if response_for_recovery is not None:
                raw_output = getattr(response_for_recovery, "output", None) or getattr(
                    response_for_recovery, "text", None
                )
            self._log_failed_llm_exchange("Grok web_search", messages, raw_output or str(e))
            raise

    def _force_with_deepseek_web_search(
        self,
        llm_client: Any,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float,
        batch_mode: bool,
        conversation_id: Optional[str] = None,
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> AnalysisModelResponse:
        """DeepSeek 服务端网页搜索。搜索在服务端执行，客户端不回传工具结果。"""

        import json

        call_params: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": [{"type": "deepseek_web_search"}],
            "temperature": temperature,
            "reasoning_effort": (extra_body or {}).get("reasoning_effort", "high"),
        }
        debug_enabled = is_llm_debug_logging_enabled(self.config, default=False)
        log_llm_request(
            logger,
            "DeepSeek web_search LLM request",
            call_params,
            enabled=debug_enabled,
        )
        response = llm_client.chat.completions.create(**call_params)
        log_llm_response(
            logger,
            "DeepSeek web_search LLM response",
            response,
            enabled=debug_enabled,
        )

        message = response.choices[0].message
        content = (
            getattr(message, "content", None) or getattr(message, "reasoning_content", None) or ""
        )
        if not content:
            if batch_mode:
                return BatchAnalysisResult(results=[])
            raise ValueError("DeepSeek 返回的响应内容为空")

        for candidate in self._extract_json_candidates_from_raw_text(content) + [content]:
            try:
                parsed_data = json.loads(candidate)
                if batch_mode:
                    return self._parse_batch_payload(parsed_data)
                return StructuredAnalysisResult(**parsed_data)
            except (json.JSONDecodeError, ValidationError, ValueError):
                continue

        fixed_result = self.handle_malformed_response(content, batch_mode)
        if fixed_result:
            return fixed_result
        self._log_failed_llm_exchange("DeepSeek web_search", messages, content)
        raise ValueError("DeepSeek 响应无法解析为有效 JSON")

    def _force_with_kimi_web_search(
        self,
        llm_client: Any,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float,
        batch_mode: bool,
        conversation_id: Optional[str] = None,
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> AnalysisModelResponse:
        """
        使用 Kimi 的 web_search 工具

        Kimi 使用 OpenAI 兼容的 tool use 接口，并通过 response_format
        启用 JSON mode，以提高最终结构化输出的可解析性。
        官方文档：
        https://platform.moonshot.ai/docs/guide/use-web-search#web_search-declaration
        """
        import json

        try:
            logger.info("启用 Kimi web_search 工具，使用标准 function calling")

            # Kimi 内置 web_search 需要使用 builtin_function 声明，不需要传参数 schema
            # 官方说明见：
            # https://platform.moonshot.ai/docs/guide/use-web-search#web_search-declaration
            tools = self._build_kimi_web_search_tools()
            request_extra_body = extra_body or {"thinking": {"type": "high"}}

            # 构建调用参数。response_format 使用 Moonshot JSON Mode。
            call_params = {
                "model": model,
                "messages": messages,
                "tools": tools,
                "temperature": temperature,
                "response_format": {"type": "json_object"},
                "extra_body": request_extra_body,
            }

            debug_enabled = is_llm_debug_logging_enabled(self.config, default=False)
            log_llm_request(
                logger,
                "Kimi web_search LLM request",
                call_params,
                enabled=debug_enabled,
            )
            logger.info(f"调用 Kimi chat.completions.create，model={model}, tools=[web_search]")

            response = llm_client.chat.completions.create(**call_params)
            log_llm_response(
                logger,
                "Kimi web_search initial LLM response",
                response,
                enabled=debug_enabled,
            )

            extended_messages: List[Dict[str, Any]] = list(messages)
            current_response = response
            final_message = None
            final_reasoning = None
            max_tool_rounds = 3

            reasoning_content = None
            for round_index in range(max_tool_rounds):
                message = current_response.choices[0].message

                refusal_text = getattr(message, "refusal", None)
                if refusal_text:
                    self._raise_kimi_content_filter_error(
                        model=model,
                        error_text=str(refusal_text),
                        details={
                            "source": "message.refusal",
                            "round": round_index + 1,
                        },
                    )

                reasoning_content = getattr(message, "reasoning_content", None)
                if reasoning_content:
                    preview = reasoning_content[:500]
                    logger.info("============= Kimi Thinking =============")
                    logger.info(preview + "..." if len(reasoning_content) > 500 else preview)
                    logger.info("============= End Thinking =============")

                tool_calls = getattr(message, "tool_calls", None)
                if tool_calls:
                    logger.info(f"Kimi 决定使用 web_search 工具，调用次数: {len(tool_calls)}")

                    assistant_msg = {
                        "role": "assistant",
                        "content": message.content or "",
                        "tool_calls": [tc.model_dump() for tc in tool_calls],
                        "reasoning_content": reasoning_content or "",
                    }
                    extended_messages.append(assistant_msg)

                    for tool_call in tool_calls:
                        function_obj = getattr(tool_call, "function", None)
                        arguments = getattr(function_obj, "arguments", "")
                        tool_name = getattr(function_obj, "name", "$web_search")

                        if not isinstance(arguments, str):
                            arguments = json.dumps(arguments, ensure_ascii=False)

                        extended_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tool_call.id,
                                "name": tool_name,
                                "content": arguments,
                            }
                        )

                    tool_round_params = {
                        "model": model,
                        "messages": extended_messages,
                        "tools": tools,
                        "temperature": temperature,
                        "response_format": {"type": "json_object"},
                        "extra_body": request_extra_body,
                    }
                    log_llm_request(
                        logger,
                        "Kimi web_search tool-round LLM request",
                        tool_round_params,
                        enabled=debug_enabled,
                    )
                    current_response = llm_client.chat.completions.create(**tool_round_params)
                    log_llm_response(
                        logger,
                        "Kimi web_search tool-round LLM response",
                        current_response,
                        enabled=debug_enabled,
                    )
                    continue

                final_message = message
                final_reasoning = reasoning_content
                break

            if final_message is None:
                final_message = current_response.choices[0].message
                final_reasoning = getattr(final_message, "reasoning_content", None)

            content = final_message.content or ""

            if not content and final_reasoning:
                logger.warning("Kimi content 为空，尝试从 reasoning_content 中提取 JSON")
                content = final_reasoning

            parse_candidates: List[str] = []

            def add_candidate(text: Optional[str]) -> None:
                if text and text.strip() and text not in parse_candidates:
                    parse_candidates.append(text)

            add_candidate(content)
            add_candidate(final_reasoning)
            add_candidate(reasoning_content)

            parse_message = (
                final_message if final_message is not None else current_response.choices[0].message
            )
            tool_calls = getattr(parse_message, "tool_calls", None)
            if tool_calls:
                for tool_call in tool_calls:
                    function_obj = getattr(tool_call, "function", None)
                    arguments = getattr(function_obj, "arguments", None)
                    add_candidate(arguments)

            if not parse_candidates:
                logger.warning("Kimi 未返回可解析内容")
                if batch_mode:
                    return BatchAnalysisResult(results=[])
                self._log_failed_llm_exchange("Kimi web_search", messages, content)
                raise ValueError("Kimi 返回的响应内容为空")

            for index, candidate in enumerate(parse_candidates, start=1):
                parse_inputs = self._extract_json_candidates_from_raw_text(candidate)
                parse_inputs.append(candidate)
                dedup_parse_inputs: List[str] = []
                for parse_input in parse_inputs:
                    if parse_input and parse_input not in dedup_parse_inputs:
                        dedup_parse_inputs.append(parse_input)

                for parse_input in dedup_parse_inputs:
                    try:
                        parsed_data = json.loads(parse_input)

                        result: AnalysisModelResponse
                        if batch_mode:
                            result = self._parse_batch_payload(parsed_data)
                        else:
                            result = StructuredAnalysisResult(**parsed_data)
                        logger.info(
                            f"成功获取 Kimi web_search 结构化响应 (batch_mode={batch_mode})"
                        )
                        log_llm_response(
                            logger,
                            "Kimi web_search parsed result",
                            result,
                            enabled=debug_enabled,
                        )
                        return result
                    except json.JSONDecodeError as e:
                        logger.warning(f"Kimi 响应不是有效 JSON，尝试修复: {e}")
                        log_llm_error(
                            logger,
                            f"Kimi parse candidate #{index} decode error",
                            e,
                            enabled=debug_enabled,
                        )
                        fixed_result = self.handle_malformed_response(candidate, batch_mode)
                        if fixed_result:
                            return fixed_result
                        break
                    except (ValidationError, ValueError):
                        continue

            raw_response = "\n\n".join(parse_candidates) if parse_candidates else content
            self._log_failed_llm_exchange("Kimi web_search", messages, raw_response)
            if batch_mode:
                logger.error("Kimi 响应无法恢复，批量模式抛出解析失败异常")
                raise ValueError("Kimi 响应无法解析为有效 JSON")

            raise ValueError("Kimi 响应无法解析为有效 JSON")

        except Exception as e:
            from ..utils.errors import ContentFilterError

            if isinstance(e, ContentFilterError):
                raise

            error_msg = str(e)
            if self._is_kimi_policy_refusal(error_msg):
                log_llm_error(
                    logger,
                    "Kimi 内容过滤或策略拒答触发",
                    e,
                    enabled=is_llm_debug_logging_enabled(self.config, default=False),
                )
                self._raise_kimi_content_filter_error(model=model, error_text=error_msg)
            log_llm_error(
                logger,
                "使用 Kimi web_search 失败",
                e,
                enabled=is_llm_debug_logging_enabled(self.config, default=False),
            )
            raise

    def _build_kimi_web_search_tools(self) -> List[Dict[str, Any]]:
        """
        构建 Kimi 内置 web_search 工具声明。

        参考官方文档：
        https://platform.moonshot.ai/docs/guide/use-web-search#web_search-declaration

        Returns:
            Kimi tool declaration list
        """
        return [
            {
                "type": "builtin_function",
                "function": {
                    "name": "$web_search",
                },
            }
        ]

    def _is_kimi_policy_refusal(self, error_text: Optional[str]) -> bool:
        """
        判断是否属于 Kimi 的内容过滤或策略拒答。

        Args:
            error_text: 错误文本

        Returns:
            是否属于拒答类错误
        """
        if not error_text:
            return False

        normalized = error_text.lower()
        refusal_markers = [
            "content_filter",
            "high risk",
            "considered high risk",
            "policy",
            "refusal",
            "refused",
            "rejected",
            "unsafe",
            "safety",
        ]
        return any(marker in normalized for marker in refusal_markers)

    def _raise_kimi_content_filter_error(
        self, model: str, error_text: str, details: Optional[Dict[str, Any]] = None
    ) -> None:
        """
        统一抛出 Kimi 内容过滤异常，方便上层做模型切换。

        Args:
            model: 模型名称
            error_text: 原始错误文本
            details: 额外细节
        """
        from ..utils.errors import ContentFilterError

        payload = {"original_error": error_text}
        if details:
            payload.update(details)

        raise ContentFilterError(
            message=f"Kimi API 内容过滤或策略拒答触发: {error_text}", model=model, details=payload
        )

    def _force_with_instructor(
        self,
        llm_client: Any,
        messages: List[Dict[str, str]],
        model: str,
        max_retries: int,
        temperature: float,
        batch_mode: bool,
        enable_web_search: bool = False,
        conversation_id: Optional[str] = None,
    ) -> AnalysisModelResponse:
        """使用instructor库强制结构化输出"""
        try:
            # 如果还没有设置instructor客户端，现在设置
            if self.instructor_client is None:
                self.instructor_client = self.setup_instructor_client(llm_client)

            # 批量分析的 schema 要求输出消息编号
            response_model = IndexedBatchAnalysisResult if batch_mode else StructuredAnalysisResult

            # 构建调用参数
            call_params = {
                "model": model,
                "messages": messages,
                "response_model": response_model,
                "max_retries": max_retries,
                "temperature": temperature,
            }

            debug_enabled = is_llm_debug_logging_enabled(self.config, default=False)
            log_llm_request(
                logger,
                "Instructor structured output LLM request",
                call_params,
                enabled=debug_enabled,
            )

            create_params: Dict[str, Any] = dict(call_params)

            # 使用 SDK DEBUG 上下文管理器包裹 instructor 调用
            with llm_sdk_debug_logging(self.config):
                create_completion = getattr(self.instructor_client.chat.completions, "create")
                result = create_completion(**create_params)

            log_llm_response(
                logger,
                "Instructor structured output LLM response",
                result,
                enabled=debug_enabled,
            )
            logger.info(f"成功获取结构化响应 (batch_mode={batch_mode})")
            return result

        except ValidationError as e:
            log_llm_error(
                logger,
                "结构化输出验证失败",
                e,
                enabled=is_llm_debug_logging_enabled(self.config, default=False),
            )
            raise
        except Exception as e:
            log_llm_error(
                logger,
                "使用instructor强制结构化输出失败",
                e,
                enabled=is_llm_debug_logging_enabled(self.config, default=False),
            )
            raise

    def _force_with_native_json(
        self,
        llm_client: Any,
        messages: List[Dict[str, str]],
        model: str,
        max_retries: int,
        temperature: float,
        batch_mode: bool,
        enable_web_search: bool = False,
        conversation_id: Optional[str] = None,
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> AnalysisModelResponse:
        """使用原生JSON模式强制结构化输出"""
        try:
            # 添加JSON格式要求到系统消息
            json_instruction = self._build_json_instruction(batch_mode)

            # 修改消息以包含JSON格式要求
            modified_messages = self._add_json_instruction_to_messages(messages, json_instruction)

            # 构建调用参数
            call_params = {
                "model": model,
                "messages": modified_messages,
                "temperature": temperature,
                "response_format": {"type": "json_object"},  # OpenAI JSON模式
            }

            if extra_body:
                call_params["extra_body"] = extra_body

            debug_enabled = is_llm_debug_logging_enabled(self.config, default=False)
            log_llm_request(
                logger,
                "Native JSON structured output LLM request",
                call_params,
                enabled=debug_enabled,
            )

            # 调用LLM
            response = llm_client.chat.completions.create(**call_params)

            # 解析响应
            content = response.choices[0].message.content
            parsed_data = json.loads(content)

            # 验证和转换为Pydantic模型
            result: AnalysisModelResponse
            if batch_mode:
                result = self._parse_batch_payload(parsed_data)
            else:
                result = StructuredAnalysisResult(**parsed_data)

            log_llm_response(
                logger,
                "Native JSON structured output LLM response",
                {"response": response, "content": content, "result": result},
                enabled=debug_enabled,
            )
            logger.info(f"成功获取原生JSON结构化响应 (batch_mode={batch_mode})")
            return result

        except json.JSONDecodeError as e:
            log_llm_error(
                logger,
                "JSON解析失败",
                e,
                enabled=is_llm_debug_logging_enabled(self.config, default=False),
            )
            raw_content = locals().get("content", "")
            self._log_parse_error_raw_response(raw_content, "Native JSON mode")
            # 尝试恢复
            try:
                return self._handle_malformed_json(str(raw_content or ""), batch_mode)
            except ValueError:
                self._log_failed_llm_exchange("Native JSON mode", messages, raw_content)
                raise
        except ValidationError as e:
            log_llm_error(
                logger,
                "结构化输出验证失败",
                e,
                enabled=is_llm_debug_logging_enabled(self.config, default=False),
            )
            self._log_failed_llm_exchange(
                "Native JSON mode",
                messages,
                locals().get("content", ""),
            )
            raise
        except Exception as e:
            log_llm_error(
                logger,
                "使用原生JSON模式失败",
                e,
                enabled=is_llm_debug_logging_enabled(self.config, default=False),
            )
            raise

    def _build_json_instruction(self, batch_mode: bool) -> str:
        """
        构建JSON格式指令

        注意：此方法从 prompts/analysis_prompt.md 动态读取 Output Format 部分
        """
        # 读取 analysis_prompt.md 中的 Output Format 部分
        try:
            content = load_effective_analysis_prompt(Path("prompts/analysis_prompt.md"))

            # 提取 Output Format 部分
            import re

            match = re.search(r"# Output Format\s+(.*?)(?=\n#|\Z)", content, re.DOTALL)
            if match:
                output_format_section = match.group(1).strip()

                if batch_mode:
                    return f"""
你必须返回一个JSON对象，格式如下：
{{
    "results": [
        // 这里是分析结果数组，每个元素的格式见下方定义
    ]
}}

注意：
- results可以是空列表[]，表示所有内容被过滤
- 每个结果对象的格式定义如下：

{output_format_section}
"""
                else:
                    return f"""
{output_format_section}
"""
        except Exception as e:
            logger.warning(f"无法从 analysis_prompt.md 读取 Output Format: {e}，使用默认格式")

        # 如果读取失败，使用默认格式
        if batch_mode:
            return """
你必须返回一个JSON对象，格式如下：
{
    "results": [
        {
            "category": "根据上文[Category Definitions]分类，如：Stock、Whale、TraderView、MacroLiquidity、BlackSwan",
            "title": "标题",
            "body": "正文",
            "source": [1],
            "tick": ["NVDA", "BTC"]
        }
    ]
}

注意：results可以是空列表[]
"""
        else:
            return """
你必须返回一个JSON对象，格式如下：
{
    "category": "根据上文[Category Definitions]分类，如：Stock、Whale、TraderView、MacroLiquidity、BlackSwan",
    "title": "标题",
    "body": "正文",
    "source": "原始 URL",
    "tick": ["NVDA", "BTC"]
}
"""

    def _add_json_instruction_to_messages(
        self, messages: List[Dict[str, str]], json_instruction: str
    ) -> List[Dict[str, str]]:
        """将JSON格式指令添加到消息中"""
        modified_messages = messages.copy()

        # 查找系统消息
        system_message_index = None
        for i, msg in enumerate(modified_messages):
            if msg.get("role") == "system":
                system_message_index = i
                break

        # 添加JSON指令
        if system_message_index is not None:
            # 追加到现有系统消息
            modified_messages[system_message_index]["content"] += f"\n\n{json_instruction}"
        else:
            # 创建新的系统消息
            modified_messages.insert(0, {"role": "system", "content": json_instruction})

        return modified_messages

    def validate_output_structure(self, response: Dict[str, Any]) -> ValidationResult:
        """
        验证输出结构的有效性

        Args:
            response: 待验证的响应字典

        Returns:
            ValidationResult对象，包含验证结果和错误信息
        """
        errors = []
        warnings = []

        # 检查是否是批量结果
        is_batch = "results" in response

        if is_batch:
            # 验证批量结果
            if not isinstance(response.get("results"), list):
                errors.append("results字段必须是列表")
                return ValidationResult(errors=errors, warnings=warnings)

            # 验证每个结果项
            for i, item in enumerate(response["results"]):
                item_errors = self._validate_single_result(item)
                errors.extend([f"结果项{i}: {err}" for err in item_errors])

            # 空列表是有效的（表示所有内容被过滤）
            if len(response["results"]) == 0:
                warnings.append("结果列表为空，所有内容可能被过滤")
        else:
            # 验证单个结果
            errors = self._validate_single_result(response)

        is_valid = len(errors) == 0

        if not errors:
            logger.info("输出结构验证通过")
        else:
            logger.warning(f"输出结构验证失败: {errors}")

        return ValidationResult(errors=errors, warnings=warnings)

    def _validate_single_result(self, result: Dict[str, Any]) -> List[str]:
        """验证单个结果项"""
        result = self._normalize_legacy_result_payload(result)
        errors = []

        if "summary" not in result and "title" not in result and "body" not in result:
            errors.append("缺少必需字段: summary")

        # 检查必需字段
        required_fields = ["time", "category", "title", "body", "source"]
        for field in required_fields:
            if field not in result:
                errors.append(f"缺少必需字段: {field}")

        # 验证字段类型和值
        if "time" in result and not isinstance(result["time"], str):
            errors.append("time字段必须是字符串")

        if "category" in result and not isinstance(result["category"], str):
            errors.append("category字段必须是字符串")

        if "title" in result:
            if not isinstance(result["title"], str):
                errors.append("title字段必须是字符串")
            elif not result["title"].strip():
                errors.append("title不能为空")

        if "body" in result:
            if not isinstance(result["body"], str):
                errors.append("body字段必须是字符串")
            elif not result["body"].strip():
                errors.append("body不能为空")

        if "source" in result:
            source_values = result["source"]
            if isinstance(source_values, str):
                source_values = [source_values]
            if not isinstance(source_values, list) or not source_values:
                errors.append("source必须是有效的URL")
            else:
                for url in source_values:
                    if not isinstance(url, str) or not (
                        url.startswith("http://") or url.startswith("https://")
                    ):
                        errors.append("source必须是有效的URL")
                        break

        if "tick" in result and result["tick"] is not None:
            tick_values = result["tick"]
            if isinstance(tick_values, str):
                tick_values = [tick_values]
            if not isinstance(tick_values, list):
                errors.append("tick必须是字符串列表")
            else:
                for code in tick_values:
                    if not isinstance(code, str):
                        errors.append("tick必须是字符串列表")
                        break

        return errors

    def _normalize_legacy_result_payload(self, result: Any) -> Dict[str, Any]:
        if not isinstance(result, dict):
            return {}

        normalized = dict(result)
        _ignore_historical_score_fields(normalized)
        summary = normalized.get("summary")
        if isinstance(summary, str):
            summary = summary.strip()

        if summary:
            if not str(normalized.get("title", "")).strip():
                normalized["title"] = summary
            if not str(normalized.get("body", "")).strip():
                normalized["body"] = summary

        return normalized

    def handle_malformed_response(
        self, response: str, batch_mode: bool = False
    ) -> Optional[AnalysisModelResponse]:
        """
        处理格式错误的响应，尝试恢复

        Args:
            response: 原始响应字符串
            batch_mode: 是否批量模式

        Returns:
            恢复后的结构化结果，如果无法恢复则返回None
        """
        logger.warning("尝试恢复格式错误的响应")

        if not response:
            if batch_mode:
                return BatchAnalysisResult(results=[])
            return None

        response = response.strip()
        if not response:
            if batch_mode:
                return BatchAnalysisResult(results=[])
            return None

        # 首先清理 Grok 标签
        response = self._clean_grok_tags(response)

        # 清理 Kimi Thinking 标签
        response = self._clean_kimi_thinking(response)

        if not response:
            if batch_mode:
                return BatchAnalysisResult(results=[])
            return None

        try:
            # 尝试从markdown代码块中提取JSON
            json_str = self._extract_json_from_markdown(response)
            if json_str:
                parsed_data = json.loads(json_str)

                # 验证并转换
                if batch_mode:
                    return self._parse_batch_payload(parsed_data)
                else:
                    return StructuredAnalysisResult(**parsed_data)

            for json_str in self._extract_json_candidates_from_raw_text(response):
                try:
                    parsed_data = json.loads(json_str)
                    if batch_mode:
                        return self._parse_batch_payload(parsed_data)
                    return StructuredAnalysisResult(**parsed_data)
                except (json.JSONDecodeError, ValidationError, ValueError):
                    continue

            # 尝试直接解析
            parsed_data = json.loads(response)
            if batch_mode:
                return self._parse_batch_payload(parsed_data)
            else:
                return StructuredAnalysisResult(**parsed_data)

        except json.JSONDecodeError as e:
            logger.warning(f"JSON解析失败: {e}")
            self._log_parse_error_raw_response(response, "Malformed response recovery")

            # 尝试修复截断的JSON字符串
            try:
                fixed_json = self._fix_truncated_json(response, batch_mode)
                if fixed_json:
                    logger.info("成功修复截断的JSON")
                    return fixed_json
            except Exception as fix_error:
                logger.error(f"修复截断JSON失败: {fix_error}")

            return None
        except Exception as e:
            logger.error(f"无法恢复格式错误的响应: {e}")
            return None

    def _stringify_raw_llm_response(self, raw_response: Any) -> str:
        if raw_response is None:
            return "(空)"
        if isinstance(raw_response, str):
            return raw_response if raw_response else "(空)"
        return stringify_response_payload(raw_response)

    def _log_failed_llm_exchange(
        self,
        context: str,
        messages: Any,
        raw_response: Any,
    ) -> None:
        """解析失败时把发给 LLM 的原文和返回原文写入 ERROR，供 console 报错日志检索。"""
        logger.error(f"[{context}] 发给LLM的原始消息开始")
        if messages is None:
            logger.error("(空)")
        else:
            logger.error(stringify_request_payload(messages))
        logger.error(f"[{context}] 发给LLM的原始消息结束")

        response_text = self._stringify_raw_llm_response(raw_response)
        logger.error(f"[{context}] LLM返回的原始消息开始")
        logger.error(response_text)
        logger.error(f"[{context}] LLM返回的原始消息结束")

    def _log_parse_error_raw_response(self, raw_response: Any, context: str) -> None:
        # 始终记录简洁的错误摘要
        if raw_response is None:
            response_text = "(空)"
        elif isinstance(raw_response, str):
            response_text = raw_response
        else:
            response_text = str(raw_response)
        logger.error(f"[{context}] LLM parse error, raw length: {len(response_text)} chars")

        # 仅在 debug logging 启用时输出完整原始响应
        if not is_llm_debug_logging_enabled(self.config, default=False):
            return
        logger.error(f"[{context}] LLM原始响应开始")
        logger.error(response_text if response_text else "(空)")
        logger.error(f"[{context}] LLM原始响应结束")

    def _clean_grok_tags(self, text: str) -> str:
        """清理 Grok 引用标签和其他不兼容的格式

        Args:
            text: 原始文本

        Returns:
            清理后的文本
        """
        if not text:
            return text

        import re

        # 移除 Grok 引用标签 <grok:render>...</grok:render>
        text = re.sub(r"<grok:render[^>]*>.*?</grok:render>", "", text, flags=re.DOTALL)

        # 清理多余的空格
        text = re.sub(r" +", " ", text)

        return text

    def _clean_kimi_thinking(self, text: str) -> str:
        """清理 Kimi Thinking 标签

        Kimi k2.5 模型会返回 thinking 内容，格式为：
        ============= Kimi Thinking =============
        ...思考内容...
        ============= End Thinking =============

        Args:
            text: 原始文本

        Returns:
            清理后的文本（只保留实际JSON内容）
        """
        if not text:
            return text

        import re

        # 移除 Kimi Thinking 区块
        text = re.sub(
            r"============= Kimi Thinking =============.*?============= End Thinking =============",
            "",
            text,
            flags=re.DOTALL,
        )

        # 也尝试匹配可能的变体（Final Thinking）
        text = re.sub(
            r"============= Kimi Final Thinking =============.*?============= End Final Thinking =============",
            "",
            text,
            flags=re.DOTALL,
        )

        # 清理多余的空行
        text = re.sub(r"\n\n+", "\n", text)

        return text.strip()

    def _clean_result_grok_tags(self, result: AnalysisModelResponse) -> AnalysisModelResponse:
        """清理结构化结果中的 Grok 标签

        Args:
            result: 结构化分析结果

        Returns:
            清理后的结果
        """
        if isinstance(result, (BatchAnalysisResult, IndexedBatchAnalysisResult)):
            # 批量模式：清理每个结果项
            for item in result.results:
                item.title = self._clean_grok_tags(item.title)
                item.body = self._clean_grok_tags(item.body)
        elif isinstance(result, StructuredAnalysisResult):
            # 单个结果：直接清理
            result.title = self._clean_grok_tags(result.title)
            result.body = self._clean_grok_tags(result.body)

        return result

    def _fix_truncated_json(
        self, json_str: str, batch_mode: bool = False
    ) -> Optional[AnalysisModelResponse]:
        """
        尝试修复截断的JSON字符串

        Args:
            json_str: 可能被截断的JSON字符串
            batch_mode: 是否批量模式

        Returns:
            修复后的结构化结果，如果无法修复则返回None
        """
        import re

        logger.info("尝试修复截断的JSON字符串...")

        # 1. 尝试补全未闭合的字符串
        # 查找最后一个未闭合的引号
        if json_str.count('"') % 2 != 0:
            logger.info("检测到未闭合的字符串，尝试补全...")
            json_str = json_str + '"'

        # 2. 尝试补全未闭合的数组和对象
        open_braces = json_str.count("{")
        close_braces = json_str.count("}")
        open_brackets = json_str.count("[")
        close_brackets = json_str.count("]")

        # 补全缺失的闭合括号
        if open_brackets > close_brackets:
            logger.info(f"补全 {open_brackets - close_brackets} 个数组闭合括号")
            json_str = json_str + "]" * (open_brackets - close_brackets)

        if open_braces > close_braces:
            logger.info(f"补全 {open_braces - close_braces} 个对象闭合括号")
            json_str = json_str + "}" * (open_braces - close_braces)

        # 3. 移除末尾的逗号（可能导致解析失败）
        json_str = re.sub(r",\s*([}\]])", r"\1", json_str)

        # 4. 尝试解析修复后的JSON
        try:
            parsed_data = json.loads(json_str)

            if batch_mode:
                return self._parse_batch_payload(parsed_data)
            else:
                return StructuredAnalysisResult(**parsed_data)
        except Exception as e:
            logger.error(f"修复后的JSON仍然无法解析: {e}")
            logger.debug(f"修复后的JSON: {json_str[:500]}...")
            return None

    def _handle_malformed_json(self, response: str, batch_mode: bool) -> AnalysisModelResponse:
        """处理格式错误的JSON"""
        result = self.handle_malformed_response(response, batch_mode)
        if result is None:
            raise ValueError(f"无法解析响应为有效的JSON: {response[:200]}...")
        return result

    def _extract_json_from_markdown(self, text: str) -> Optional[str]:
        """从markdown代码块中提取JSON"""
        import re

        # 匹配 ```json ... ``` 或 ``` ... ```
        patterns = [r"```json\s*\n(.*?)\n```", r"```\s*\n(.*?)\n```"]

        for pattern in patterns:
            match = re.search(pattern, text, re.DOTALL)
            if match:
                return match.group(1).strip()

        return None

    def _extract_json_from_raw_text(self, text: Optional[str]) -> Optional[str]:
        candidates = self._extract_json_candidates_from_raw_text(text)
        if not candidates:
            return None
        return candidates[0]

    def _extract_json_candidates_from_raw_text(self, text: Optional[str]) -> List[str]:
        if not text:
            return []

        candidates: List[str] = []
        for index, char in enumerate(text):
            if char not in "[{":
                continue

            segment = self._extract_balanced_json_segment(text[index:].strip())
            if segment and segment not in candidates:
                candidates.append(segment)

        return candidates

    def _extract_balanced_json_segment(self, text: str) -> Optional[str]:
        if not text or text[0] not in "[{":
            return None

        stack: List[str] = []
        in_string = False
        escape_next = False

        for index, char in enumerate(text):
            if in_string:
                if escape_next:
                    escape_next = False
                    continue
                if char == "\\":
                    escape_next = True
                    continue
                if char == '"':
                    in_string = False
                continue

            if char == '"':
                in_string = True
                continue

            if char in "[{":
                stack.append(char)
                continue

            if char in "]}":
                if not stack:
                    return None

                opener = stack.pop()
                if (opener == "{" and char != "}") or (opener == "[" and char != "]"):
                    return None

                if not stack:
                    return text[: index + 1]

        return None

    def _parse_batch_payload(
        self, parsed_data: Any
    ) -> Union[IndexedBatchAnalysisResult, BatchAnalysisResult]:
        """编号输出回填前保留编号；已经是 URL 的旧输出继续按 URL 解析。"""
        normalized = self._normalize_batch_payload(parsed_data)
        if _payload_uses_source_indexes(normalized):
            return IndexedBatchAnalysisResult(**normalized)
        return BatchAnalysisResult(**normalized)

    def _normalize_batch_payload(self, parsed_data: Any) -> Dict[str, Any]:
        if isinstance(parsed_data, list):
            logger.info("Kimi 返回列表格式，自动包装为 BatchAnalysisResult 格式")
            return {"results": parsed_data}

        if isinstance(parsed_data, dict) and "results" in parsed_data:
            return parsed_data

        raise ValueError("批量模式JSON缺少 results 字段")

    def get_supported_libraries(self) -> List[str]:
        """
        获取支持的结构化输出库列表

        Returns:
            支持的库名称列表
        """
        return [lib.value for lib in StructuredOutputLibrary]

    def get_output_schema(self) -> Dict[str, Any]:
        """
        获取当前的输出schema

        Returns:
            JSON Schema字典
        """
        return self.output_schema

    def create_example_response(self, batch_mode: bool = False) -> Dict[str, Any]:
        """
        创建示例响应，用于测试和文档

        注意：示例格式参考 prompts/analysis_prompt.md 的 Output Format 部分

        Args:
            batch_mode: 是否批量模式

        Returns:
            示例响应字典
        """
        single_example = {
            "time": "Mon, 15 Jan 2024 14:30:00 +0000",
            "category": "Whale",
            "title": "某巨鲸地址转移10000 ETH到交易所",
            "body": "该地址在过去24小时内分批转移，目前交易所钱包余额增加显著，可能预示短期抛压",
            "source": [
                "https://example.com/news/123",
                "https://etherscan.io/tx/0x123",
            ],
            "tick": ["ETH"],
        }

        if batch_mode:
            return {
                "results": [
                    single_example,
                    {
                        "time": "Mon, 15 Jan 2024 15:45:00 +0000",
                        "category": "Regulation",
                        "title": "SEC批准现货比特币ETF",
                        "body": "这是自2013年以来首次批准，标志着加密货币监管的重大转折点，预计将带来大量机构资金流入",
                        "source": [
                            "https://example.com/news/456",
                            "https://sec.gov/announcement/456",
                        ],
                        "tick": ["BTC"],
                    },
                ]
            }
        else:
            return single_example
