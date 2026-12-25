"""Extract narrative filing sections with the edgartools HTML parser."""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Dict, Optional

from edgar.documents import ParserConfig, parse_html

from .forms import base_form_type

logger = logging.getLogger(__name__)

ITEM_3D_PATTERN = re.compile(
    r"(?:^|\n)\s*(?:item\s+)?3\s*[\.:]?\s*d[\.:]?\s*risk factors.*",
    re.IGNORECASE | re.DOTALL,
)


def text_hash(text: str) -> str:
    """Return a stable SHA-256 hash for extracted section text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def extract_periodic_sections(html: str, form_type: str) -> Dict[str, str]:
    """Extract `risk_factors` and `mda` text from a periodic report.

    10-K uses Item 1A and Item 7. 10-Q uses Part II Item 1A and Part I Item 2.
    20-F uses Item 3 (preferring Item 3.D) and Item 5. Full HTML is discarded.
    """
    base = base_form_type(form_type)
    document = parse_html(html, ParserConfig(form=base))
    sections = document.sections
    extracted: Dict[str, str] = {}
    if base == "10-K":
        _store(extracted, "risk_factors", _section_text(sections, "risk_factors"))
        _store(extracted, "mda", _section_text(sections, "mda"))
    elif base == "10-Q":
        _store(extracted, "risk_factors", _section_text(sections, "part_ii_item_1a"))
        _store(extracted, "mda", _section_text(sections, "part_i_item_2"))
    elif base == "20-F":
        item3 = _section_text(sections, "item_3")
        _store(extracted, "risk_factors", _twentyf_risk_factors(item3))
        _store(extracted, "mda", _section_text(sections, "item_5"))
    return extracted


def html_to_text(html: str) -> str:
    """Convert filing HTML to plain text without keeping the original markup."""
    document = parse_html(html)
    return str(document.text() or "").strip()


def looks_like_earnings_release(text: str) -> bool:
    """Return True when 6-K cover text or an exhibit reads like an earnings release."""
    lowered = text.lower()
    markers = (
        "earnings",
        "financial results",
        "results of operations",
        "quarterly results",
        "unaudited financial",
    )
    return any(marker in lowered for marker in markers)


def _section_text(sections: object, key: str) -> Optional[str]:
    try:
        section = sections.get(key)  # type: ignore[attr-defined]
    except Exception:
        logger.debug("Section lookup failed for %s", key, exc_info=True)
        return None
    if section is None:
        return None
    text_attr = getattr(section, "text", None)
    text = text_attr() if callable(text_attr) else text_attr
    cleaned = str(text or "").strip()
    return cleaned or None


def _twentyf_risk_factors(item3: Optional[str]) -> Optional[str]:
    if not item3:
        return None
    match = ITEM_3D_PATTERN.search(item3)
    if match:
        return match.group(0).strip()
    return item3


def _store(target: Dict[str, str], key: str, value: Optional[str]) -> None:
    if value:
        target[key] = value
