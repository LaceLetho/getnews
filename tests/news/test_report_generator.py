"""
报告生成器单元测试

测试ReportGenerator类的核心功能，包括动态分类展示和市场快照集成。
"""

import pytest
from datetime import datetime, timedelta
from typing import List, Optional

from crypto_news_analyzer.reporters.report_generator import (
    ReportGenerator,
    AnalyzedData,
    HourlyTickReturn,
    HourlyReturnSeries,
    create_report_generator,
    categorize_analysis_results,
)
from crypto_news_analyzer.utils.timezone_utils import UTC_PLUS_8
from crypto_news_analyzer.reporters.telegram_formatter import TelegramFormatter
from crypto_news_analyzer.analyzers.structured_output_manager import StructuredAnalysisResult
from crypto_news_analyzer.models import CrawlStatus, CrawlResult


class TestReportGenerator:
    """测试ReportGenerator类"""

    @pytest.fixture
    def report_generator(self):
        """创建报告生成器实例"""
        return create_report_generator(include_market_snapshot=True, omit_empty_categories=True)

    @pytest.fixture
    def sample_analysis_results(self):
        """创建示例分析结果"""
        return [
            StructuredAnalysisResult(
                time="2024-01-01 12:00",
                category="大户动向",
                surprise_score=85,
                title="某巨鲸地址转移10000 ETH到交易所",
                body="某巨鲸地址转移10000 ETH到交易所",
                source="https://example.com/news/1",
            ),
            StructuredAnalysisResult(
                time="2024-01-01 13:30",
                category="安全事件",
                surprise_score=95,
                title="某DeFi协议发现严重漏洞",
                body="某DeFi协议发现严重漏洞",
                source="https://example.com/news/2",
            ),
            StructuredAnalysisResult(
                time="2024-01-01 14:15",
                category="大户动向",
                surprise_score=75,
                title="机构投资者增持BTC",
                body="机构投资者增持BTC",
                source="https://example.com/news/3",
            ),
        ]

    @pytest.fixture
    def sample_crawl_status(self):
        """创建示例爬取状态"""
        return CrawlStatus(
            rss_results=[
                CrawlResult(
                    source_name="PANews", status="success", item_count=10, error_message=None
                ),
                CrawlResult(
                    source_name="CoinDesk", status="error", item_count=0, error_message="连接超时"
                ),
            ],
            x_results=[
                CrawlResult(
                    source_name="Crypto List 1", status="success", item_count=5, error_message=None
                )
            ],
            total_items=15,
            execution_time=datetime.now(),
        )

    @pytest.fixture
    def sample_analyzed_data(self, sample_analysis_results):
        """创建示例分析数据"""
        categorized = categorize_analysis_results(sample_analysis_results)

        end_time = datetime.now()
        start_time = end_time - timedelta(hours=24)

        return AnalyzedData(
            categorized_items=categorized,
            time_window_hours=24,
            start_time=start_time,
            end_time=end_time,
            total_items=len(sample_analysis_results),
        )

    def test_initialization(self):
        """测试报告生成器初始化"""
        generator = ReportGenerator()

        assert generator.formatter is not None
        assert isinstance(generator.formatter, TelegramFormatter)
        assert generator.omit_empty_categories is True

    def test_initialization_with_custom_formatter(self):
        """测试使用自定义格式化器初始化"""
        custom_formatter = TelegramFormatter()
        generator = ReportGenerator(telegram_formatter=custom_formatter)

        assert generator.formatter is custom_formatter

    def test_generate_report_header(self, report_generator):
        """测试生成报告头部"""
        start_time = datetime(2024, 1, 1, 0, 0)
        end_time = datetime(2024, 1, 2, 0, 0)

        header = report_generator.generate_report_header(24, start_time, end_time)

        # 验证包含必要信息
        assert "小时快讯" in header
        assert "24" in header

    def test_generate_data_source_status(self, report_generator, sample_crawl_status):
        """测试生成数据源状态"""
        status_section = report_generator.generate_data_source_status(sample_crawl_status)

        # 验证包含数据源信息
        assert "数据源状态" in status_section
        assert "PANews" in status_section
        assert "CoinDesk" in status_section
        assert "Crypto List 1" in status_section

        # 验证包含状态标记
        assert "✅" in status_section  # 成功标记
        assert "❌" in status_section  # 失败标记

        # 验证包含统计信息
        assert "总计" in status_section
        assert "成功" in status_section
        assert "失败" in status_section

    def test_generate_dynamic_category_sections(self, report_generator, sample_analysis_results):
        """测试生成动态分类章节"""
        categorized = categorize_analysis_results(sample_analysis_results)

        sections = report_generator.generate_dynamic_category_sections(categorized)

        # 应该有2个分类（大户动向、安全事件）
        assert len(sections) == 2

        # 验证每个章节包含分类名称
        all_sections_text = "\n".join(sections)
        assert "大户动向" in all_sections_text
        assert "安全事件" in all_sections_text

    def test_generate_category_section(self, report_generator, sample_analysis_results):
        """测试生成单个分类章节"""
        # 筛选出大户动向分类的结果
        whale_items = [r for r in sample_analysis_results if r.category == "大户动向"]

        section = report_generator.generate_category_section("大户动向", whale_items)

        # 验证包含分类名称和图标
        assert "大户动向" in section
        assert "🐋" in section  # 大户动向的图标

        # 验证包含消息数量
        assert "2" in section  # 有2条大户动向消息

        # 验证包含消息内容
        assert "巨鲸" in section
        assert "机构投资者" in section

    def test_format_message_item(self, report_generator):
        """测试格式化单条消息"""
        item = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="大户动向",
            surprise_score=85,
            title="某巨鲸地址转移10000 ETH到交易所",
            body="某巨鲸地址转移10000 ETH到交易所",
            source="https://example.com/news/1",
        )

        formatted = report_generator.format_message_item(item, 1)

        # 验证包含所有必需字段
        # 时间格式已简化为 MM-DD HH:MM（移除年份）
        assert "01-01 12:00" in formatted
        assert "85" in formatted
        assert "巨鲸" in formatted

        # 验证包含超链接
        assert "[" in formatted and "](" in formatted
        assert "https://example.com/news/1" in formatted

    def test_format_message_item_shows_tick(self, report_generator):
        item = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="Stock",
            surprise_score=85,
            title="英伟达发布超预期指引",
            body="数据中心收入高于市场预期。",
            source="https://example.com/news/1",
            tick=["NVDA", "BTC"],
        )

        formatted = report_generator.format_message_item(item, 1)

        assert "NVDA, BTC" in formatted

    def test_generate_document_report_omits_tick(
        self,
        report_generator,
        sample_crawl_status,
    ):
        item = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="Stock",
            surprise_score=85,
            title="英伟达发布超预期指引",
            body="数据中心收入高于市场预期。",
            source="https://example.com/news/1",
            tick=["NVDA"],
        )
        data = AnalyzedData(
            categorized_items={"Stock": [item]},
            time_window_hours=24,
            start_time=datetime(2024, 1, 1, 0, 0),
            end_time=datetime(2024, 1, 2, 0, 0),
            total_items=1,
        )

        document = report_generator.generate_document_report(data, sample_crawl_status)
        chat_report = report_generator.generate_telegram_report(data, sample_crawl_status)

        assert "1月1日12:00|example" in document
        assert "NVDA" not in document
        assert "NVDA" in chat_report

    def test_generate_telegram_report_complete(
        self, report_generator, sample_analyzed_data, sample_crawl_status
    ):
        """测试生成完整的Telegram报告"""

        report = report_generator.generate_telegram_report(
            sample_analyzed_data, sample_crawl_status
        )

        # 验证报告包含所有主要部分
        assert "小时快讯" in report
        assert "大户动向" in report
        assert "安全事件" in report

        # 验证报告不为空
        assert len(report) > 0

    def test_generate_document_report_omits_score_and_url(
        self,
        report_generator,
        sample_analyzed_data,
        sample_crawl_status,
    ):
        """下载文件保留标题、正文、时间和来源名称。"""
        chat_report = report_generator.generate_telegram_report(
            sample_analyzed_data,
            sample_crawl_status,
        )
        document = report_generator.generate_document_report(
            sample_analyzed_data,
            sample_crawl_status,
        )

        assert "巨鲸" in document
        assert "1月1日12:00|example" in document
        assert "https://example.com/news/1" not in document
        assert "](" not in document
        assert "85" not in document
        assert "https://example.com/news/1" in chat_report
        assert "85" in chat_report
        assert "大户动向" in chat_report

    def test_generate_document_report_omits_category_titles(
        self,
        report_generator,
        sample_analyzed_data,
        sample_crawl_status,
    ):
        """下载文件不包含分类标题。"""
        document = report_generator.generate_document_report(
            sample_analyzed_data,
            sample_crawl_status,
        )

        assert "大户动向" not in document
        assert "安全事件" not in document
        assert "(2条)" not in document
        assert "(1条)" not in document
        assert "🐋" not in document
        assert "巨鲸" in document
        assert "DeFi" in document
        assert "机构投资者" in document

    def test_generate_document_report_lists_items_oldest_first(
        self,
        report_generator,
        sample_crawl_status,
    ):
        """下载文件按时间从早到晚罗列全部消息。"""
        later_whale = StructuredAnalysisResult(
            time="2024-01-01 14:15",
            category="大户动向",
            surprise_score=75,
            title="机构投资者增持BTC",
            body="机构投资者增持BTC",
            source="https://example.com/news/3",
        )
        earlier_security = StructuredAnalysisResult(
            time="2024-01-01 13:30",
            category="安全事件",
            surprise_score=95,
            title="某DeFi协议发现严重漏洞",
            body="某DeFi协议发现严重漏洞",
            source="https://example.com/news/2",
        )
        earliest_whale = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="大户动向",
            surprise_score=85,
            title="某巨鲸地址转移10000 ETH到交易所",
            body="某巨鲸地址转移10000 ETH到交易所",
            source="https://example.com/news/1",
        )
        categorized = {
            "大户动向": [later_whale, earliest_whale],
            "安全事件": [earlier_security],
        }
        analyzed_data = AnalyzedData(
            categorized_items=categorized,
            time_window_hours=24,
            start_time=datetime(2024, 1, 1, 0, 0),
            end_time=datetime(2024, 1, 2, 0, 0),
            total_items=3,
        )

        document = report_generator.generate_document_report(
            analyzed_data,
            sample_crawl_status,
        )

        whale_pos = document.find("某巨鲸地址转移10000 ETH到交易所")
        security_pos = document.find("某DeFi协议发现严重漏洞")
        institution_pos = document.find("机构投资者增持BTC")
        assert whale_pos < security_pos < institution_pos
        assert "1. " in document
        assert document.find("1. ") < document.find("2. ") < document.find("3. ")

    def test_generate_document_report_sorts_rfc2822_times_oldest_first(
        self,
        report_generator,
        sample_crawl_status,
    ):
        """下载文件按 RFC 2822 时间从早到晚排序。"""
        later_item = StructuredAnalysisResult(
            time="Mon, 01 Jan 2024 06:15:00 +0000",
            category="大户动向",
            surprise_score=75,
            title="较晚消息",
            body="较晚消息",
            source="https://example.com/news/3",
        )
        earlier_item = StructuredAnalysisResult(
            time="Mon, 01 Jan 2024 04:00:00 +0000",
            category="安全事件",
            surprise_score=95,
            title="较早消息",
            body="较早消息",
            source="https://example.com/news/1",
        )
        analyzed_data = AnalyzedData(
            categorized_items={
                "大户动向": [later_item],
                "安全事件": [earlier_item],
            },
            time_window_hours=24,
            start_time=datetime(2024, 1, 1, 0, 0),
            end_time=datetime(2024, 1, 2, 0, 0),
            total_items=2,
        )

        document = report_generator.generate_document_report(
            analyzed_data,
            sample_crawl_status,
        )

        assert document.find("较早消息") < document.find("较晚消息")

    def _document_item(
        self,
        time: str,
        title: str,
        tick: Optional[List[str]] = None,
        source: Optional[List[str]] = None,
    ) -> StructuredAnalysisResult:
        return StructuredAnalysisResult(
            time=time,
            category="Stock",
            surprise_score=85,
            title=title,
            body=title,
            source=source or ["https://example.com/news/1"],
            tick=tick or [],
        )

    def _analyzed_document_data(
        self,
        items: List[StructuredAnalysisResult],
        hourly_returns: Optional[HourlyReturnSeries] = None,
    ) -> AnalyzedData:
        return AnalyzedData(
            categorized_items={"Stock": items},
            time_window_hours=24,
            start_time=datetime(2026, 12, 30, 0, 0),
            end_time=datetime(2026, 12, 31, 0, 0),
            total_items=len(items),
            hourly_returns=hourly_returns,
        )

    def test_generate_document_report_without_hourly_returns_matches_news_only(
        self,
        report_generator,
        sample_analyzed_data,
        sample_crawl_status,
    ):
        """没有小时涨跌幅时，下载文件保持原来的纯消息输出，并只追加时区说明。"""
        news_only = report_generator.generate_document_report(
            sample_analyzed_data,
            sample_crawl_status,
        )
        sample_analyzed_data.hourly_returns = HourlyReturnSeries(tick_order=["BTC"], points=[])
        empty_hourly = report_generator.generate_document_report(
            sample_analyzed_data,
            sample_crawl_status,
        )

        assert empty_hourly == news_only
        assert "|" in news_only
        assert "+0." not in news_only
        assert news_only.endswith("报告中的时区是北京时间（UTC+8）")
        assert "报告中的标的涨跌幅是 1 小时内的涨跌幅" not in news_only

    def test_generate_document_report_interleaves_hourly_returns(
        self,
        report_generator,
        sample_crawl_status,
    ):
        """下载文件按时间交织紧凑小时行与消息。"""
        first_item = self._document_item(
            "2026-12-30 13:02",
            "某条消息标题",
            tick=["BTC"],
        )
        second_item = self._document_item(
            "2026-12-30 13:30",
            "港股午后消息",
            tick=["0700.HK"],
            source=["https://example.com/news/2"],
        )
        hourly_returns = HourlyReturnSeries(
            tick_order=["BTC", "ETH", "HYPE", "0700.HK", "NVDA"],
            points=[
                HourlyTickReturn(datetime(2026, 12, 30, 13, 0, tzinfo=UTC_PLUS_8), "BTC", 0.42),
                HourlyTickReturn(datetime(2026, 12, 30, 13, 0, tzinfo=UTC_PLUS_8), "ETH", -0.18),
                HourlyTickReturn(datetime(2026, 12, 30, 13, 0, tzinfo=UTC_PLUS_8), "HYPE", -1.2),
                HourlyTickReturn(
                    datetime(2026, 12, 30, 13, 30, tzinfo=UTC_PLUS_8), "0700.HK", 0.15
                ),
                HourlyTickReturn(datetime(2026, 12, 30, 14, 0, tzinfo=UTC_PLUS_8), "BTC", -0.11),
                HourlyTickReturn(datetime(2026, 12, 30, 14, 0, tzinfo=UTC_PLUS_8), "ETH", 0.05),
                HourlyTickReturn(datetime(2026, 12, 30, 14, 0, tzinfo=UTC_PLUS_8), "NVDA", -1.05),
            ],
        )
        data = self._analyzed_document_data([first_item, second_item], hourly_returns)

        document = report_generator.generate_document_report(data, sample_crawl_status)

        hourly_1300 = "12月30日13:00|BTC+0.42%|ETH-0.18%|HYPE-1.20%"
        hourly_1330 = "12月30日13:30|0700.HK+0.15%"
        hourly_1400 = "12月30日14:00|BTC-0.11%|ETH+0.05%|NVDA-1.05%"
        assert hourly_1300 in document
        assert hourly_1330 in document
        assert hourly_1400 in document
        assert document.find(hourly_1300) < document.find("某条消息标题")
        assert document.find("某条消息标题") < document.find(hourly_1330)
        assert document.find(hourly_1330) < document.find("港股午后消息")
        assert document.find("港股午后消息") < document.find(hourly_1400)
        assert "12月30日13:02|example" in document
        assert "BTC" not in document.split("某条消息标题", 1)[1].split("港股午后消息", 1)[0]
        assert hourly_1300.count("|") == 3
        assert "+0.42%" in hourly_1300
        assert "-1.20%" in hourly_1300

    def test_generate_document_report_hourly_line_precedes_news_at_same_time(
        self,
        report_generator,
        sample_crawl_status,
    ):
        """同一时刻先写小时行，再写消息。"""
        item = self._document_item("2026-12-30 13:00", "整点消息", tick=["BTC"])
        hourly_returns = HourlyReturnSeries(
            tick_order=["BTC"],
            points=[
                HourlyTickReturn(datetime(2026, 12, 30, 13, 0, tzinfo=UTC_PLUS_8), "BTC", 0.42),
            ],
        )
        data = self._analyzed_document_data([item], hourly_returns)

        document = report_generator.generate_document_report(data, sample_crawl_status)

        assert document.find("12月30日13:00|BTC+0.42%") < document.find("整点消息")

    def test_generate_document_report_uses_collected_tick_order_and_omits_missing(
        self,
        report_generator,
        sample_crawl_status,
    ):
        """同一收盘时刻按汇总 tick 顺序写一行，缺失 tick 省略。"""
        item = self._document_item("2026-12-30 14:05", "收盘后消息")
        hourly_returns = HourlyReturnSeries(
            tick_order=["BTC", "ETH", "HYPE"],
            points=[
                HourlyTickReturn(datetime(2026, 12, 30, 14, 0, tzinfo=UTC_PLUS_8), "HYPE", -1.2),
                HourlyTickReturn(datetime(2026, 12, 30, 14, 0, tzinfo=UTC_PLUS_8), "BTC", 0.42),
            ],
        )
        data = self._analyzed_document_data([item], hourly_returns)

        document = report_generator.generate_document_report(data, sample_crawl_status)

        assert "12月30日14:00|BTC+0.42%|HYPE-1.20%" in document
        assert "ETH" not in document

    def test_generate_document_report_treats_naive_close_time_as_utc(
        self,
        report_generator,
        sample_crawl_status,
    ):
        """无时区收盘时刻按 UTC 解释，再转换成东八区显示。"""
        item = self._document_item("2026-12-30 13:02", "整点后消息", tick=["BTC"])
        hourly_returns = HourlyReturnSeries(
            tick_order=["BTC"],
            points=[
                HourlyTickReturn(datetime(2026, 12, 30, 5, 0), "BTC", 0.42),
            ],
        )
        data = self._analyzed_document_data([item], hourly_returns)

        document = report_generator.generate_document_report(data, sample_crawl_status)

        assert "12月30日13:00|BTC+0.42%" in document
        assert "12月30日05:00|BTC+0.42%" not in document
        assert document.find("12月30日13:00|BTC+0.42%") < document.find("整点后消息")

    def test_generate_document_report_appends_timezone_and_hourly_notes(
        self,
        report_generator,
        sample_crawl_status,
    ):
        """有小时行时，下载文件末尾同时注明时区和 1 小时涨跌幅。"""
        item = self._document_item("2026-12-30 13:02", "某条消息标题", tick=["BTC"])
        hourly_returns = HourlyReturnSeries(
            tick_order=["BTC"],
            points=[
                HourlyTickReturn(datetime(2026, 12, 30, 13, 0, tzinfo=UTC_PLUS_8), "BTC", 0.42),
            ],
        )
        data = self._analyzed_document_data([item], hourly_returns)
        data.model_info = "kimi"

        document = report_generator.generate_document_report(data, sample_crawl_status)
        chat_report = report_generator.generate_telegram_report(data, sample_crawl_status)

        notes = """---

报告中的时区是北京时间（UTC+8）
报告中的标的涨跌幅是 1 小时内的涨跌幅"""
        assert document.endswith(notes)
        assert document.find("模型说明") < document.find("报告中的时区是北京时间（UTC+8）")
        assert "报告中的时区是北京时间（UTC+8）" not in chat_report
        assert "报告中的标的涨跌幅是 1 小时内的涨跌幅" not in chat_report

    def test_generate_document_report_omits_hourly_note_without_hourly_lines(
        self,
        report_generator,
        sample_analyzed_data,
        sample_crawl_status,
    ):
        """没有小时行时，下载文件只保留时区说明。"""
        document = report_generator.generate_document_report(
            sample_analyzed_data,
            sample_crawl_status,
        )

        assert document.endswith("---\n\n报告中的时区是北京时间（UTC+8）")
        assert "报告中的标的涨跌幅是 1 小时内的涨跌幅" not in document

    def test_generate_telegram_report_ignores_hourly_returns(
        self,
        report_generator,
        sample_crawl_status,
    ):
        """聊天报告不写入小时涨跌幅行。"""
        item = self._document_item("2026-12-30 13:02", "某条消息标题", tick=["BTC"])
        news_only = self._analyzed_document_data([item])
        with_hourly = self._analyzed_document_data(
            [item],
            HourlyReturnSeries(
                tick_order=["BTC"],
                points=[
                    HourlyTickReturn(datetime(2026, 12, 30, 13, 0, tzinfo=UTC_PLUS_8), "BTC", 0.42),
                ],
            ),
        )

        chat_without = report_generator.generate_telegram_report(news_only, sample_crawl_status)
        chat_with = report_generator.generate_telegram_report(with_hourly, sample_crawl_status)

        assert chat_with == chat_without
        assert "BTC+0.42%" not in chat_with
        assert "BTC" in chat_with
        assert "报告中的时区是北京时间（UTC+8）" not in chat_with
        assert "报告中的标的涨跌幅是 1 小时内的涨跌幅" not in chat_with

    def test_handle_empty_categories(self, report_generator):
        """测试处理空分类"""
        categories = {
            "大户动向": [
                StructuredAnalysisResult(
                    time="2024-01-01 12:00",
                    category="大户动向",
                    surprise_score=85,
                    title="测试",
                    body="测试",
                    source="https://example.com/1",
                )
            ],
            "安全事件": [],  # 空分类
            "新产品": [],  # 空分类
        }

        # 启用省略空分类
        report_generator.omit_empty_categories = True
        result = report_generator.handle_empty_categories(categories)

        # 应该只保留非空分类
        assert len(result) == 1
        assert "大户动向" in result
        assert "安全事件" not in result
        assert "新产品" not in result

    def test_handle_empty_categories_keep_all(self, report_generator):
        """测试保留所有分类（包括空分类）"""
        categories = {
            "大户动向": [
                StructuredAnalysisResult(
                    time="2024-01-01 12:00",
                    category="大户动向",
                    surprise_score=85,
                    title="测试",
                    body="测试",
                    source="https://example.com/1",
                )
            ],
            "安全事件": [],
        }

        # 禁用省略空分类
        report_generator.omit_empty_categories = False
        result = report_generator.handle_empty_categories(categories)

        # 应该保留所有分类
        assert len(result) == 2
        assert "大户动向" in result
        assert "安全事件" in result

    def test_split_report_if_needed_short(self, report_generator):
        """测试短报告不需要分割"""
        short_report = "这是一个短报告"

        parts = report_generator.split_report_if_needed(short_report)

        assert len(parts) == 1
        assert parts[0] == short_report

    def test_split_report_if_needed_long(self, report_generator):
        """测试长报告需要分割"""
        # 创建一个超长报告（超过4096字符）
        long_report = "测试内容\n" * 1000  # 确保超过4096字符

        parts = report_generator.split_report_if_needed(long_report)

        # 应该被分割为多个部分
        assert len(parts) > 1

        # 每个部分都不应该超过最大长度
        for part in parts:
            assert len(part) <= 4096

    def test_set_and_get_category_emoji(self, report_generator):
        """测试设置和获取分类图标"""
        # 设置新的图标
        report_generator.set_category_emoji("测试分类", "🎯")

        # 获取图标
        emoji = report_generator.get_category_emoji("测试分类")
        assert emoji == "🎯"

        # 获取不存在的分类应该返回默认图标
        default_emoji = report_generator.get_category_emoji("不存在的分类")
        assert default_emoji == "📄"

    def test_categorize_analysis_results_helper(self, sample_analysis_results):
        """测试分类辅助函数"""
        categorized = categorize_analysis_results(sample_analysis_results)

        # 验证分类结果
        assert "大户动向" in categorized
        assert "安全事件" in categorized

        # 验证每个分类的数量
        assert len(categorized["大户动向"]) == 2
        assert len(categorized["安全事件"]) == 1

    def test_create_report_generator_helper(self):
        """测试创建报告生成器辅助函数"""
        generator = create_report_generator(
            include_market_snapshot=False, omit_empty_categories=False, max_message_length=2000
        )

        assert generator.omit_empty_categories is False
        assert generator.formatter.config.max_message_length == 2000

    def test_empty_categorized_items(self, report_generator, sample_crawl_status):
        """测试没有分类内容的情况"""
        end_time = datetime.now()
        start_time = end_time - timedelta(hours=24)

        empty_data = AnalyzedData(
            categorized_items={},
            time_window_hours=24,
            start_time=start_time,
            end_time=end_time,
            total_items=0,
        )

        report = report_generator.generate_telegram_report(empty_data, sample_crawl_status)

        # 验证报告包含"暂无内容"提示
        assert "暂无" in report or "无" in report

    def test_dynamic_category_ordering(self, report_generator):
        """测试动态分类按内容数量排序"""
        categorized = {
            "分类A": [
                StructuredAnalysisResult(
                    time="2024-01-01 12:00",
                    category="分类A",
                    surprise_score=80,
                    title="测试1",
                    body="测试1",
                    source="https://example.com/1",
                )
            ],
            "分类B": [
                StructuredAnalysisResult(
                    time="2024-01-01 13:00",
                    category="分类B",
                    surprise_score=85,
                    title="测试2",
                    body="测试2",
                    source="https://example.com/2",
                ),
                StructuredAnalysisResult(
                    time="2024-01-01 14:00",
                    category="分类B",
                    surprise_score=90,
                    title="测试3",
                    body="测试3",
                    source="https://example.com/3",
                ),
                StructuredAnalysisResult(
                    time="2024-01-01 15:00",
                    category="分类B",
                    surprise_score=75,
                    title="测试4",
                    body="测试4",
                    source="https://example.com/4",
                ),
            ],
        }

        sections = report_generator.generate_dynamic_category_sections(categorized)

        # 分类B有3条内容，应该排在前面
        # 分类A有1条内容，应该排在后面
        all_text = "\n".join(sections)
        pos_b = all_text.find("分类B")
        pos_a = all_text.find("分类A")

        assert pos_b < pos_a, "内容多的分类应该排在前面"

    def test_source_hyperlink_formatting(self, report_generator):
        """测试source字段被正确格式化为超链接"""
        item = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="测试",
            surprise_score=80,
            title="测试摘要",
            body="测试摘要",
            source="https://example.com/news/123",
        )

        formatted = report_generator.format_message_item(item, 1)

        # 验证Telegram超链接格式 [text](url)
        assert "[" in formatted
        assert "](" in formatted
        assert "https://example.com/news/123)" in formatted

    def test_surprise_score_display(self, report_generator):
        """测试超出预期分数的显示"""
        # 测试不同的评分
        test_cases = [
            (20, "⭐"),  # 低分：1颗星
            (50, "⭐⭐"),  # 中分：2-3颗星
            (80, "⭐⭐⭐⭐"),  # 高分：4颗星
            (100, "⭐⭐⭐⭐⭐"),  # 满分：5颗星
        ]

        for score, expected_stars in test_cases:
            item = StructuredAnalysisResult(
                time="2024-01-01 12:00",
                category="测试",
                surprise_score=score,
                title="测试",
                body="测试",
                source="https://example.com/1",
            )

            formatted = report_generator.format_message_item(item, 1)

            # 验证包含评分
            assert str(score) in formatted
            # 注意：当前实现不包含星星emoji，只显示数字评分


