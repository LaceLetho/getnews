"""
Telegram报告生成属性测试

使用Hypothesis进行属性测试，验证Telegram报告生成的正确性。
包含以下属性测试：
- 属性 12: Telegram格式适配正确性
- 属性 13: 消息列表展示一致性

**功能: crypto-news-analyzer**
**验证: 需求 7.1-7.18**
"""

import pytest
import re
from datetime import datetime, timedelta
from hypothesis import given, strategies as st, settings
from typing import Dict, List

from crypto_news_analyzer.reporters.report_generator import (
    ReportGenerator,
    AnalyzedData,
    categorize_analysis_results,
    create_analyzed_data
)
from crypto_news_analyzer.reporters.telegram_formatter import TelegramFormatter
from crypto_news_analyzer.analyzers.structured_output_manager import StructuredAnalysisResult
from crypto_news_analyzer.models import CrawlStatus, CrawlResult


# ============================================================================
# 策略定义：生成测试数据
# ============================================================================

@st.composite
def valid_structured_result(draw):
    """生成有效的结构化分析结果"""
    time_str = datetime.now().strftime('%Y-%m-%d %H:%M')
    category = draw(st.sampled_from([
        "大户动向", "利率事件", "美国政府监管政策", 
        "安全事件", "新产品", "市场新现象"
    ]))
    surprise_score = draw(st.integers(min_value=0, max_value=100))
    # 排除可能导致Telegram格式问题的字符：\*_[]`()
    summary = draw(st.text(min_size=20, max_size=200, alphabet=st.characters(
        blacklist_categories=('Cs', 'Cc'), blacklist_characters='\\*_[]`()'
    )))
    source = draw(st.sampled_from([
        "https://example.com/news/1",
        "https://crypto.news/article/123",
        "https://x.com/user/status/456",
        "https://panews.com/flash/789"
    ]))
    
    return StructuredAnalysisResult(
        time=time_str,
        category=category,
        surprise_score=surprise_score,
        summary=summary,
        source=source
    )


@st.composite
def valid_analysis_results_list(draw):
    """生成有效的分析结果列表"""
    # 生成1-20个分析结果
    count = draw(st.integers(min_value=1, max_value=20))
    results = [draw(valid_structured_result()) for _ in range(count)]
    return results


@st.composite
def valid_categorized_items(draw):
    """生成有效的分类项字典"""
    # 生成1-6个分类
    num_categories = draw(st.integers(min_value=1, max_value=6))
    categories = draw(st.lists(
        st.sampled_from([
            "大户动向", "利率事件", "美国政府监管政策",
            "安全事件", "新产品", "市场新现象"
        ]),
        min_size=num_categories,
        max_size=num_categories,
        unique=True
    ))
    
    categorized = {}
    for category in categories:
        # 每个分类有0-10个项目
        item_count = draw(st.integers(min_value=0, max_value=10))
        items = []
        for _ in range(item_count):
            result = draw(valid_structured_result())
            # 确保分类匹配
            result.category = category
            items.append(result)
        categorized[category] = items
    
    return categorized


@st.composite
def valid_crawl_status(draw):
    """生成有效的爬取状态"""
    # RSS结果
    rss_count = draw(st.integers(min_value=0, max_value=5))
    rss_results = []
    for i in range(rss_count):
        status = draw(st.sampled_from(["success", "error"]))
        item_count = draw(st.integers(min_value=0, max_value=50)) if status == "success" else 0
        error_msg = None if status == "success" else draw(st.sampled_from([
            "连接超时", "解析错误", "认证失败"
        ]))
        rss_results.append(CrawlResult(
            source_name=f"RSS源{i+1}",
            status=status,
            item_count=item_count,
            error_message=error_msg
        ))
    
    # X结果
    x_count = draw(st.integers(min_value=0, max_value=5))
    x_results = []
    for i in range(x_count):
        status = draw(st.sampled_from(["success", "error"]))
        item_count = draw(st.integers(min_value=0, max_value=50)) if status == "success" else 0
        error_msg = None if status == "success" else draw(st.sampled_from([
            "Bird工具错误", "认证失败", "限流"
        ]))
        x_results.append(CrawlResult(
            source_name=f"X源{i+1}",
            status=status,
            item_count=item_count,
            error_message=error_msg
        ))
    
    total_items = sum(r.item_count for r in rss_results + x_results)
    
    return CrawlStatus(
        rss_results=rss_results,
        x_results=x_results,
        total_items=total_items,
        execution_time=datetime.now()
    )


@st.composite
def valid_analyzed_data(draw):
    """生成有效的分析数据"""
    categorized = draw(valid_categorized_items())
    time_window = draw(st.integers(min_value=1, max_value=72))
    
    end_time = datetime.now()
    start_time = end_time - timedelta(hours=time_window)
    
    total_items = sum(len(items) for items in categorized.values())
    
    return AnalyzedData(
        categorized_items=categorized,
        time_window_hours=time_window,
        start_time=start_time,
        end_time=end_time,
        total_items=total_items
    )


