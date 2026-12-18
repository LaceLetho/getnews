"""Semantic-search orchestration service."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, cast
import unicodedata

from crypto_news_analyzer.config.llm_registry import (
    LLMConfig,
    ModelConfig,
    ResolvedModelRuntime,
    build_thinking_request_fields,
    resolve_model_runtime,
)
from crypto_news_analyzer.domain.repositories import ContentRepository
from crypto_news_analyzer.models import SemanticSearchConfig
from crypto_news_analyzer.prompt_documents import load_prompt_text
from crypto_news_analyzer.semantic_search.embedding_service import EmbeddingService
from crypto_news_analyzer.utils.llm_request_log import build_logged_openai_client

OpenAI: Any
try:
    from openai import OpenAI as _OpenAI

    OpenAI = _OpenAI
except ImportError:
    OpenAI = None

if TYPE_CHECKING:
    from crypto_news_analyzer.semantic_search.report_builder import (
        SemanticSearchReportBuilder,
    )


@dataclass
class SemanticSearchMatch:
    item: Any  # ContentItem | UnifiedSemanticSearchHit
    best_similarity: float
    matched_subqueries: List[str] = field(default_factory=list)


class SemanticSearchService:
    """Orchestrates semantic search planning, retrieval, and compact synthesis."""

    def __init__(
        self,
        *,
        content_repository: ContentRepository,
        embedding_service: EmbeddingService,
        semantic_search_config: SemanticSearchConfig,
        llm_config: LLMConfig,
        provider_credentials: Optional[Dict[str, str]] = None,
        client: Optional[Any] = None,
        model_runtime: Optional[ResolvedModelRuntime] = None,
        report_builder: Optional["SemanticSearchReportBuilder"] = None,
        query_planner_prompt_path: str = "./prompts/semantic_search_query_planner.md",
        report_prompt_path: str = "./prompts/semantic_search_report.md",
        data_manager: Optional[Any] = None,
    ):
        self.content_repository = content_repository
        self.embedding_service = embedding_service
        self.semantic_search_config = semantic_search_config
        self.llm_config = llm_config
        self.model_runtime = model_runtime or resolve_model_runtime(llm_config.model)
        self.provider_credentials = {
            "grok": "",
            "kimi": "",
            "opencode-go": "",
            "deepseek": "",
        }
        for provider, value in (provider_credentials or {}).items():
            self.provider_credentials[provider] = (value or "").strip()

        self.query_planner_prompt_path = Path(query_planner_prompt_path)
        self.report_prompt_path = Path(report_prompt_path)
        if report_builder is None:
            from crypto_news_analyzer.semantic_search.report_builder import (
                SemanticSearchReportBuilder,
            )

            report_builder = SemanticSearchReportBuilder()
        self.report_builder = report_builder
        self.logger = logging.getLogger(__name__)
        self.data_manager = data_manager
        self.client = client
        if self.client is None:
            api_key = self.provider_credentials.get(self.model_runtime.provider_name, "")
            if api_key and OpenAI is not None:
                self.client = self._build_client(self.model_runtime, api_key)

    @classmethod
    def from_llm_config_payload(
        cls,
        *,
        content_repository: ContentRepository,
        embedding_service: EmbeddingService,
        semantic_search_config: SemanticSearchConfig,
        llm_config_payload: Dict[str, Any],
        provider_credentials: Optional[Dict[str, str]] = None,
        client: Optional[Any] = None,
        report_builder: Optional["SemanticSearchReportBuilder"] = None,
        query_planner_prompt_path: str = "./prompts/semantic_search_query_planner.md",
        report_prompt_path: str = "./prompts/semantic_search_report.md",
        data_manager: Optional[Any] = None,
    ) -> "SemanticSearchService":
        model = llm_config_payload.get("model", {})
        fallback_models = llm_config_payload.get("fallback_models", [])
        market_model = llm_config_payload.get("market_model", model)
        llm_config = LLMConfig(
            model=ModelConfig(**model),
            fallback_models=[ModelConfig(**item) for item in fallback_models],
            market_model=ModelConfig(**market_model),
            temperature=llm_config_payload.get("temperature", 0.5),
            batch_size=llm_config_payload.get("batch_size", 10),
            market_prompt_path=llm_config_payload.get(
                "market_prompt_path", "./prompts/market_summary_prompt.md"
            ),
            analysis_prompt_path=llm_config_payload.get(
                "analysis_prompt_path", "./prompts/analysis_prompt.md"
            ),
            min_surprise_score=llm_config_payload.get("min_surprise_score", 50),
            cache_ttl_minutes=llm_config_payload.get("cache_ttl_minutes", 240),
            cached_messages_hours=llm_config_payload.get("cached_messages_hours", 24),
            enable_debug_logging=llm_config_payload.get("enable_debug_logging", False),
            market_summary_enabled=llm_config_payload.get("market_summary_enabled", True),
        )
        return cls(
            content_repository=content_repository,
            embedding_service=embedding_service,
            semantic_search_config=semantic_search_config,
            llm_config=llm_config,
            provider_credentials=provider_credentials,
            client=client,
            report_builder=report_builder,
            query_planner_prompt_path=query_planner_prompt_path,
            report_prompt_path=report_prompt_path,
            data_manager=data_manager,
        )

    def search(self, *, query: str, time_window_hours: int) -> Dict[str, Any]:
        validated_query = self._validate_request(query=query, time_window_hours=time_window_hours)
        normalized_intent, subqueries, planned_keyword_queries = self._plan_subqueries(
            validated_query
        )
        keyword_queries = self._resolve_keyword_queries(
            query=validated_query,
            normalized_intent=normalized_intent,
            subqueries=subqueries,
            planned_keyword_queries=planned_keyword_queries,
        )
        since_time = datetime.now(timezone.utc) - timedelta(hours=time_window_hours)

        merged_matches = self._retrieve_matches(
            query=validated_query,
            normalized_intent=normalized_intent,
            subqueries=subqueries,
            keyword_queries=keyword_queries,
            since_time=since_time,
            max_hours=time_window_hours,
        )
        ranked_matches = self._rank_matches(merged_matches)
        matched_count = len(ranked_matches)
        retained_matches = ranked_matches[: self.semantic_search_config.max_retained_items]
        retained_count = len(retained_matches)

        source_breakdown = self._compute_source_breakdown(
            ranked_matches=ranked_matches,
            retained_matches=retained_matches,
        )

        if not retained_matches:
            report_content = self.report_builder.build_no_match_unified(
                normalized_intent=normalized_intent,
                original_query=validated_query,
                time_window_hours=time_window_hours,
            )
            return {
                "success": True,
                "report_content": report_content,
                "normalized_intent": normalized_intent,
                "matched_count": 0,
                "retained_count": 0,
                "subqueries": subqueries,
                "keyword_queries": keyword_queries,
                "source_breakdown": source_breakdown,
            }

        batch_summaries = self._summarize_in_batches(
            query=validated_query,
            normalized_intent=normalized_intent,
            retained_matches=retained_matches,
            time_window_hours=time_window_hours,
        )
        report_content = self._reduce_to_report(
            query=validated_query,
            normalized_intent=normalized_intent,
            time_window_hours=time_window_hours,
            matched_count=matched_count,
            retained_count=retained_count,
            retained_matches=retained_matches,
            batch_summaries=batch_summaries,
        )
        return {
            "success": True,
            "report_content": report_content,
            "normalized_intent": normalized_intent,
            "matched_count": matched_count,
            "retained_count": retained_count,
            "subqueries": subqueries,
            "keyword_queries": keyword_queries,
            "source_breakdown": source_breakdown,
        }

    def _compute_source_breakdown(
        self,
        *,
        ranked_matches: Sequence[SemanticSearchMatch],
        retained_matches: Sequence[SemanticSearchMatch],
    ) -> Dict[str, Dict[str, int]]:
        return {
            "news": {
                "matched_count": len(ranked_matches),
                "retained_count": len(retained_matches),
            }
        }

    def _validate_request(self, *, query: str, time_window_hours: int) -> str:
        normalized_query = str(query or "").strip()
        if not normalized_query:
            raise ValueError("query is required")
        if len(normalized_query) > self.semantic_search_config.query_max_chars:
            raise ValueError(
                f"query exceeds max length {self.semantic_search_config.query_max_chars}"
            )
        if time_window_hours <= 0:
            raise ValueError("time_window_hours must be positive")
        if not self.embedding_service.enabled:
            raise ValueError("embedding service is unavailable")
        return normalized_query

    def _plan_subqueries(self, query: str) -> tuple[str, List[str], List[str]]:
        normalized_intent = query
        subqueries = [query]
        keyword_queries: List[str] = []

        if not self.semantic_search_config.query_planning_enabled:
            return normalized_intent, subqueries, keyword_queries

        try:
            prompt = self._load_prompt(self.query_planner_prompt_path)
            user_prompt = (
                prompt.replace("{{QUERY}}", query)
                .replace(
                    "{{MAX_SUBQUERIES}}",
                    str(self.semantic_search_config.max_subqueries),
                )
                .replace(
                    "{{MAX_KEYWORD_QUERIES}}",
                    str(self.semantic_search_config.max_keyword_queries),
                )
            )
            response_text = self._llm_complete(
                [
                    {
                        "role": "system",
                        "content": "你是语义检索查询规划器，只输出JSON。",
                    },
                    {"role": "user", "content": user_prompt},
                ],
                response_format={"type": "json_object"},
            )
            planned_payload = json.loads(response_text)
            normalized_intent = (
                str(planned_payload.get("normalized_intent") or query).strip() or query
            )
            planned_subqueries = planned_payload.get("subqueries") or []
            if isinstance(planned_subqueries, list):
                subqueries = [str(item).strip() for item in planned_subqueries if str(item).strip()]
            planned_keyword_queries = planned_payload.get("keyword_queries") or []
            if isinstance(planned_keyword_queries, list):
                keyword_queries = [
                    str(item).strip() for item in planned_keyword_queries if str(item).strip()
                ]
        except Exception as exc:
            self.logger.warning("语义搜索查询规划失败，回退原始查询: %s", exc)

        final_subqueries = self._dedupe_subqueries(query=query, candidates=subqueries)
        final_keyword_queries = self._dedupe_keyword_queries(keyword_queries)
        return normalized_intent, final_subqueries, final_keyword_queries

    def _dedupe_subqueries(self, *, query: str, candidates: Sequence[str]) -> List[str]:
        unique: List[str] = []
        seen = set()

        for candidate in [query, *candidates]:
            normalized = str(candidate or "").strip()
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            unique.append(normalized)
            if len(unique) >= self.semantic_search_config.max_subqueries:
                break

        if query not in seen:
            unique = [query, *unique[: self.semantic_search_config.max_subqueries - 1]]

        return unique[: self.semantic_search_config.max_subqueries]

    def _retrieve_matches(
        self,
        *,
        query: str,
        normalized_intent: str,
        subqueries: Sequence[str],
        keyword_queries: List[str],
        since_time: datetime,
        max_hours: int,
    ) -> Dict[str, SemanticSearchMatch]:
        merged: Dict[str, SemanticSearchMatch] = {}

        for subquery in subqueries:
            embedding = self.embedding_service.generate_embedding(subquery)
            if embedding is None:
                self.logger.warning("子查询Embedding生成失败，跳过: %s", subquery)
                continue

            if self.data_manager is not None:
                hits = self.data_manager.unified_semantic_search_similar(
                    query_embedding=embedding,
                    since_time=since_time,
                    max_hours=max_hours,
                    limit=self.semantic_search_config.per_subquery_limit,
                    embedding_model=self.semantic_search_config.embedding_model,
                    per_subquery_limit=self.semantic_search_config.per_subquery_limit,
                )
                for hit in hits:
                    merge_key = hit.hit_key
                    existing = merged.get(merge_key)
                    if existing is None:
                        merged[merge_key] = SemanticSearchMatch(
                            item=hit,
                            best_similarity=hit.similarity,
                            matched_subqueries=[subquery],
                        )
                        continue

                    existing.best_similarity = max(existing.best_similarity, hit.similarity)
                    if subquery not in existing.matched_subqueries:
                        existing.matched_subqueries.append(subquery)
            else:
                rows = self.content_repository.semantic_search_by_similarity(
                    query_embedding=embedding,
                    since_time=since_time,
                    max_hours=max_hours,
                    limit=self.semantic_search_config.per_subquery_limit,
                )
                for item, similarity in rows:
                    merge_key = item.hit_key if hasattr(item, "hit_key") else item.id
                    existing = merged.get(merge_key)
                    if existing is None:
                        merged[merge_key] = SemanticSearchMatch(
                            item=item,
                            best_similarity=float(similarity),
                            matched_subqueries=[subquery],
                        )
                        continue

                    existing.best_similarity = max(existing.best_similarity, float(similarity))
                    if subquery not in existing.matched_subqueries:
                        existing.matched_subqueries.append(subquery)

        if self.semantic_search_config.keyword_search_enabled and keyword_queries:
            if self.data_manager is not None:
                hits = self.data_manager.unified_semantic_search_keywords(
                    keyword_queries=keyword_queries,
                    since_time=since_time,
                    max_hours=max_hours,
                    limit=self.semantic_search_config.keyword_search_limit,
                    per_subquery_limit=self.semantic_search_config.per_subquery_limit,
                )
                for hit in hits:
                    keyword_score = self._normalize_keyword_score(hit.similarity)
                    merge_key = hit.hit_key
                    existing = merged.get(merge_key)
                    if existing is None:
                        merged[merge_key] = SemanticSearchMatch(
                            item=hit,
                            best_similarity=keyword_score,
                            matched_subqueries=[
                                f"keyword:{keyword}" for keyword in keyword_queries[:6]
                            ],
                        )
                        continue

                    existing.best_similarity = max(existing.best_similarity, keyword_score)
                    for keyword in keyword_queries[:6]:
                        keyword_marker = f"keyword:{keyword}"
                        if keyword_marker not in existing.matched_subqueries:
                            existing.matched_subqueries.append(keyword_marker)
            else:
                rows = self.content_repository.semantic_search_by_keywords(
                    keyword_queries=keyword_queries,
                    since_time=since_time,
                    max_hours=max_hours,
                    limit=self.semantic_search_config.keyword_search_limit,
                )
                for item, raw_score in rows:
                    keyword_score = self._normalize_keyword_score(raw_score)
                    merge_key = item.hit_key if hasattr(item, "hit_key") else item.id
                    existing = merged.get(merge_key)
                    if existing is None:
                        merged[merge_key] = SemanticSearchMatch(
                            item=item,
                            best_similarity=keyword_score,
                            matched_subqueries=[
                                f"keyword:{keyword}" for keyword in keyword_queries[:6]
                            ],
                        )
                        continue

                    existing.best_similarity = max(existing.best_similarity, keyword_score)
                    for keyword in keyword_queries[:6]:
                        keyword_marker = f"keyword:{keyword}"
                        if keyword_marker not in existing.matched_subqueries:
                            existing.matched_subqueries.append(keyword_marker)

        return merged

    def _resolve_keyword_queries(
        self,
        *,
        query: str,
        normalized_intent: str,
        subqueries: Sequence[str],
        planned_keyword_queries: Sequence[str],
    ) -> List[str]:
        """Return effective keyword queries for the current config.

        When keyword_search_enabled is False, returns an empty list.
        Otherwise delegates to _build_keyword_queries with all context.
        """
        if not self.semantic_search_config.keyword_search_enabled:
            return []
        return self._build_keyword_queries(
            query=query,
            normalized_intent=normalized_intent,
            subqueries=subqueries,
            planned_keyword_queries=planned_keyword_queries,
        )

    def _build_keyword_queries(
        self,
        *,
        query: str,
        normalized_intent: str,
        subqueries: Sequence[str],
        planned_keyword_queries: Sequence[str],
    ) -> List[str]:
        planned_keywords = self._dedupe_keyword_queries(planned_keyword_queries)
        llm_keywords = self._dedupe_keyword_queries([query, *planned_keywords])
        minimum_llm_keywords = min(4, self.semantic_search_config.max_keyword_queries)
        if len(planned_keywords) >= minimum_llm_keywords:
            return llm_keywords

        candidates: List[str] = [*llm_keywords]
        candidates.extend(
            self._build_fallback_keyword_candidates(
                query=query,
                normalized_intent=normalized_intent,
                subqueries=subqueries,
            )
        )
        return self._dedupe_keyword_queries(candidates)

    def _build_fallback_keyword_candidates(
        self,
        *,
        query: str,
        normalized_intent: str,
        subqueries: Sequence[str],
    ) -> List[str]:
        candidates: List[str] = []
        candidates.extend(self._expand_recall_aliases(query))
        candidates.extend(self._expand_recall_aliases(normalized_intent))
        for text in [query, normalized_intent, *subqueries]:
            candidates.extend(self._extract_query_fragments(text))
        return candidates

    def _extract_query_fragments(self, text: str) -> List[str]:
        normalized = self._normalize_query_text(text)
        if not normalized:
            return []

        fragments = [normalized]
        fragments.extend(
            phrase.strip()
            for phrase in re.findall(r"[A-Za-z0-9][A-Za-z0-9 _/+-]{1,48}", normalized)
        )
        fragments.extend(re.findall(r"[\u4e00-\u9fff]{2,16}", normalized))

        for separator in ("或者", "或", "以及", "和", "/", "|", ",", "，", "、"):
            if separator in normalized:
                fragments.extend(part.strip() for part in normalized.split(separator))

        return [fragment for fragment in fragments if fragment.strip()]

    def _expand_recall_aliases(self, text: str) -> List[str]:
        normalized = self._normalize_query_text(text).lower()
        if not normalized:
            return []

        expansions: List[str] = []
        if any(token in normalized for token in ("渠道", "入口", "怎么买", "购买", "代充")):
            expansions.extend(
                [
                    "非官方购买渠道",
                    "第三方购买",
                    "第三方充值",
                    "代充",
                    "闲鱼",
                    "共享账号",
                    "拼车",
                    "合租",
                ]
            )
        if "ai" in normalized or "人工智能" in normalized:
            expansions.extend(["ai 套餐", "ai token", "人工智能套餐"])
        if "套餐" in normalized:
            expansions.extend(["套餐", "会员", "代开"])
        if "token" in normalized:
            expansions.extend(["token购买", "token 渠道", "代币购买", "token"])
        if any(token in normalized for token in ("非官方", "灰色", "第三方", "野生")):
            expansions.extend(["非官方", "第三方", "灰色渠道", "野生渠道"])
        return expansions

    def _normalize_query_text(self, text: str) -> str:
        normalized = str(text or "").strip()
        if not normalized:
            return ""
        normalized = re.sub(
            r"^(帮我找一下|请帮我找一下|请帮我|帮我|麻烦|我想|想|找一下|请问|有没有)",
            "",
            normalized,
        )
        normalized = re.sub(r"\s+", " ", normalized)
        return normalized.strip(" ，,。.;；:：!?？")

    def _dedupe_keyword_queries(self, candidates: Sequence[str]) -> List[str]:
        deduped: List[str] = []
        seen = set()
        for candidate in candidates:
            normalized = self._normalize_query_text(candidate).lower()
            if len(normalized) < 2 or normalized in seen:
                continue
            if len(normalized) < 3 and not re.search(r"[\u4e00-\u9fff]", normalized):
                continue
            if len(normalized) > self.semantic_search_config.query_max_chars:
                normalized = normalized[: self.semantic_search_config.query_max_chars]
            seen.add(normalized)
            deduped.append(normalized)
            if len(deduped) >= self.semantic_search_config.max_keyword_queries:
                break
        return deduped

    def _normalize_keyword_score(self, raw_score: float) -> float:
        return min(0.99, 0.35 + max(0.0, float(raw_score)) * 0.05)

    def _rank_matches(self, matches: Dict[str, SemanticSearchMatch]) -> List[SemanticSearchMatch]:
        def _publish_time(match: SemanticSearchMatch) -> datetime:
            item = match.item
            publish_time = item.published_at if hasattr(item, "published_at") else item.publish_time
            if publish_time is None:
                return datetime.min.replace(tzinfo=timezone.utc)
            publish_time = cast(datetime, publish_time)
            if publish_time.tzinfo is None:
                return publish_time.replace(tzinfo=timezone.utc)
            return publish_time.astimezone(timezone.utc)

        return sorted(
            matches.values(),
            key=lambda match: (match.best_similarity, _publish_time(match)),
            reverse=True,
        )

    def _summarize_in_batches(
        self,
        *,
        query: str,
        normalized_intent: str,
        retained_matches: Sequence[SemanticSearchMatch],
        time_window_hours: int,
    ) -> List[str]:
        summaries: List[str] = []
        batch_size = self.semantic_search_config.synthesis_batch_size

        for index in range(0, len(retained_matches), batch_size):
            batch = retained_matches[index : index + batch_size]
            self.logger.info(
                "处理语义搜索摘要批次 %s，包含 %s 条内容",
                index // batch_size + 1,
                len(batch),
            )
            batch_prompt = self._build_batch_prompt(
                query=query,
                normalized_intent=normalized_intent,
                time_window_hours=time_window_hours,
                batch=batch,
            )
            try:
                summaries.append(
                    self._llm_complete(
                        [
                            {"role": "system", "content": "你是语义检索批次摘要助手。"},
                            {"role": "user", "content": batch_prompt},
                        ]
                    ).strip()
                )
            except Exception as exc:
                self.logger.warning("语义搜索批次摘要失败，使用降级摘要: %s", exc)
                summaries.append(self._build_fallback_batch_summary(batch))

        return summaries

    def _reduce_to_report(
        self,
        *,
        query: str,
        normalized_intent: str,
        time_window_hours: int,
        matched_count: int,
        retained_count: int,
        retained_matches: Sequence[SemanticSearchMatch],
        batch_summaries: Sequence[str],
    ) -> str:
        draft_report = ""

        try:
            prompt = self._load_prompt(self.report_prompt_path)
            user_prompt = self._build_report_prompt(
                prompt_template=prompt,
                query=query,
                normalized_intent=normalized_intent,
                time_window_hours=time_window_hours,
                matched_count=matched_count,
                retained_count=retained_count,
                batch_summaries=batch_summaries,
                retained_matches=retained_matches,
            )
            draft_report = self._llm_complete(
                [
                    {"role": "system", "content": "你是语义检索综合报告助手。"},
                    {"role": "user", "content": user_prompt},
                ]
            )
        except Exception as exc:
            self.logger.warning("语义搜索最终归纳失败，使用降级报告: %s", exc)
            draft_report = self._build_fallback_final_summary(retained_matches)

        signal_blocks = self._extract_signal_blocks(draft_report)
        return self.report_builder.build(
            normalized_intent=normalized_intent,
            original_query=query,
            time_window_hours=time_window_hours,
            matched_count=matched_count,
            retained_count=retained_count,
            signal_blocks=signal_blocks,
        )

    def _build_batch_prompt(
        self,
        *,
        query: str,
        normalized_intent: str,
        time_window_hours: int,
        batch: Sequence[SemanticSearchMatch],
    ) -> str:
        lines = [
            f"主题: {query}",
            f"归一化意图: {normalized_intent}",
            f"时间窗口: {time_window_hours} 小时",
            "请提炼该批次内容的关键事实、重复信号、分歧点，并保留来源引用标记。",
            "",
        ]
        for index, match in enumerate(batch, start=1):
            item = match.item
            if hasattr(item, "source_domain"):
                lines.extend(self._build_unified_batch_item_lines(index, match, item))
            else:
                lines.extend(self._build_legacy_batch_item_lines(index, match))
        return "\n".join(lines).strip()

    def _build_unified_batch_item_lines(
        self, index: int, match: SemanticSearchMatch, item: Any
    ) -> List[str]:
        title = item.title or "无标题"
        excerpt = self._truncate_prompt_field(item.content_excerpt)
        publish_time = item.published_at
        time_str = publish_time.isoformat() if publish_time else "无时间"
        source_line = f"{item.source_name} | {title} | {item.url or 'no url'}"
        return [
            f"[{index}] [News] {source_line}",
            f"[{index}] 内容: {excerpt}",
            f"[{index}] 发布时间: {time_str}",
            f"[{index}] 相似度: {match.best_similarity:.4f}",
            f"[{index}] 命中子查询: {', '.join(match.matched_subqueries)}",
            "",
        ]

    def _build_legacy_batch_item_lines(self, index: int, match: SemanticSearchMatch) -> List[str]:
        return [
            f"[{index}] 标题: {match.item.title}",
            f"[{index}] 内容: {self._truncate_prompt_field(match.item.content)}",
            f"[{index}] 来源: {match.item.source_name} | {match.item.url}",
            f"[{index}] 发布时间: {match.item.publish_time.isoformat()}",
            f"[{index}] 相似度: {match.best_similarity:.4f}",
            f"[{index}] 命中子查询: {', '.join(match.matched_subqueries)}",
            "",
        ]

    def _truncate_prompt_field(self, value: str) -> str:
        normalized = str(value or "").strip()
        max_chars = self.semantic_search_config.synthesis_item_content_max_chars
        if len(normalized) <= max_chars:
            return normalized
        return f"{normalized[:max_chars].rstrip()}... [truncated]"

    def _build_report_prompt(
        self,
        *,
        prompt_template: str,
        query: str,
        normalized_intent: str,
        time_window_hours: int,
        matched_count: int,
        retained_count: int,
        batch_summaries: Sequence[str],
        retained_matches: Sequence[SemanticSearchMatch],
    ) -> str:
        source_lines = []
        for index, match in enumerate(retained_matches, start=1):
            item = match.item
            if hasattr(item, "source_domain"):
                publish_time = item.published_at or item.collected_at
                time_str = publish_time.isoformat() if publish_time else "无时间"
            else:
                time_str = item.publish_time.isoformat()
            source_lines.append(
                (
                    f"[S{index}] {item.source_name} | {item.title} | "
                    f"{item.url or 'no url'} | {time_str} | score={match.best_similarity:.4f}"
                )
            )
        return (
            prompt_template.replace("{{QUERY}}", query)
            .replace("{{NORMALIZED_INTENT}}", normalized_intent)
            .replace("{{TIME_WINDOW_HOURS}}", str(time_window_hours))
            .replace("{{MATCHED_COUNT}}", str(matched_count))
            .replace("{{RETAINED_COUNT}}", str(retained_count))
            .replace("{{BATCH_SUMMARIES}}", "\n\n".join(batch_summaries).strip() or "无")
            .replace("{{SOURCES}}", "\n".join(source_lines).strip() or "无")
        )

    def _extract_signal_blocks(self, draft_report: str) -> List[str]:
        signal_lines: List[str] = []
        in_signal_section = False

        for raw_line in draft_report.splitlines():
            stripped = raw_line.strip()
            if stripped.startswith("## "):
                in_signal_section = stripped.startswith("## 关键信号")
                continue
            if not in_signal_section:
                continue
            signal_lines.append(raw_line.rstrip())

        blocks = self._split_signal_blocks(signal_lines)
        if blocks:
            return blocks

        fallback_text = draft_report.strip()
        if fallback_text:
            return [fallback_text]
        return []

    def _split_signal_blocks(self, signal_lines: Sequence[str]) -> List[str]:
        trimmed_lines = list(self._trim_blank_lines(signal_lines))
        if not trimmed_lines:
            return []

        blocks: List[List[str]] = []
        current_block: List[str] = []
        has_explicit_headings = any(
            line.strip().startswith("### ") for line in trimmed_lines if line.strip()
        )

        for raw_line in trimmed_lines:
            stripped = raw_line.strip()
            if has_explicit_headings and stripped.startswith("### "):
                if current_block:
                    blocks.append(current_block)
                current_block = [stripped]
                continue
            current_block.append(raw_line)

        if current_block:
            blocks.append(current_block)

        normalized_blocks = [
            "\n".join(self._trim_blank_lines(block)).strip()
            for block in blocks
            if any(line.strip() for line in block)
        ]
        return [block for block in normalized_blocks if block]

    def _trim_blank_lines(self, lines: Sequence[str]) -> List[str]:
        start = 0
        end = len(lines)
        while start < end and not lines[start].strip():
            start += 1
        while end > start and not lines[end - 1].strip():
            end -= 1
        return list(lines[start:end])

    def _build_fallback_batch_summary(self, batch: Sequence[SemanticSearchMatch]) -> str:
        lines = []
        for match in batch[:5]:
            item = match.item
            url = getattr(item, "url", None)
            url_text = url if url else "no url"
            lines.append(f"- {item.title} [{item.source_name}] ({url_text})")
        return "\n".join(lines)

    def _build_fallback_final_summary(self, retained_matches: Sequence[SemanticSearchMatch]) -> str:
        top_matches = list(retained_matches[:5])
        signal_blocks = []
        for index, match in enumerate(top_matches, start=1):
            item = match.item
            if hasattr(item, "published_at"):
                publish_time = item.published_at or item.collected_at
                time_str = publish_time.isoformat() if publish_time else "无时间"
            else:
                time_str = item.publish_time.isoformat()
            url = getattr(item, "url", None)
            url_text = url if url else "no url"
            signal_blocks.extend(
                [
                    f"### 信号 {index}",
                    (f"{item.source_name} 在 {time_str} " f"提到：{item.title}"),
                    f"来源：[{item.source_name}]({url_text})",
                    "",
                ]
            )
        return "\n".join(["## 关键信号", "", *signal_blocks]).strip()

    def _load_prompt(self, path: Path) -> str:
        return load_prompt_text(path)

    def _llm_complete(
        self,
        messages: Sequence[Dict[str, str]],
        response_format: Optional[Dict[str, str]] = None,
    ) -> str:
        if self.client is None:
            raise RuntimeError("LLM client is unavailable")

        sanitized_messages = [self._sanitize_llm_message(message) for message in messages]
        thinking_level = self.model_runtime.options.get("thinking_level") or "high"
        thinking_fields = build_thinking_request_fields(
            self.model_runtime.provider_name, thinking_level
        )
        web_search = self.model_runtime.provider.web_search
        use_web_search = web_search != "none" and response_format is None
        params: Dict[str, Any] = {
            "model": self.model_runtime.name,
            "messages": sanitized_messages,
            "temperature": self.llm_config.temperature,
        }
        if response_format is not None:
            params["response_format"] = response_format
        if "thinking" in thinking_fields:
            params["extra_body"] = thinking_fields
        elif "reasoning_effort" in thinking_fields:
            params["reasoning_effort"] = thinking_fields["reasoning_effort"]

        try:
            if use_web_search and web_search == "grok":
                return self._complete_grok_with_search(params, thinking_fields)
            if use_web_search and web_search == "deepseek":
                params["tools"] = [{"type": "deepseek_web_search"}]
                params.pop("response_format", None)
            elif use_web_search and web_search == "kimi":
                params["tools"] = [
                    {"type": "builtin_function", "function": {"name": "$web_search"}}
                ]
                return self._complete_kimi_with_search(params)
            response = self.client.chat.completions.create(**params)
        except Exception as exc:
            self._log_llm_request_failure(params=params, exc=exc)
            raise
        return str(response.choices[0].message.content or "")

    def _complete_grok_with_search(
        self, params: Dict[str, Any], thinking_fields: Dict[str, Any]
    ) -> str:
        response = self.client.responses.create(
            model=params["model"],
            input=params["messages"],
            temperature=params["temperature"],
            tools=[{"type": "web_search"}, {"type": "x_search"}],
            reasoning=thinking_fields.get("reasoning") or {"effort": "high"},
        )
        texts: List[str] = []
        for output_item in getattr(response, "output", []) or []:
            if getattr(output_item, "type", None) != "message":
                continue
            for content_item in getattr(output_item, "content", []) or []:
                text = getattr(content_item, "text", None)
                if text:
                    texts.append(text)
        return "\n".join(texts)

    def _complete_kimi_with_search(self, params: Dict[str, Any]) -> str:
        messages = list(params["messages"])
        response = None
        for _ in range(3):
            response = self.client.chat.completions.create(**{**params, "messages": messages})
            message = response.choices[0].message
            tool_calls = getattr(message, "tool_calls", None)
            if not tool_calls:
                return str(message.content or "")
            messages.append(
                {
                    "role": "assistant",
                    "content": message.content or "",
                    "tool_calls": [tool_call.model_dump() for tool_call in tool_calls],
                }
            )
            for tool_call in tool_calls:
                function_obj = getattr(tool_call, "function", None)
                arguments = getattr(function_obj, "arguments", "") or ""
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "name": getattr(function_obj, "name", "$web_search"),
                        "content": arguments,
                    }
                )
        if response is None:
            return ""
        return str(response.choices[0].message.content or "")

    def _sanitize_llm_message(self, message: Dict[str, str]) -> Dict[str, str]:
        sanitized = dict(message)
        if "content" in sanitized:
            sanitized["content"] = self._sanitize_prompt_text(sanitized["content"])
        return sanitized

    def _sanitize_prompt_text(self, value: str) -> str:
        chars: List[str] = []
        for char in str(value or ""):
            category = unicodedata.category(char)
            if char == "\u00a0":
                chars.append(" ")
            elif char == "\r":
                chars.append("\n")
            elif char in {"\n", "\t"}:
                chars.append(char)
            elif char == "\ufffd" or category in {"Cf", "Cs"} or category == "Cc":
                continue
            else:
                chars.append(char)
        return "".join(chars)

    def _log_llm_request_failure(self, *, params: Dict[str, Any], exc: Exception) -> None:
        messages = params.get("messages") or []
        message_summaries = []
        total_content_chars = 0
        preview_chars = 2000

        for message in messages:
            content = str(message.get("content") or "") if isinstance(message, dict) else ""
            total_content_chars += len(content)
            preview = content[:preview_chars]
            if len(content) > preview_chars:
                preview = f"{preview}... [truncated]"
            message_summaries.append(
                {
                    "role": message.get("role") if isinstance(message, dict) else None,
                    "content_chars": len(content),
                    "content_preview": preview,
                    "content_repr_preview": repr(content[:preview_chars]),
                    "text_anomalies": self._summarize_text_anomalies(content),
                }
            )

        request_summary = {
            "model": params.get("model"),
            "temperature": params.get("temperature"),
            "response_format": params.get("response_format"),
            "message_count": len(messages),
            "total_content_chars": total_content_chars,
            "messages": message_summaries,
        }
        self.logger.warning(
            "语义搜索LLM请求失败，请求详情=%s，错误=%s",
            json.dumps(request_summary, ensure_ascii=False),
            exc,
        )

    def _summarize_text_anomalies(self, content: str) -> Dict[str, Any]:
        control_chars: Dict[str, int] = {}
        format_chars: Dict[str, int] = {}
        surrogate_chars: Dict[str, int] = {}
        replacement_char_count = 0

        for char in content:
            codepoint = ord(char)
            category = unicodedata.category(char)
            key = f"U+{codepoint:04X}"

            if char == "\ufffd":
                replacement_char_count += 1
            elif category == "Cc" and char not in {"\n", "\r", "\t"}:
                control_chars[key] = control_chars.get(key, 0) + 1
            elif category == "Cf":
                format_chars[key] = format_chars.get(key, 0) + 1
            elif category == "Cs":
                surrogate_chars[key] = surrogate_chars.get(key, 0) + 1

        return {
            "control_chars_excluding_newline_tab": control_chars,
            "format_chars": format_chars,
            "surrogate_chars": surrogate_chars,
            "replacement_char_count": replacement_char_count,
        }

    def _build_client(self, runtime: ResolvedModelRuntime, api_key: str):
        if OpenAI is None:
            raise RuntimeError("openai package is not installed")

        default_headers = dict(runtime.provider.default_headers)

        return build_logged_openai_client(
            api_key=api_key,
            base_url=runtime.provider.base_url,
            default_headers=default_headers or None,
        )
