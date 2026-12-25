"""Helpers for SEC filing index listings and exhibit URLs."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urljoin

from .edgar_client import accession_directory_url

XBRL_SKIP_SUFFIXES = (
    "_cal.xml",
    "_def.xml",
    "_lab.xml",
    "_pre.xml",
    "filingsummary.xml",
)


def index_items(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return the document entries from an Archives `index.json` payload."""
    directory = payload.get("directory") or {}
    items = directory.get("item") or []
    if isinstance(items, dict):
        return [items]
    return [item for item in items if isinstance(item, dict) and item.get("name")]


def document_url(cik: str, accession_number: str, filename: str) -> str:
    """Join an accession directory with a listed document name."""
    return urljoin(accession_directory_url(cik, accession_number), filename.lstrip("/"))


def find_xbrl_instance_name(items: Sequence[Dict[str, Any]]) -> Optional[str]:
    """Pick the XBRL instance document from a filing index."""
    names = [str(item.get("name") or "") for item in items]
    htm_xml = [name for name in names if name.lower().endswith("_htm.xml")]
    if htm_xml:
        return htm_xml[0]
    for name in names:
        lowered = name.lower()
        if not lowered.endswith(".xml"):
            continue
        if any(lowered.endswith(suffix) for suffix in XBRL_SKIP_SUFFIXES):
            continue
        if "form4" in lowered or "form144" in lowered or "primary_doc" in lowered:
            continue
        return name
    return None


def find_ownership_xml_name(items: Sequence[Dict[str, Any]], form_hint: str) -> Optional[str]:
    """Pick the ownership XML document for Form 4 or Form 144."""
    xml_names = [
        str(item.get("name") or "")
        for item in items
        if str(item.get("name") or "").lower().endswith(".xml")
    ]
    hint = form_hint.lower().replace("/", "")
    for name in xml_names:
        lowered = name.lower()
        if hint in lowered.replace("/", "") or "primary_doc" in lowered:
            return name
    return xml_names[0] if xml_names else None


def earnings_exhibit_names(items: Sequence[Dict[str, Any]]) -> List[str]:
    """Return EX-99 exhibit filenames that may contain an earnings release."""
    selected: List[str] = []
    for item in items:
        name = str(item.get("name") or "")
        lowered = name.lower()
        description = str(item.get("description") or item.get("type") or "").upper()
        if not lowered.endswith((".htm", ".html", ".txt")):
            continue
        if (
            "ex-99" in lowered
            or "ex99" in lowered
            or "exhibit99" in lowered
            or description.startswith("EX-99")
            or "EARNINGS" in description
            or "PRESS RELEASE" in description
        ):
            selected.append(name)
    selected.sort(key=_exhibit_sort_key)
    return selected


def _exhibit_sort_key(name: str) -> tuple:
    lowered = name.lower()
    if "ex-99.1" in lowered or "ex991" in lowered or "exhibit991" in lowered:
        return (0, lowered)
    return (1, lowered)