@st.composite
def valid_market_snapshot(draw):
    """生成有效的市场快照"""
    snapshot_templates = [
        "当前BTC价格: ${price}\n市场情绪: {sentiment}\n24h交易量: ${volume}B",
        "市场概况：{overview}\n主要趋势：{trend}",
        "加密货币市场当前状态良好，主要币种表现稳定。",
        ""  # 空快照
    ]
    
    template = draw(st.sampled_from(snapshot_templates))
    
    if "{price}" in template:
        price = draw(st.integers(min_value=20000, max_value=100000))
        sentiment = draw(st.sampled_from(["乐观", "谨慎", "悲观"]))
        volume = draw(st.integers(min_value=10, max_value=100))
        return template.format(price=price, sentiment=sentiment, volume=volume)
    elif "{overview}" in template:
        overview = draw(st.sampled_from(["稳定", "波动", "上涨", "下跌"]))
        trend = draw(st.sampled_from(["看涨", "看跌", "震荡"]))
        return template.format(overview=overview, trend=trend)
    else:
        return template


# ============================================================================
# 属性 12: Telegram格式适配正确性
# **验证: 需求 7.1, 7.3, 7.7, 7.9**
# ============================================================================

class TestProperty12TelegramFormatCorrectness:
    """
    属性 12: Telegram格式适配正确性
    
    对于任何生成的报告，应该正确适配Telegram格式，包含报告信息、
    消息内容和市场快照，source字段格式化为可点击超链接。
    """
    
    @given(
        analyzed_data=valid_analyzed_data(),
        crawl_status=valid_crawl_status(),
        market_snapshot=valid_market_snapshot()
    )
    @settings(max_examples=100, deadline=None)
    def test_report_contains_all_required_sections(
        self,
        analyzed_data,
        crawl_status,
        market_snapshot
    ):
        """
        **功能: crypto-news-analyzer, 属性 12: Telegram格式适配正确性**
        
        验证生成的报告包含所有必需部分：
        - 报告头部（时间窗口和时间范围）
        - 数据源状态
        - 消息内容
        """
        generator = ReportGenerator()
        
        report = generator.generate_telegram_report(
            analyzed_data,
            crawl_status
        )
        
        # 验证报告不为空
        assert len(report) > 0, "报告不应为空"
        
        # 验证包含报告头部
        assert "小时快讯" in report or "新闻快讯" in report, \
            "报告应包含标题"
    
    @given(
        analyzed_data=valid_analyzed_data(),
        crawl_status=valid_crawl_status()
    )
    @settings(max_examples=100, deadline=None)
    def test_source_fields_formatted_as_hyperlinks(
        self,
        analyzed_data,
        crawl_status
    ):
        """
        **功能: crypto-news-analyzer, 属性 12: Telegram格式适配正确性**
        
        验证source字段被正确格式化为Telegram超链接 [text](url)
        """
        generator = ReportGenerator()
        
        report = generator.generate_telegram_report(
            analyzed_data,
            crawl_status
        )
        
        # 检查是否有内容项
        has_items = any(len(items) > 0 for items in analyzed_data.categorized_items.values())
        
        if has_items:
            # 验证包含Telegram超链接格式 [text](url)
            hyperlink_pattern = r'\[.*?\]\(https?://.*?\)'
            matches = re.findall(hyperlink_pattern, report)
            
            assert len(matches) > 0, \
                "报告应包含至少一个Telegram格式的超链接"
            
            # 验证超链接格式正确
            for match in matches:
                assert match.startswith('[') and '](' in match and match.endswith(')'), \
                    f"超链接格式不正确: {match}"
    
    @given(
        analyzed_data=valid_analyzed_data(),
        crawl_status=valid_crawl_status()
    )
    @settings(max_examples=100, deadline=None)
    def test_telegram_format_validation(
        self,
        analyzed_data,
        crawl_status
    ):
        """
        **功能: crypto-news-analyzer, 属性 12: Telegram格式适配正确性**
        
        验证生成的报告符合Telegram格式规范（括号匹配、格式标记匹配）
        """
        generator = ReportGenerator()
        formatter = TelegramFormatter()
        
        report = generator.generate_telegram_report(
            analyzed_data,
            crawl_status
        )
        
        # 使用formatter验证格式
        is_valid = formatter.validate_telegram_format(report)
        
        assert is_valid, \
            "生成的报告应符合Telegram格式规范"
        
        # 额外验证：括号匹配
        assert report.count('[') == report.count(']'), \
            "方括号应该匹配"
        assert report.count('(') == report.count(')'), \
            "圆括号应该匹配"
    
    @given(
        crawl_status=valid_crawl_status()
    )
    @settings(max_examples=100, deadline=None)
    def test_data_source_status_formatting(
        self,
        crawl_status
    ):
        """
        **功能: crypto-news-analyzer, 属性 12: Telegram格式适配正确性**
        
        验证报告不再包含数据源状态部分（已移除此功能）
        """
        generator = ReportGenerator()
        
        # 创建简单的分析数据用于测试
        from crypto_news_analyzer.reporters.report_generator import create_analyzed_data
        from crypto_news_analyzer.analyzers.structured_output_manager import StructuredAnalysisResult
        
        categorized_items = {
            "TestCategory": [
                StructuredAnalysisResult(
                    time="2024-01-01 10:00",
                    category="TestCategory",
                    surprise_score=80,
                    title="Test summary",

                    body="Test summary",
                    source="https://example.com"
                )
            ]
        }
        
        analyzed_data = create_analyzed_data(
            categorized_items=categorized_items,
            analysis_results=list(categorized_items["TestCategory"]),
            time_window_hours=24
        )
        
        # 生成报告
        report = generator.generate_telegram_report(analyzed_data, crawl_status)
        
        # 验证报告不包含数据源状态相关内容
        assert "数据源状态" not in report, "报告不应包含数据源状态标题"
        assert "📡" not in report, "报告不应包含数据源状态图标"
        assert "RSS订阅源" not in report, "报告不应包含RSS源状态"
        assert "X/Twitter源" not in report, "报告不应包含X源状态"


