"""Diff periodic-report risk sections with TF-IDF recall and rapidfuzz ranking.

This module reads stored `filing_sections.risk_factors` text for 10-K, 10-Q,
and 20-F filings. It does not download SEC documents, compare consensus, or
wire into the ingestion loop.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import AbstractSet, Any, Dict, List, Optional, Sequence, Tuple

from rapidfuzz import fuzz
from sklearn.feature_extraction.text import TfidfVectorizer  # type: ignore[import-untyped]
from sklearn.metrics.pairwise import cosine_similarity  # type: ignore[import-untyped]

from ..storage.filing_repository import FilingRepository
from .forms import base_form_type

logger = logging.getLogger(__name__)

PERIODIC_FORMS = frozenset({"10-K", "10-Q", "20-F"})
RISK_SECTION_KEY = "risk_factors"
BASELINE_SAME_FORM = "prior_same_form"
BASELINE_LATEST_10K = "latest_10k"
STATUS_COMPLETE = "complete"
STATUS_NO_BASELINE = "no_baseline"
STATUS_MISSING_SECTION = "missing_section"

TFIDF_RECALL_THRESHOLD = 0.08
UNCHANGED_SCORE = 92.0
CHANGED_SCORE = 70.0
SKELETON_SCORE = 96.0
MIN_PARAGRAPH_CHARS = 40

NO_MATERIAL_CHANGE_PATTERN = re.compile(
    r"no material changes?(?:\s+\w+){0,8}\s+(?:from|to|in)\s+" r"(?:the\s+)?risk factors",
    re.IGNORECASE,
)
NUMBER_PATTERN = re.compile(r"\d[\d,]*(?:\.\d+)?%?")
WHITESPACE_PATTERN = re.compile(r"\s+")
BOILERPLATE_PATTERNS = (
    re.compile(r"^table of contents\.?$", re.IGNORECASE),
    re.compile(r"^item\s+1a\.?\s*risk factors\.?$", re.IGNORECASE),
    re.compile(r"^part\s+ii[\s\-–]*item\s+1a\.?\s*risk factors\.?$", re.IGNORECASE),
    re.compile(r"^(?:item\s+)?3\s*[\.:]?\s*d\.?\s*risk factors\.?$", re.IGNORECASE),
    re.compile(r"^risk factors\.?$", re.IGNORECASE),
    re.compile(r"^form\s+10-[kq]\b.*$", re.IGNORECASE),
    re.compile(r"^\d+$"),
    re.compile(r"^page\s+\d+", re.IGNORECASE),
)
FORWARD_LOOKING_PATTERN = re.compile(
    r"forward[- ]looking statements",
    re.IGNORECASE,
)
PSLRA_PATTERN = re.compile(
    r"private securities litigation reform act",
    re.IGNORECASE,
)


@dataclass
class RiskDiffRoundResult:
    """Counts from one risk-diff pass over processed periodic filings."""

    stored: int = 0
    skipped: int = 0
    failed: int = 0
    stored_accessions: List[str] = field(default_factory=list)
    failed_accessions: List[str] = field(default_factory=list)


class RiskDiffer:
    """Compare stored risk-factor sections and persist paragraph diffs."""

    def __init__(self, repository: FilingRepository):
        self._repository = repository

    def diff_processed_filings(self) -> RiskDiffRoundResult:
        """Diff processed 10-K, 10-Q, and 20-F filings. One failure does not stop others."""
        result = RiskDiffRoundResult()
        filings = [
            filing
            for filing in self._repository.list_filings_by_status("processed")
            if base_form_type(str(filing["form_type"])) in PERIODIC_FORMS
        ]
        for filing in filings:
            accession = str(filing["accession_number"])
            try:
                self.diff_filing(filing)
                result.stored += 1
                result.stored_accessions.append(accession)
            except Exception as exc:
                result.failed += 1
                result.failed_accessions.append(accession)
                logger.exception(
                    "Failed to diff risk factors ticker=%s accession=%s: %s",
                    filing.get("ticker"),
                    accession,
                    exc,
                )
        return result

    def diff_filing(self, filing: Dict[str, Any]) -> Dict[str, Any]:
        """Build and store the risk diff for one processed periodic filing."""
        form_type = str(filing["form_type"])
        base = base_form_type(form_type)
        if base not in PERIODIC_FORMS:
            raise ValueError(f"Risk diffs are only stored for periodic forms, not {form_type}")

        accession = str(filing["accession_number"])
        ticker = str(filing["ticker"]).upper()
        current_section = self._repository.get_section(accession, RISK_SECTION_KEY)
        current_text = "" if current_section is None else str(current_section.get("text") or "")

        baseline = self._select_baseline(filing, current_text)
        if baseline is None:
            payload = _empty_payload(
                ticker=ticker,
                form_type=form_type,
                accession=accession,
                status=STATUS_NO_BASELINE,
            )
            self._repository.upsert_risk_diff(payload)
            logger.info(
                "Stored risk diff ticker=%s accession=%s status=%s",
                ticker,
                accession,
                STATUS_NO_BASELINE,
            )
            return payload

        prior_filing, baseline_kind = baseline
        prior_accession = str(prior_filing["accession_number"])
        prior_section = self._repository.get_section(prior_accession, RISK_SECTION_KEY)
        prior_text = "" if prior_section is None else str(prior_section.get("text") or "")
        if base in {"10-K", "20-F"} and not current_text.strip():
            payload = {
                "ticker": ticker,
                "form_type": form_type,
                "current_accession": accession,
                "prior_accession": prior_accession,
                "added": [],
                "removed": [],
                "changed": [],
                "unchanged_count": 0,
                "baseline_kind": baseline_kind,
                "status": STATUS_MISSING_SECTION,
            }
            self._repository.upsert_risk_diff(payload)
            logger.info(
                "Stored risk diff ticker=%s accession=%s status=%s",
                ticker,
                accession,
                STATUS_MISSING_SECTION,
            )
            return payload
        treat_as_unchanged = base == "10-Q" and _quarter_has_no_restated_risks(current_text)

        if treat_as_unchanged:
            prior_paragraphs = split_risk_paragraphs(prior_text)
            payload = {
                "ticker": ticker,
                "form_type": form_type,
                "current_accession": accession,
                "prior_accession": prior_accession,
                "added": [],
                "removed": [],
                "changed": [],
                "unchanged_count": len(prior_paragraphs),
                "baseline_kind": baseline_kind,
                "status": STATUS_COMPLETE,
            }
        else:
            diff = diff_risk_paragraphs(
                split_risk_paragraphs(prior_text),
                split_risk_paragraphs(current_text),
            )
            payload = {
                "ticker": ticker,
                "form_type": form_type,
                "current_accession": accession,
                "prior_accession": prior_accession,
                "added": diff["added"],
                "removed": diff["removed"],
                "changed": diff["changed"],
                "unchanged_count": diff["unchanged_count"],
                "baseline_kind": baseline_kind,
                "status": STATUS_COMPLETE,
            }

        self._repository.upsert_risk_diff(payload)
        logger.info(
            "Stored risk diff ticker=%s accession=%s baseline=%s added=%s removed=%s changed=%s",
            ticker,
            accession,
            baseline_kind,
            len(payload["added"]),
            len(payload["removed"]),
            len(payload["changed"]),
        )
        return payload

    def _select_baseline(
        self,
        filing: Dict[str, Any],
        current_text: str,
    ) -> Optional[Tuple[Dict[str, Any], str]]:
        """Return `(prior_filing, baseline_kind)` or None when there is no baseline."""
        base = base_form_type(str(filing["form_type"]))
        prior_same = self._latest_prior_filing(filing, {base})
        if base != "10-Q":
            if prior_same is None:
                return None
            return prior_same, BASELINE_SAME_FORM

        use_10k = (not current_text.strip()) or is_no_material_change(current_text)
        if use_10k:
            latest_10k = self._latest_prior_filing(filing, {"10-K"})
            if latest_10k is None:
                return None
            return latest_10k, BASELINE_LATEST_10K
        if prior_same is None:
            return None
        return prior_same, BASELINE_SAME_FORM

    def _latest_prior_filing(
        self,
        filing: Dict[str, Any],
        form_bases: AbstractSet[str],
    ) -> Optional[Dict[str, Any]]:
        ticker = str(filing["ticker"])
        current_accession = str(filing["accession_number"])
        current_filed_at = str(filing.get("filed_at") or "")
        wanted = {base_form_type(form) for form in form_bases}
        candidates: List[Dict[str, Any]] = []
        for prior in self._repository.list_filings_for_ticker(ticker, "processed"):
            if str(prior["accession_number"]) == current_accession:
                continue
            if base_form_type(str(prior["form_type"])) not in wanted:
                continue
            prior_filed_at = str(prior.get("filed_at") or "")
            if prior_filed_at > current_filed_at:
                continue
            if (
                prior_filed_at == current_filed_at
                and str(prior["accession_number"]) >= current_accession
            ):
                continue
            section = self._repository.get_section(str(prior["accession_number"]), RISK_SECTION_KEY)
            if section is None or not str(section.get("text") or "").strip():
                continue
            candidates.append(prior)
        if not candidates:
            return None
        candidates.sort(
            key=lambda row: (str(row.get("filed_at") or ""), str(row["accession_number"]))
        )
        return candidates[-1]


def is_no_material_change(text: str) -> bool:
    """Return True when a 10-Q risk section says there is no material change."""
    return bool(NO_MATERIAL_CHANGE_PATTERN.search(text or ""))


def _quarter_has_no_restated_risks(text: str) -> bool:
    """Return True when a 10-Q omitted Item 1A or only disclosed no material change."""
    if not (text or "").strip():
        return True
    if not is_no_material_change(text):
        return False
    sentences = re.split(r"(?<=[.!?])\s+", text)
    leftover = [
        sentence.strip()
        for sentence in sentences
        if sentence.strip()
        and not is_no_material_change(sentence)
        and not _is_boilerplate(sentence.strip())
        and len(sentence.strip()) >= 80
    ]
    return not leftover


def _empty_payload(
    *,
    ticker: str,
    form_type: str,
    accession: str,
    status: str,
) -> Dict[str, Any]:
    return {
        "ticker": ticker,
        "form_type": form_type,
        "current_accession": accession,
        "prior_accession": None,
        "added": [],
        "removed": [],
        "changed": [],
        "unchanged_count": 0,
        "baseline_kind": None,
        "status": status,
    }


def split_risk_paragraphs(text: str) -> List[str]:
    """Split a risk section into paragraphs and drop boilerplate."""
    if not text:
        return []
    chunks = re.split(r"\n\s*\n|\n", text.replace("\r\n", "\n"))
    paragraphs: List[str] = []
    seen = set()
    for chunk in chunks:
        cleaned = WHITESPACE_PATTERN.sub(" ", chunk).strip()
        if not cleaned or _is_boilerplate(cleaned):
            continue
        if len(cleaned) < MIN_PARAGRAPH_CHARS:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        paragraphs.append(cleaned)
    return paragraphs


def diff_risk_paragraphs(
    prior_paragraphs: Sequence[str],
    current_paragraphs: Sequence[str],
) -> Dict[str, Any]:
    """Return added, removed, and changed paragraphs between two risk sections."""
    prior = list(prior_paragraphs)
    current = list(current_paragraphs)
    used_prior = set()
    used_current = set()
    unchanged_count = 0
    changed: List[Dict[str, str]] = []

    prior_index = {_normalize(paragraph): index for index, paragraph in enumerate(prior)}
    for current_index, paragraph in enumerate(current):
        match_index = prior_index.get(_normalize(paragraph))
        if match_index is None or match_index in used_prior:
            continue
        used_prior.add(match_index)
        used_current.add(current_index)
        unchanged_count += 1

    remaining_prior = [index for index in range(len(prior)) if index not in used_prior]
    remaining_current = [index for index in range(len(current)) if index not in used_current]
    for prior_index_value, current_index in _match_remaining(
        prior,
        current,
        remaining_prior,
        remaining_current,
    ):
        prior_text = prior[prior_index_value]
        current_text = current[current_index]
        score = _rank_score(prior_text, current_text)
        used_prior.add(prior_index_value)
        used_current.add(current_index)
        if score >= UNCHANGED_SCORE or _is_number_only_tweak(prior_text, current_text):
            unchanged_count += 1
            continue
        if score >= CHANGED_SCORE:
            changed.append({"from": prior_text, "to": current_text})
            continue
        used_prior.remove(prior_index_value)
        used_current.remove(current_index)

    added = [current[index] for index in range(len(current)) if index not in used_current]
    removed = [prior[index] for index in range(len(prior)) if index not in used_prior]
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "unchanged_count": unchanged_count,
    }


def _match_remaining(
    prior: Sequence[str],
    current: Sequence[str],
    remaining_prior: Sequence[int],
    remaining_current: Sequence[int],
) -> List[Tuple[int, int]]:
    if not remaining_prior or not remaining_current:
        return []

    prior_texts = [prior[index] for index in remaining_prior]
    current_texts = [current[index] for index in remaining_current]
    cosine = _tfidf_cosine(current_texts, prior_texts)
    ranked: List[Tuple[float, int, int]] = []
    for current_offset, current_index in enumerate(remaining_current):
        recalled = False
        for prior_offset, prior_index in enumerate(remaining_prior):
            similarity = float(cosine[current_offset][prior_offset])
            if similarity < TFIDF_RECALL_THRESHOLD:
                continue
            recalled = True
            ranked.append(
                (
                    _rank_score(prior[prior_index], current[current_index]),
                    prior_index,
                    current_index,
                )
            )
        if not recalled:
            for prior_index in remaining_prior:
                ranked.append(
                    (
                        _rank_score(prior[prior_index], current[current_index]),
                        prior_index,
                        current_index,
                    )
                )

    ranked.sort(key=lambda item: item[0], reverse=True)
    assigned_prior = set()
    assigned_current = set()
    matches: List[Tuple[int, int]] = []
    for score, prior_index, current_index in ranked:
        if score < CHANGED_SCORE:
            break
        if prior_index in assigned_prior or current_index in assigned_current:
            continue
        assigned_prior.add(prior_index)
        assigned_current.add(current_index)
        matches.append((prior_index, current_index))
    return matches


def _tfidf_cosine(current_texts: Sequence[str], prior_texts: Sequence[str]) -> List[List[float]]:
    corpus = list(current_texts) + list(prior_texts)
    try:
        vectorizer = TfidfVectorizer(ngram_range=(1, 2), min_df=1)
        matrix = vectorizer.fit_transform(corpus)
    except ValueError:
        return [[0.0 for _ in prior_texts] for _ in current_texts]
    current_matrix = matrix[: len(current_texts)]
    prior_matrix = matrix[len(current_texts) :]
    similarities = cosine_similarity(current_matrix, prior_matrix)
    return [[float(value) for value in row] for row in similarities.tolist()]


def _rank_score(left: str, right: str) -> float:
    return max(float(fuzz.ratio(left, right)), float(fuzz.token_sort_ratio(left, right)))


def _is_number_only_tweak(prior_text: str, current_text: str) -> bool:
    prior_skeleton = _number_skeleton(prior_text)
    current_skeleton = _number_skeleton(current_text)
    if prior_skeleton == current_skeleton:
        return True
    return _rank_score(prior_skeleton, current_skeleton) >= SKELETON_SCORE


def _number_skeleton(text: str) -> str:
    return WHITESPACE_PATTERN.sub(" ", NUMBER_PATTERN.sub("#", text.lower())).strip()


def _normalize(text: str) -> str:
    return WHITESPACE_PATTERN.sub(" ", text).strip().lower()


def _is_boilerplate(paragraph: str) -> bool:
    if any(pattern.match(paragraph) for pattern in BOILERPLATE_PATTERNS):
        return True
    if FORWARD_LOOKING_PATTERN.search(paragraph) and PSLRA_PATTERN.search(paragraph):
        return True
    return False
