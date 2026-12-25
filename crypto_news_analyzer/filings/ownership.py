"""Parse Form 4 and Form 144 ownership XML into repository rows.

edgartools Form 4 parsing looks up reporting-owner CIKs on live EDGAR, so this
module reads the ownership XML locally and never calls SEC.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional
from xml.etree import ElementTree as ET

TEN_B51_PATTERN = re.compile(r"10b5-1", re.IGNORECASE)


def parse_form4_transactions(
    xml_text: str,
    *,
    accession_number: str,
    ticker: str,
    original_accession: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return every Form 4 transaction row from ownership XML."""
    root = _parse_xml(xml_text)
    if _local_name(root.tag) != "ownershipDocument":
        raise ValueError("Form 4 XML is missing ownershipDocument")

    owner = _first(root, "reportingOwner")
    reporter_name = _child_text(owner, "rptOwnerName") if owner is not None else None
    reporter_cik = _child_text(owner, "rptOwnerCik") if owner is not None else None
    officer_title = _officer_title(owner)
    document_10b51 = _truthy(_child_text(root, "aff10b5One"))
    footnotes = " ".join(
        (node.text or "") for node in root.iter() if _local_name(node.tag) == "footnote"
    )
    footnote_10b51 = bool(TEN_B51_PATTERN.search(footnotes))

    rows: List[Dict[str, Any]] = []
    index = 0
    for table_name, transaction_name in (
        ("nonDerivativeTable", "nonDerivativeTransaction"),
        ("derivativeTable", "derivativeTransaction"),
    ):
        table = _first(root, table_name)
        if table is None:
            continue
        for transaction in _children(table, transaction_name):
            rows.append(
                {
                    "accession_number": accession_number,
                    "ticker": ticker,
                    "transaction_index": index,
                    "reporter_name": reporter_name,
                    "reporter_cik": reporter_cik,
                    "officer_title": officer_title,
                    "transaction_date": _parse_date(_nested_value(transaction, "transactionDate")),
                    "transaction_code": _transaction_code(transaction),
                    "shares": _parse_number(
                        _nested_value(transaction, "transactionShares")
                        or _nested_value(transaction, "underlyingSecurityShares")
                    ),
                    "price": _parse_number(
                        _nested_value(transaction, "transactionPricePerShare")
                        or _nested_value(transaction, "conversionOrExercisePrice")
                    ),
                    "shares_owned_after": _parse_number(
                        _nested_value(transaction, "sharesOwnedFollowingTransaction")
                    ),
                    "is_10b51": document_10b51 or footnote_10b51,
                    "original_accession": original_accession,
                }
            )
            index += 1
    return rows


def parse_form144_notice(
    xml_text: str,
    *,
    accession_number: str,
    ticker: str,
    filed_at: Any,
    original_accession: Optional[str] = None,
) -> Dict[str, Any]:
    """Return the core Form 144 notice fields from ownership XML."""
    root = _parse_xml(xml_text)
    if _local_name(root.tag) != "edgarSubmission":
        raise ValueError("Form 144 XML is missing edgarSubmission")

    relationships = [
        (node.text or "").strip()
        for node in root.iter()
        if _local_name(node.tag) == "relationshipToIssuer" and (node.text or "").strip()
    ]
    securities = [node for node in root.iter() if _local_name(node.tag) == "securitiesInformation"]
    shares = 0.0
    market_value = 0.0
    sale_dates: List[date] = []
    broker = None
    for item in securities:
        shares += _parse_number(_child_text(item, "noOfUnitsSold")) or 0.0
        market_value += _parse_number(_child_text(item, "aggregateMarketValue")) or 0.0
        parsed_date = _parse_date(_child_text(item, "approxSaleDate"))
        if parsed_date is not None:
            sale_dates.append(parsed_date)
        if broker is None:
            broker_details = _first(item, "brokerOrMarketmakerDetails")
            if broker_details is not None:
                broker = _child_text(broker_details, "name")

    return {
        "accession_number": accession_number,
        "ticker": ticker,
        "seller_name": _first_text(root, "nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold"),
        "relationship": ", ".join(relationships) if relationships else None,
        "shares": shares or None,
        "market_value": market_value or None,
        "approx_sale_date": min(sale_dates) if sale_dates else None,
        "broker": broker,
        "filed_at": filed_at,
        "original_accession": original_accession,
    }


def looks_like_xml(content: str) -> bool:
    """Return True when downloaded content is XML rather than an HTML wrapper."""
    stripped = content.lstrip()
    if stripped.startswith("<?xml"):
        return True
    lowered = stripped[:400].lower()
    return "ownershipdocument" in lowered or "edgarsubmission" in lowered


def _parse_xml(xml_text: str) -> ET.Element:
    try:
        return ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"Ownership XML could not be parsed: {exc}") from exc


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(node: Optional[ET.Element], name: str) -> List[ET.Element]:
    if node is None:
        return []
    return [child for child in list(node) if _local_name(child.tag) == name]


def _first(node: Optional[ET.Element], name: str) -> Optional[ET.Element]:
    matches = _children(node, name)
    if matches:
        return matches[0]
    if node is None:
        return None
    for child in node.iter():
        if child is not node and _local_name(child.tag) == name:
            return child
    return None


def _child_text(node: Optional[ET.Element], name: str) -> Optional[str]:
    child = _first(node, name)
    if child is None:
        return None
    text = (child.text or "").strip()
    if text:
        return text
    value = _first(child, "value")
    if value is not None and (value.text or "").strip():
        return (value.text or "").strip()
    return None


def _first_text(root: ET.Element, name: str) -> Optional[str]:
    for node in root.iter():
        if _local_name(node.tag) == name and (node.text or "").strip():
            return (node.text or "").strip()
    return None


def _nested_value(node: ET.Element, name: str) -> Optional[str]:
    return _child_text(node, name)


def _transaction_code(transaction: ET.Element) -> Optional[str]:
    coding = _first(transaction, "transactionCoding")
    if coding is None:
        return None
    return _child_text(coding, "transactionCode")


def _officer_title(owner: Optional[ET.Element]) -> Optional[str]:
    if owner is None:
        return None
    relationship = _first(owner, "reportingOwnerRelationship")
    if relationship is None:
        return None
    title = _child_text(relationship, "officerTitle")
    if title:
        return title
    roles = []
    if _truthy(_child_text(relationship, "isDirector")):
        roles.append("Director")
    if _truthy(_child_text(relationship, "isOfficer")):
        roles.append("Officer")
    if _truthy(_child_text(relationship, "isTenPercentOwner")):
        roles.append("10% Owner")
    return ", ".join(roles) if roles else None


def _truthy(value: Optional[str]) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "y"}


def _parse_number(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    text = str(value).replace(",", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(text[:10] if fmt == "%Y-%m-%d" else text, fmt).date()
        except ValueError:
            continue
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None