# ============================================================================
# 属性 13: 消息列表展示一致性
# ============================================================================

class TestProperty13ChronologicalItemConsistency:
    """
    属性 13: 消息列表展示一致性

    对于任何大模型返回的分类结果，报告生成器应该把全部消息合并为
    一个连续编号的列表，且不展示分类标题。
    """

    @given(
        categorized_items=valid_categorized_items()
    )
    @settings(max_examples=100, deadline=None)
    def test_all_items_listed_without_category_titles(
        self,
        categorized_items
    ):
        """验证全部消息连续编号，且不出现分类标题"""
        generator = ReportGenerator()
        results = [item for items in categorized_items.values() for item in items]
        analyzed_data = create_analyzed_data(
            categorized_items=categorized_items,
            analysis_results=results,
            time_window_hours=24
        )
        crawl_status = CrawlStatus(
            rss_results=[], x_results=[], total_items=0, execution_time=datetime.now()
        )

        report = generator.generate_telegram_report(analyzed_data, crawl_status)

        if not results:
            assert "暂无" in report, "没有内容时应包含暂无内容的提示"
            return

        indices = [int(n) for n in re.findall(r'^(\d+)\. \*', report, re.MULTILINE)]
        assert indices == list(range(1, len(results) + 1)), "全部消息应连续编号"
        assert not re.search(r'\* \(\d+条\)', report), "报告不应包含分类标题"

    @given(
        results_list=valid_analysis_results_list()
    )
    @settings(max_examples=100, deadline=None)
    def test_categorize_analysis_results_consistency(
        self,
        results_list
    ):
        """
        **功能: crypto-news-analyzer, 属性 13: 消息列表展示一致性**
        
        验证分类辅助函数正确地将结果按分类组织
        """
        categorized = categorize_analysis_results(results_list)
        
        # 验证所有结果都被分类
        total_categorized = sum(len(items) for items in categorized.values())
        assert total_categorized == len(results_list), \
            "所有结果都应该被分类"
        
        # 验证每个结果在正确的分类中
        for result in results_list:
            assert result.category in categorized, \
                f"分类 '{result.category}' 应该存在"
            assert result in categorized[result.category], \
                f"结果应该在分类 '{result.category}' 中"
        
        # 验证没有重复
        all_results = []
        for items in categorized.values():
            all_results.extend(items)
        
        assert len(all_results) == len(results_list), \
            "不应该有重复的结果"


# ============================================================================
# 集成属性测试：完整报告生成
# ============================================================================

class TestIntegratedReportGeneration:
    """集成测试：验证完整报告生成流程"""
    
    @given(
        analyzed_data=valid_analyzed_data(),
        crawl_status=valid_crawl_status(),
        market_snapshot=valid_market_snapshot()
    )
    @settings(max_examples=50, deadline=None)
    def test_complete_report_generation(
        self,
        analyzed_data,
        crawl_status,
        market_snapshot
    ):
        """
        **功能: crypto-news-analyzer, 属性 12+13: 完整报告生成**
        
        验证完整的报告生成流程，包含所有必需部分且格式正确
        """
        generator = ReportGenerator()
        
        report = generator.generate_telegram_report(
            analyzed_data,
            crawl_status
        )
        
        # 基本验证
        assert len(report) > 0, "报告不应为空"
        assert isinstance(report, str), "报告应该是字符串"
        
        # 格式验证
        formatter = TelegramFormatter()
        assert formatter.validate_telegram_format(report), \
            "报告应符合Telegram格式规范"
        
        # 长度验证（不应超过Telegram单条消息限制太多）
        # 如果超过，应该能够被分割
        if len(report) > 4096:
            parts = generator.split_report_if_needed(report)
            assert len(parts) > 1, "超长报告应该被分割"
            for part in parts:
                assert len(part) <= 4096, "每个部分都不应超过4096字符"
            assert "\n".join(parts).rstrip("\n") == report.rstrip("\n")


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
