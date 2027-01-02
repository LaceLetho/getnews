"""Prompt files in ``prompts/`` plus database copies edited from the console.

Analysis and semantic search read a saved copy when one exists. Otherwise they
read the file shipped with the repository.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

logger = logging.getLogger(__name__)

PROMPT_NAME_PATTERN = re.compile(r"^[a-z0-9_]+\.md$")
MAX_PROMPT_CHARS = 200_000
PROMPT_TITLES = {
    "analysis_prompt.md": "新闻分析",
    "market_summary_prompt.md": "市场快照",
    "semantic_search_query_planner.md": "语义搜索 · 查询规划",
    "semantic_search_report.md": "语义搜索 · 结果报告",
}
PROMPT_ORDER = list(PROMPT_TITLES)

_reader_lock = threading.Lock()
_reader: Optional[Callable[[str], Optional[str]]] = None

ANALYSIS_PROMPT_NAME = "analysis_prompt.md"
NEW_SCREENING_CONTRACT = """# Screening Contract
优先剔除明确噪音、合并重复报道，并保留有事实支持的潜在重要进展。
用户提示词中的新闻观察名单用于重点关注，不是排除条件。名单外但有事实支持的重要进展仍应保留。
用户提示词中的 Market Alerts 只可提高相关消息的优先级，不得据此推断新闻与价格变动之间的因果关系。
输出 JSON 时保留 category、title、body、source、tick。不要输出评分字段，也不要输出 time。
`source` 填写消息编号列表，`tick` 填写关联代码。
"""
_WATCHLIST_HEADING = re.compile(r"^#\s*科技股观察名单\s*$", re.MULTILINE)
_NEXT_HEADING = re.compile(r"^#\s+\S+", re.MULTILINE)
_SURPRISE_SCORE_LINE = re.compile(
    r'^[ \t]*"surprise_score"\s*:\s*"[^"]*"\s*,?\s*\n',
    re.MULTILINE,
)
_SURPRISE_SCORE_JSON_LINE = re.compile(
    r'^[ \t]*"surprise_score"\s*:\s*[^,\n]+,?\s*\n',
    re.MULTILINE,
)
_CONFLICTING_LINE_PATTERNS = (
    re.compile(r"^.*宁缺毋滥.*$", re.MULTILINE),
    re.compile(r"^.*丢弃没有超出预期的消息.*$", re.MULTILINE),
    re.compile(r"^.*收录标准见 \[科技股观察名单\]。?\s*$", re.MULTILINE),
    re.compile(r"^.*超出预期的程度.*$", re.MULTILINE),
)
_UNRESOLVED_MARKERS = (
    "科技股观察名单",
    "surprise_score",
    "weight_score",
    "丢弃没有超出预期的消息",
    "宁缺毋滥",
    "超出预期的程度",
)
_NEW_CONTRACT_MARKERS = ("重点关注", "不是排除", "Market Alerts")


@dataclass(frozen=True)
class AnalysisPromptOverlay:
    """Effective analysis prompt after load-time compatibility overlay."""

    text: str
    needs_review: bool


class UnknownPromptError(ValueError):
    """The requested name is not a prompt file in the prompts directory."""


class PromptValidationError(ValueError):
    """The submitted prompt text cannot be stored."""


def prompts_directory() -> Path:
    """Repository ``prompts`` directory next to this package."""
    return Path(__file__).resolve().parents[1] / "prompts"


def is_prompt_name(name: str) -> bool:
    return bool(PROMPT_NAME_PATTERN.fullmatch(name))


def prompt_title(name: str) -> str:
    return PROMPT_TITLES.get(name, name)


def list_prompt_files(prompts_dir: Path) -> List[Path]:
    """Markdown prompts in display order. Names that are not simple filenames are skipped."""
    if not prompts_dir.is_dir():
        return []
    files = [
        path for path in prompts_dir.glob("*.md") if path.is_file() and is_prompt_name(path.name)
    ]
    rank = {name: index for index, name in enumerate(PROMPT_ORDER)}
    return sorted(files, key=lambda path: (rank.get(path.name, len(rank)), path.name))


def resolve_prompt_file(prompts_dir: Path, name: str) -> Path:
    """Return the prompt file or raise when the name is not one of those files."""
    if not is_prompt_name(name):
        raise UnknownPromptError("未知的提示词")
    root = prompts_dir.resolve()
    path = (root / name).resolve()
    if path.parent != root or not path.is_file():
        raise UnknownPromptError("未知的提示词")
    return path


def validate_prompt_body(body: str) -> str:
    if not body.strip():
        raise PromptValidationError("提示词不能为空")
    if len(body) > MAX_PROMPT_CHARS:
        raise PromptValidationError("提示词过长")
    return body


def bind_prompt_documents(data_manager: Any) -> None:
    """Make later ``load_prompt_text`` calls prefer rows saved by the console."""

    def reader(name: str) -> Optional[str]:
        return data_manager.get_prompt_document(name)

    global _reader
    with _reader_lock:
        _reader = reader


def unbind_prompt_documents() -> None:
    """Drop the process-wide reader. Tests use this to avoid leaking a database."""
    global _reader
    with _reader_lock:
        _reader = None


def prompt_override_active() -> bool:
    with _reader_lock:
        return _reader is not None


def load_prompt_text(path: Union[str, Path]) -> str:
    """Return the saved prompt for this filename, otherwise the file contents."""
    prompt_path = Path(path)
    with _reader_lock:
        reader = _reader
    if reader is not None and is_prompt_name(prompt_path.name):
        try:
            saved = reader(prompt_path.name)
        except Exception:
            logger.warning("读取已保存提示词失败，改用文件 %s", prompt_path.name, exc_info=True)
            saved = None
        if isinstance(saved, str) and saved.strip():
            return saved
    return prompt_path.read_text(encoding="utf-8")


def overlay_analysis_prompt(body: str) -> AnalysisPromptOverlay:
    """Replace known old watchlist, score, and screening instructions at load time.

    The stored original is left unchanged. Unrecognized custom templates keep
    their content, gain the new screening contract, and are marked for review.
    """
    original = body if isinstance(body, str) else ""
    text = original
    replaced_known_section = False

    watchlist_match = _WATCHLIST_HEADING.search(text)
    if watchlist_match:
        start = watchlist_match.start()
        next_heading = _NEXT_HEADING.search(text, watchlist_match.end())
        end = next_heading.start() if next_heading else len(text)
        replacement = (
            "# News Watchlist\n"
            "运行时注入的新闻观察名单用于重点关注，不是排除条件。"
            "名单外但有事实支持的重要进展仍应保留。\n\n"
        )
        text = text[:start] + replacement + text[end:]
        replaced_known_section = True

    updated, score_subs = _SURPRISE_SCORE_LINE.subn("", text)
    if score_subs:
        text = updated
        replaced_known_section = True
    updated, score_subs = _SURPRISE_SCORE_JSON_LINE.subn("", text)
    if score_subs:
        text = updated
        replaced_known_section = True

    for pattern in _CONFLICTING_LINE_PATTERNS:
        updated, count = pattern.subn("", text)
        if count:
            text = updated
            replaced_known_section = True

    text = re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"
    unresolved = any(marker in text for marker in _UNRESOLVED_MARKERS)
    has_new_contract = all(marker in text for marker in _NEW_CONTRACT_MARKERS)
    looks_like_analysis_prompt = "# Category Definitions" in text and "# Output Format" in text

    needs_review = unresolved or (
        not has_new_contract and not (replaced_known_section and looks_like_analysis_prompt)
    )
    if (unresolved or not has_new_contract) and NEW_SCREENING_CONTRACT.strip() not in text:
        text = text.rstrip() + "\n\n" + NEW_SCREENING_CONTRACT

    if needs_review:
        logger.warning("分析提示词含有无法可靠识别的旧段落，已追加新版筛选契约，需在 Console 复核")

    return AnalysisPromptOverlay(text=text, needs_review=needs_review)


def inspect_analysis_prompt(body: str) -> AnalysisPromptOverlay:
    """Return the overlay result used by analysis and Console review."""
    return overlay_analysis_prompt(body)


def load_effective_analysis_prompt(path: Union[str, Path]) -> str:
    """Load the stored analysis template and apply the compatibility overlay."""
    return overlay_analysis_prompt(load_prompt_text(path)).text


def prompt_views(prompts_dir: Path, saved: Dict[str, str]) -> List[Dict[str, Any]]:
    """Merge files with saved bodies for the console page."""
    views = []
    for path in list_prompt_files(prompts_dir):
        file_body = path.read_text(encoding="utf-8")
        saved_body = saved.get(path.name)
        body = file_body if saved_body is None else saved_body
        needs_review = False
        if path.name == ANALYSIS_PROMPT_NAME:
            needs_review = inspect_analysis_prompt(body).needs_review
        views.append(
            {
                "name": path.name,
                "title": prompt_title(path.name),
                "body": body,
                "customized": saved_body is not None and saved_body != file_body,
                "needs_review": needs_review,
            }
        )
    return views
