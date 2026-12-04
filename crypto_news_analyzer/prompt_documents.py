"""Prompt files in ``prompts/`` plus database copies edited from the console.

Analysis and semantic search read a saved copy when one exists. Otherwise they
read the file shipped with the repository.
"""

from __future__ import annotations

import logging
import re
import threading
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


def prompt_views(prompts_dir: Path, saved: Dict[str, str]) -> List[Dict[str, Any]]:
    """Merge files with saved bodies for the console page."""
    views = []
    for path in list_prompt_files(prompts_dir):
        file_body = path.read_text(encoding="utf-8")
        saved_body = saved.get(path.name)
        views.append(
            {
                "name": path.name,
                "title": prompt_title(path.name),
                "body": file_body if saved_body is None else saved_body,
                "customized": saved_body is not None and saved_body != file_body,
            }
        )
    return views