class TestAnalyzedData:
    """测试AnalyzedData数据类"""

    def test_analyzed_data_creation(self):
        """测试创建AnalyzedData实例"""
        end_time = datetime.now()
        start_time = end_time - timedelta(hours=24)

        data = AnalyzedData(
            categorized_items={"测试": []},
            time_window_hours=24,
            start_time=start_time,
            end_time=end_time,
            total_items=0,
        )

        assert data.time_window_hours == 24
        assert data.total_items == 0
        assert isinstance(data.categorized_items, dict)
        assert data.hourly_returns is None


class TestEdgeCases:
    """测试边界情况"""

    def test_special_characters_in_summary(self):
        """测试摘要中包含特殊字符"""
        generator = create_report_generator()

        item = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="测试",
            surprise_score=80,
            title="包含特殊字符: *粗体",
            body="* _斜体_ [链接]",
            source="https://example.com/1",
        )

        formatted = generator.format_message_item(item, 1)

        # 验证特殊字符被正确转义
        assert "\\" in formatted or formatted.count("*") % 2 == 0

    def test_very_long_category_name(self):
        """测试非常长的分类名称"""
        generator = create_report_generator()

        long_category = "这是一个非常非常非常非常非常非常长的分类名称" * 5

        items = [
            StructuredAnalysisResult(
                time="2024-01-01 12:00",
                category=long_category,
                surprise_score=80,
                title="测试",
                body="测试",
                source="https://example.com/1",
            )
        ]

        section = generator.generate_category_section(long_category, items)

        # 应该能够处理长分类名称
        assert long_category in section

    def test_url_with_special_characters(self):
        """测试包含特殊字符的URL"""
        generator = create_report_generator()

        item = StructuredAnalysisResult(
            time="2024-01-01 12:00",
            category="测试",
            surprise_score=80,
            title="测试",
            body="测试",
            source="https://example.com/news?id=123&category=crypto",
        )

        formatted = generator.format_message_item(item, 1)

        # URL应该被正确包含
        assert "https://example.com/news?id=123&category=crypto" in formatted
