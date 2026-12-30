"""消息编号回填为原文 URL。"""

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

from crypto_news_analyzer.analyzers.llm_analyzer import LLMAnalyzer
from crypto_news_analyzer.analyzers.market_snapshot_service import MarketSnapshot
from crypto_news_analyzer.analyzers.structured_output_manager import (
    BatchAnalysisResult,
    IndexedAnalysisResult,
    IndexedBatchAnalysisResult,
    StructuredAnalysisResult,
    StructuredOutputManager,
    resolve_indexed_analysis_results,
)
from crypto_news_analyzer.models import ContentItem

URLS = [
    "https://example.com/news/1",
    "https://example.com/news/2",
    "https://example.com/news/3",
]


def _indexed_result(source, title="标题", tick=None) -> IndexedAnalysisResult:
    payload = {
        "time": "Mon, 01 Jan 2024 12:00:00 +0000",
        "category": "Whale",
        "surprise_score": 80,
        "title": title,
        "body": "正文",
        "source": source,
    }
    if tick is not None:
        payload["tick"] = tick
    return IndexedAnalysisResult(**payload)


def test_source_schema_exposed_to_model_is_message_number_list():
    schema = IndexedAnalysisResult.model_json_schema()
    source_schema = schema["properties"]["source"]

    assert source_schema["type"] == "array"
    assert source_schema["items"]["type"] == "integer"
    assert "related_sources" not in schema["properties"]
    assert "tick" in schema["properties"]


def test_resolve_message_numbers_to_input_urls():
    resolved = resolve_indexed_analysis_results(
        [_indexed_result(source=[1, 3, 1, 3, 9])],
        URLS,
    )

    assert len(resolved) == 1
    assert resolved[0].source == [
        "https://example.com/news/1",
        "https://example.com/news/3",
    ]


def test_resolve_preserves_tick_codes():
    resolved = resolve_indexed_analysis_results(
        [_indexed_result(source=[1], tick=["nvda", "BTC"])],
        URLS,
    )

    assert resolved[0].tick == ["NVDA", "BTC"]


def test_numeric_string_is_treated_as_message_number():
    resolved = resolve_indexed_analysis_results(
        [_indexed_result(source=["2", "1"])],
        URLS,
    )

    assert resolved[0].source == [
        "https://example.com/news/2",
        "https://example.com/news/1",
    ]


def test_exact_input_url_is_kept_and_search_url_is_dropped():
    resolved = resolve_indexed_analysis_results(
        [
            _indexed_result(
                source=[
                    "https://example.com/news/2",
                    "https://example.com/news/1",
                    "https://search.example/new-article",
                ],
            )
        ],
        URLS,
    )

    assert len(resolved) == 1
    assert resolved[0].source == [
        "https://example.com/news/2",
        "https://example.com/news/1",
    ]


def test_unresolved_source_drops_the_result():
    resolved = resolve_indexed_analysis_results(
        [
            _indexed_result(source=[9], title="坏编号"),
            _indexed_result(source=["https://search.example/only-search"], title="检索链接"),
            _indexed_result(source=[3], title="保留"),
        ],
        URLS,
    )

    assert [item.title for item in resolved] == ["保留"]
    assert resolved[0].source == ["https://example.com/news/3"]


def test_integer_payload_parses_as_indexed_batch_and_url_payload_stays_resolved():
    manager = StructuredOutputManager()
    indexed = manager.handle_malformed_response(
        json.dumps(
            {
                "results": [
                    {
                        "time": "Mon, 01 Jan 2024 12:00:00 +0000",
                        "category": "Whale",
                        "surprise_score": 80,
                        "title": "标题",
                        "body": "正文",
                        "source": [1, 2],
                        "tick": ["ETH"],
                    }
                ]
            }
        ),
        batch_mode=True,
    )
    resolved = manager.handle_malformed_response(
        json.dumps(
            {
                "results": [
                    {
                        "time": "Mon, 01 Jan 2024 12:00:00 +0000",
                        "category": "Whale",
                        "surprise_score": 80,
                        "title": "标题",
                        "body": "正文",
                        "source": "https://example.com/news/1",
                    }
                ]
            }
        ),
        batch_mode=True,
    )

    assert isinstance(indexed, IndexedBatchAnalysisResult)
    assert indexed.results[0].source == [1, 2]
    assert indexed.results[0].tick == ["ETH"]
    assert resolved.results[0].source == ["https://example.com/news/1"]


