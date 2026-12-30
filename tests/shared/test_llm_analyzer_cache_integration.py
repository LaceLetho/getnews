"""
LLM分析器与已发送消息缓存的集成测试。

分析提示词只使用调用方传入的历史标题，不再读取全局已发送缓存。
"""

import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Optional, cast

import pytest

from crypto_news_analyzer.analyzers.llm_analyzer import LLMAnalyzer
from crypto_news_analyzer.storage.cache_manager import SentMessageCacheManager
from crypto_news_analyzer.models import StorageConfig


class TestLLMAnalyzerCacheIntegration:
    """LLM分析器缓存集成测试"""

    temp_dir: str = ""
    db_path: str = ""
    storage_config: StorageConfig = cast(StorageConfig, object())
    cache_manager: SentMessageCacheManager = cast(SentMessageCacheManager, object())
    analyzer: LLMAnalyzer = cast(LLMAnalyzer, object())

    def _insert_cached_message(
        self,
        *,
        title: str,
        sent_at: datetime,
        recipient_key: Optional[str] = None,
        body: str = "报告正文",
        category: str = "Digest",
        time: str = "2024-01-15 10:30",
    ) -> None:
        connection = sqlite3.connect(self.db_path)
        try:
            _ = connection.execute(
                """
                INSERT INTO sent_message_cache
                    (title, body, category, time, sent_at, recipient_key)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    title,
                    body,
                    category,
                    time,
                    sent_at.astimezone(timezone.utc).isoformat(),
                    recipient_key,
                ),
            )
            connection.commit()
        finally:
            connection.close()
    
    def setup_method(self):
        """测试前设置"""
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_cache.db")
        self.storage_config = StorageConfig(
            retention_days=30,
            max_storage_mb=1000,
            cleanup_frequency="daily",
            database_path=self.db_path
        )
        self.cache_manager = SentMessageCacheManager(self.storage_config)
        
        self.analyzer = LLMAnalyzer(mock_mode=True)
    
    def teardown_method(self):
        """测试后清理"""
        if hasattr(self, 'cache_manager'):
            self.cache_manager.close()
        
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        
        if os.path.exists(self.temp_dir):
            os.rmdir(self.temp_dir)
    
    def test_static_system_prompt_no_placeholders_empty_cache(self):
        """测试静态系统提示词不包含占位符（空缓存）"""
        from crypto_news_analyzer.analyzers.market_snapshot_service import MarketSnapshot
        
        # 创建模拟市场快照
        snapshot = MarketSnapshot(
            content="当前市场处于震荡状态",
            timestamp=datetime.now(),
            source="mock",
            quality_score=1.0,
            is_valid=True
        )
        
        system_prompt = self.analyzer._build_static_system_prompt()
        
        # 验证静态系统提示词不包含占位符
        assert "${outdated_news}" not in system_prompt
        assert "${Grok_Summary_Here}" not in system_prompt
    
    def test_user_prompt_ignores_global_sent_cache(self):
        from crypto_news_analyzer.analyzers.market_snapshot_service import MarketSnapshot
        from crypto_news_analyzer.models import ContentItem

        self.cache_manager.cache_sent_messages(
            [
                {
                    "title": "比特币价格突破50000美元",
                    "body": "市场情绪高涨",
                    "category": "BlackSwan",
                    "time": "2024-01-15 10:30",
                }
            ]
        )

        snapshot = MarketSnapshot(
            content="当前市场处于震荡状态",
            timestamp=datetime.now(),
            source="mock",
            quality_score=1.0,
            is_valid=True,
        )
        items = [
            ContentItem(
                id="test1",
                title="新测试新闻",
                content="新测试内容",
                url="https://example.com/new",
                publish_time=datetime.now(),
                source_name="test",
                source_type="rss",
            )
        ]

        user_prompt = self.analyzer._build_user_prompt_with_context(
            items,
            snapshot,
            historical_titles=["调用方历史标题"],
        )

        assert "# Current Market Context" in user_prompt
        assert "# Outdated News" in user_prompt
        assert "调用方历史标题" in user_prompt
        assert "比特币价格突破50000美元" not in user_prompt

    def test_recipient_scoped_cached_titles_isolate_recipients(self):
        since = datetime.now(timezone.utc) - timedelta(hours=48)

        self._insert_cached_message(
            title="API 用户报告 A",
            sent_at=since + timedelta(hours=2),
            recipient_key="api:42",
        )
        self._insert_cached_message(
            title="Telegram 用户报告 B",
            sent_at=since + timedelta(hours=1),
            recipient_key="telegram:1001",
        )
        self._insert_cached_message(
            title="Legacy 全局报告",
            sent_at=since + timedelta(hours=3),
            recipient_key=None,
        )

        assert self.cache_manager.get_recipient_cached_titles(
            recipient_key="api:42",
            since=since,
        ) == ["API 用户报告 A"]
        assert self.cache_manager.get_recipient_cached_titles(
            recipient_key="telegram:1001",
            since=since,
        ) == ["Telegram 用户报告 B"]

    def test_recipient_scoped_cached_titles_use_inclusive_utc_window(self):
        since = datetime.now(timezone.utc) - timedelta(hours=48)

        self._insert_cached_message(
            title="窗口起点",
            sent_at=since,
            recipient_key="api:42",
        )
        self._insert_cached_message(
            title="窗口内",
            sent_at=since + timedelta(hours=1),
            recipient_key="api:42",
        )
        self._insert_cached_message(
            title="窗口前一秒",
            sent_at=since - timedelta(seconds=1),
            recipient_key="api:42",
        )
        self._insert_cached_message(
            title="未来一小时",
            sent_at=datetime.now(timezone.utc) + timedelta(hours=1),
            recipient_key="api:42",
        )

        assert self.cache_manager.get_recipient_cached_titles(
            recipient_key="api:42",
            since=since,
        ) == ["窗口起点", "窗口内"]

    def test_recipient_scoped_cached_titles_respect_inclusive_until(self):
        since = datetime.now(timezone.utc) - timedelta(hours=48)
        until = since + timedelta(hours=24)

        self._insert_cached_message(title="窗口内", sent_at=since, recipient_key="api:42")
        self._insert_cached_message(title="窗口终点", sent_at=until, recipient_key="api:42")
        self._insert_cached_message(
            title="窗口后一秒",
            sent_at=until + timedelta(seconds=1),
            recipient_key="api:42",
        )

        for bound in (until.astimezone(timezone(timedelta(hours=8))), until.replace(tzinfo=None)):
            assert self.cache_manager.get_recipient_cached_titles(
                recipient_key="api:42",
                since=since,
                until=bound,
            ) == ["窗口内", "窗口终点"]

    def test_recipient_scoped_cached_titles_are_deterministically_ordered(self):
        since = datetime.now(timezone.utc) - timedelta(hours=48)

        self._insert_cached_message(
            title="第三条",
            sent_at=since + timedelta(hours=3),
            recipient_key="telegram:9001",
        )
        self._insert_cached_message(
            title="第一条",
            sent_at=since + timedelta(hours=1),
            recipient_key="telegram:9001",
        )
        self._insert_cached_message(
            title="第二条",
            sent_at=since + timedelta(hours=2),
            recipient_key="telegram:9001",
        )

        assert self.cache_manager.get_recipient_cached_titles(
            recipient_key="telegram:9001",
            since=since,
        ) == ["第一条", "第二条", "第三条"]

    def test_cached_prompt_formatting_keeps_legacy_global_rows(self):
        self._insert_cached_message(
            title="旧全局标题",
            sent_at=datetime.now(timezone.utc),
            recipient_key=None,
            category="Legacy",
            time="2026-03-27 12:00",
        )
        self._insert_cached_message(
            title="手动收件人标题",
            sent_at=datetime.now(timezone.utc),
            recipient_key="api:42",
            category="Manual",
            time="2026-03-27 12:05",
        )

        formatted = self.cache_manager.format_cached_messages_for_prompt(hours=24)

        assert formatted == "- [2026-03-27 12:00] [Legacy] 旧全局标题"

    def test_manual_historical_titles_render_in_prompt(self):
        """手动调用时传入historical_titles，应渲染到# Outdated News"""
        from crypto_news_analyzer.analyzers.market_snapshot_service import MarketSnapshot
        from crypto_news_analyzer.models import ContentItem

        snapshot = MarketSnapshot(
            content="当前市场处于震荡状态",
            timestamp=datetime.now(),
            source="mock",
            quality_score=1.0,
            is_valid=True
        )

        items = [
            ContentItem(
                id="test1",
                title="新测试新闻",
                content="新测试内容",
                url="https://example.com/new",
                publish_time=datetime.now(),
                source_name="test",
                source_type="rss"
            )
        ]

        historical_titles = ["历史报告标题A", "历史报告标题B"]

        user_prompt = self.analyzer._build_user_prompt_with_context(
            items,
            snapshot,
            historical_titles=historical_titles,
        )

        assert "# Outdated News" in user_prompt
        assert "历史报告标题A" in user_prompt
        assert "历史报告标题B" in user_prompt

    def test_manual_empty_historical_titles_shows_none(self):
        """手动调用时传入空historical_titles列表，应显示'无'"""
        from crypto_news_analyzer.analyzers.market_snapshot_service import MarketSnapshot
        from crypto_news_analyzer.models import ContentItem

        snapshot = MarketSnapshot(
            content="当前市场处于震荡状态",
            timestamp=datetime.now(),
            source="mock",
            quality_score=1.0,
            is_valid=True
        )

        items = [
            ContentItem(
                id="test1",
                title="新测试新闻",
                content="新测试内容",
                url="https://example.com/new",
                publish_time=datetime.now(),
                source_name="test",
                source_type="rss"
            )
        ]

        user_prompt = self.analyzer._build_user_prompt_with_context(
            items,
            snapshot,
            historical_titles=[],
        )

        assert "# Outdated News" in user_prompt
        assert "无" in user_prompt

    def test_manual_historical_titles_duplicate_collapse(self):
        """手动调用时传入重复historical_titles，应去重只保留一个"""
        from crypto_news_analyzer.analyzers.market_snapshot_service import MarketSnapshot
        from crypto_news_analyzer.models import ContentItem

        snapshot = MarketSnapshot(
            content="当前市场处于震荡状态",
            timestamp=datetime.now(),
            source="mock",
            quality_score=1.0,
            is_valid=True
        )

        items = [
            ContentItem(
                id="test1",
                title="新测试新闻",
                content="新测试内容",
                url="https://example.com/new",
                publish_time=datetime.now(),
                source_name="test",
                source_type="rss"
            )
        ]

        historical_titles = ["重复标题", "重复标题", "唯一标题", "重复标题"]

        user_prompt = self.analyzer._build_user_prompt_with_context(
            items,
            snapshot,
            historical_titles=historical_titles,
        )

        assert "# Outdated News" in user_prompt
        assert "重复标题" in user_prompt
        # 重复标题应该只出现一次
        count = user_prompt.count("重复标题")
        assert count == 1, f"重复标题出现了{count}次，期望1次"
        assert "唯一标题" in user_prompt


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