def test_batch_analysis_resolves_indexes_against_the_current_batch():
    analyzer = LLMAnalyzer(mock_mode=False, batch_size=10)
    analyzer.client = Mock()
    analyzer._log_final_prompt = Mock()
    analyzer._log_llm_response = Mock()
    items = [
        ContentItem(
            id=f"item-{index}",
            title=f"标题 {index}",
            content=f"内容 {index}",
            url=url,
            publish_time=datetime(2024, 1, 1, 12, 0),
            source_name="测试源",
            source_type="rss",
        )
        for index, url in enumerate(URLS, start=1)
    ]
    analyzer.structured_output_manager.force_structured_response = Mock(
        return_value=IndexedBatchAnalysisResult(results=[_indexed_result(source=[2, 1, 99])])
    )

    results = analyzer._analyze_batch_with_structured_output(
        items=items,
        system_prompt="system prompt",
        market_snapshot=MarketSnapshot(
            content="市场快照",
            timestamp=datetime(2024, 1, 1, 10, 0),
            source="mock",
            quality_score=0.9,
            is_valid=True,
        ),
        historical_titles=[],
    )

    assert len(results) == 1
    assert results[0].source == [
        "https://example.com/news/2",
        "https://example.com/news/1",
    ]


def test_full_urls_from_the_model_keep_only_exact_input_matches():
    analyzer = LLMAnalyzer(mock_mode=False, batch_size=10)
    analyzer.client = Mock()
    analyzer._log_final_prompt = Mock()
    analyzer._log_llm_response = Mock()
    items = [
        ContentItem(
            id=f"item-{index}",
            title=f"标题 {index}",
            content=f"内容 {index}",
            url=url,
            publish_time=datetime(2024, 1, 1, 12, 0),
            source_name="测试源",
            source_type="rss",
        )
        for index, url in enumerate(URLS, start=1)
    ]
    analyzer.structured_output_manager.force_structured_response = Mock(
        return_value=BatchAnalysisResult(
            results=[
                StructuredAnalysisResult(
                    time="Mon, 01 Jan 2024 12:00:00 +0000",
                    category="Whale",
                    surprise_score=80,
                    title="保留原文",
                    body="正文",
                    source=[
                        "https://example.com/news/1",
                        "https://example.com/news/3",
                        "https://search.example/new-article",
                    ],
                ),
                StructuredAnalysisResult(
                    time="Mon, 01 Jan 2024 12:00:00 +0000",
                    category="Whale",
                    surprise_score=80,
                    title="只有检索链接",
                    body="正文",
                    source=["https://search.example/only-search"],
                ),
            ]
        )
    )

    results = analyzer._analyze_batch_with_structured_output(
        items=items,
        system_prompt="system prompt",
        market_snapshot=MarketSnapshot(
            content="市场快照",
            timestamp=datetime(2024, 1, 1, 10, 0),
            source="mock",
            quality_score=0.9,
            is_valid=True,
        ),
        historical_titles=[],
    )

    assert [item.title for item in results] == ["保留原文"]
    assert results[0].source == [
        "https://example.com/news/1",
        "https://example.com/news/3",
    ]


def test_grok_web_search_schema_uses_message_numbers():
    manager = StructuredOutputManager()
    llm_client = SimpleNamespace(
        _provider="grok",
        responses=SimpleNamespace(
            parse=Mock(
                return_value=SimpleNamespace(
                    output_parsed=IndexedBatchAnalysisResult(results=[]),
                    output=None,
                    text=None,
                )
            )
        ),
    )

    manager.force_structured_response(
        llm_client=llm_client,
        messages=[{"role": "user", "content": "analyze"}],
        model="grok-4",
        batch_mode=True,
        enable_web_search=True,
    )

    text_format = llm_client.responses.parse.call_args.kwargs["text_format"]
    assert text_format is IndexedBatchAnalysisResult
