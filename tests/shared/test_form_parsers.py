from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import httpx

from crypto_news_analyzer.filings.edgar_client import (
    EdgarClient,
    accession_directory_url,
    companyfacts_url,
    filing_index_url,
)
from crypto_news_analyzer.filings.parser import FilingParser
from crypto_news_analyzer.filings.sections import extract_periodic_sections
from crypto_news_analyzer.models import StorageConfig
from crypto_news_analyzer.storage.data_manager import DataManager
from crypto_news_analyzer.storage.filing_repository import FilingRepository

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "filings"
IDENTITY = "Getnews Filings filings@example.com"
NVDA_CIK = "0001045810"
TENQ_ACCESSION = "0001045810-26-000150"
EIGHTK_ACCESSION = "0001045810-26-000200"
FORM4_ACCESSION = "0001045810-26-000210"
FORM4A_ACCESSION = "0001045810-26-000211"
FORM144_ACCESSION = "0001045810-26-000220"
TWENTYF_ACCESSION = "0001045810-26-000300"
SIXK_ACCESSION = "0001045810-26-000301"
TWENTYF_EUR_ACCESSION = "0001045810-26-000310"
SIXK_EUR_ACCESSION = "0001045810-26-000311"
EIGHTK_ANNOUNCE_ACCESSION = "0001045810-26-000202"
EIGHTK_NOPERIOD_ACCESSION = "0001045810-26-000203"


def _read(name: str) -> str:
    return (FIXTURE_DIR / name).read_text(encoding="utf-8")


def _load_json(name: str) -> Dict[str, Any]:
    return json.loads(_read(name))


def _build_repository(db_path: Path) -> tuple[DataManager, FilingRepository]:
    data_manager = DataManager(StorageConfig(database_path=str(db_path)))
    repository = FilingRepository(data_manager)
    repository.bootstrap_issuers_if_empty()
    return data_manager, repository


def _insert_pending(
    repository: FilingRepository,
    *,
    accession_number: str,
    form_type: str,
    primary_name: str,
    items: Optional[list] = None,
    original_accession: Optional[str] = None,
    period_of_report: str = "2026-07-26",
    ticker: str = "NVDA",
) -> None:
    issuer = repository.get_issuer(ticker)
    assert issuer is not None
    cik = issuer["cik"]
    repository.upsert_filing(
        {
            "accession_number": accession_number,
            "ticker": ticker,
            "cik": cik,
            "form_type": form_type,
            "filed_at": "2026-08-27T16:00:00",
            "period_of_report": period_of_report,
            "primary_doc_url": f"{accession_directory_url(cik, accession_number)}{primary_name}",
            "items": items or [],
            "processing_status": "pending",
            "original_accession": original_accession,
        }
    )


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _text_response(body: str, content_type: str = "text/html") -> httpx.Response:
    return httpx.Response(200, text=body, headers={"Content-Type": content_type})


def _transport_for(
    routes: Dict[str, Any],
    *,
    on_request: Optional[Callable[[httpx.Request], None]] = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if on_request is not None:
            on_request(request)
        url = str(request.url)
        if url not in routes:
            raise AssertionError(f"unexpected SEC URL in unit test: {url}")
        payload = routes[url]
        if isinstance(payload, httpx.Response):
            return payload
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, dict):
            return httpx.Response(200, json=payload)
        return _text_response(str(payload))

    return httpx.MockTransport(handler)


def _parser(repository: FilingRepository, routes: Dict[str, Any]) -> FilingParser:
    clock = FakeClock()
    client = EdgarClient(
        IDENTITY,
        transport=_transport_for(routes),
        sleeper=clock.sleep,
        clock=clock.monotonic,
    )
    return FilingParser(repository, client)


def test_extract_10q_item_1a_and_mda_sections():
    sections = extract_periodic_sections(_read("nvda_10q.html"), "10-Q")
    assert "risk_factors" in sections
    assert "mda" in sections
    assert "Export controls remain a material risk" in sections["risk_factors"]
    assert "Data center revenue increased" in sections["mda"]
    assert "TABLE OF CONTENTS" not in sections["risk_factors"]


def test_periodic_parser_stores_xbrl_metrics_and_sections_without_html(tmp_path: Path):
    _, repository = _build_repository(tmp_path / "periodic.db")
    _insert_pending(
        repository,
        accession_number=TENQ_ACCESSION,
        form_type="10-Q",
        primary_name="nvda-20260726.htm",
    )
    cik = NVDA_CIK
    routes = {
        f"{accession_directory_url(cik, TENQ_ACCESSION)}nvda-20260726.htm": _read("nvda_10q.html"),
        filing_index_url(cik, TENQ_ACCESSION): _load_json("nvda_10q_index.json"),
        f"{accession_directory_url(cik, TENQ_ACCESSION)}nvda-20260726_htm.xml": _read(
            "nvda_10q_htm.xml"
        ),
        companyfacts_url(cik): _load_json("nvda_companyfacts.json"),
    }
    result = _parser(repository, routes).parse_pending_filings()
    assert result.processed == 1
    filing = repository.get_filing(TENQ_ACCESSION)
    assert filing is not None
    assert filing["processing_status"] == "processed"
    risk = repository.get_section(TENQ_ACCESSION, "risk_factors")
    mda = repository.get_section(TENQ_ACCESSION, "mda")
    assert risk is not None and "Export controls" in risk["text"]
    assert mda is not None and "accelerator demand" in mda["text"]
    metrics = repository.list_metrics(TENQ_ACCESSION)
    by_key = {(row["metric_key"], row["source"]): row for row in metrics}
    assert by_key[("revenue", "xbrl")]["value"] == 30040000000
    assert by_key[("eps_diluted", "xbrl")]["value"] == 0.68
    assert by_key[("revenue", "xbrl")]["unit"] == "USD"
    assert by_key[("eps_diluted", "xbrl")]["unit"] == "USD/share"
    assert round(by_key[("gross_margin", "xbrl")]["value"], 4) == 0.75
    assert ("revenue", "companyfacts") in by_key
    assert by_key[("revenue", "companyfacts")]["unit"] == "USD"
    assert by_key[("eps_diluted", "companyfacts")]["unit"] == "USD/share"
    stored_text = " ".join(section["text"] for section in (risk, mda) if section is not None)
    assert "<html>" not in stored_text
    assert "Condensed consolidated financial statements" not in stored_text


def test_eightk_item_202_extracts_gaap_and_adjusted_eps(tmp_path: Path):
    _, repository = _build_repository(tmp_path / "eightk.db")
    _insert_pending(
        repository,
        accession_number=EIGHTK_ACCESSION,
        form_type="8-K",
        primary_name="nvda-8k.htm",
        items=["2.02", "9.01"],
        period_of_report="2026-08-26",
    )
    cik = NVDA_CIK
    routes = {
        f"{accession_directory_url(cik, EIGHTK_ACCESSION)}nvda-8k.htm": _read("nvda_8k.html"),
        filing_index_url(cik, EIGHTK_ACCESSION): _load_json("nvda_8k_index.json"),
        f"{accession_directory_url(cik, EIGHTK_ACCESSION)}ex991.htm": _read("nvda_8k_ex991.html"),
    }
    result = _parser(repository, routes).parse_pending_filings()
    assert result.processed == 1
    metrics = {
        (row["metric_key"], row["basis"]): row for row in repository.list_metrics(EIGHTK_ACCESSION)
    }
    assert metrics[("revenue", "gaap")]["value"] == 30040000000
    assert metrics[("eps_diluted", "gaap")]["value"] == 0.68
    assert metrics[("eps_adjusted", "non_gaap")]["value"] == 0.81
    assert metrics[("revenue", "gaap")]["source"] == "exhibit"
    assert metrics[("revenue", "gaap")]["unit"] == "USD"
    assert metrics[("eps_diluted", "gaap")]["unit"] == "USD/share"
    assert str(metrics[("revenue", "gaap")]["period_end"])[:10] == "2026-07-26"
    assert str(metrics[("eps_diluted", "gaap")]["period_end"])[:10] == "2026-07-26"
    release = repository.get_section(EIGHTK_ACCESSION, "earnings_release")
    assert release is not None
    assert "Non-GAAP diluted EPS" in release["text"]


def test_non_earnings_eightk_is_stored_without_metrics(tmp_path: Path):
    _, repository = _build_repository(tmp_path / "eightk_other.db")
    accession = "0001045810-26-000201"
    _insert_pending(
        repository,
        accession_number=accession,
        form_type="8-K",
        primary_name="other.htm",
        items=["5.02"],
    )
    routes = {
        f"{accession_directory_url(NVDA_CIK, accession)}other.htm": _read("nvda_8k_other.html"),
        filing_index_url(NVDA_CIK, accession): {"directory": {"item": []}},
    }
    result = _parser(repository, routes).parse_pending_filings()
    assert result.processed == 1
    filing = repository.get_filing(accession)
    assert filing is not None
    assert filing["processing_status"] == "processed"
    assert repository.list_metrics(accession) == []


def test_form4_stores_every_transaction_and_amendment_original(tmp_path: Path):
    _, repository = _build_repository(tmp_path / "form4.db")
    _insert_pending(
        repository,
        accession_number=FORM4_ACCESSION,
        form_type="4",
        primary_name="form4.xml",
        period_of_report="2026-11-18",
    )
    _insert_pending(
        repository,
        accession_number=FORM4A_ACCESSION,
        form_type="4/A",
        primary_name="form4.xml",
        original_accession=FORM4_ACCESSION,
        period_of_report="2026-11-18",
    )
    xml = _read("nvda_form4.xml")
    routes = {
        f"{accession_directory_url(NVDA_CIK, FORM4_ACCESSION)}form4.xml": xml,
        f"{accession_directory_url(NVDA_CIK, FORM4A_ACCESSION)}form4.xml": xml,
    }
    result = _parser(repository, routes).parse_pending_filings()
    assert result.processed == 2
    activity = repository.get_recent_insider_activity("NVDA", days=400)
    transactions = [
        row
        for row in activity["form4"]["transactions"]
        if row["accession_number"] == FORM4_ACCESSION
    ]
    assert len(transactions) == 2
    codes = {row["transaction_code"] for row in transactions}
    assert codes == {"S", "P"}
    sale = next(row for row in transactions if row["transaction_code"] == "S")
    assert sale["reporter_name"] == "Kress Colette"
    assert sale["officer_title"] == "EVP and CFO"
    assert sale["shares"] == 1000
    assert sale["price"] == 140.50
    assert sale["shares_owned_after"] == 50000
    assert sale["is_10b51"] is True
    amendment_rows = [
        row
        for row in activity["form4"]["transactions"]
        if row["accession_number"] == FORM4A_ACCESSION
    ]
    assert amendment_rows
    assert all(row["original_accession"] == FORM4_ACCESSION for row in amendment_rows)
    assert repository.list_metrics(FORM4_ACCESSION) == []
    assert repository.get_latest_risk_diff("NVDA") is None


def test_form144_stores_core_fields(tmp_path: Path):
    _, repository = _build_repository(tmp_path / "form144.db")
    _insert_pending(
        repository,
        accession_number=FORM144_ACCESSION,
        form_type="144",
        primary_name="form144.xml",
        period_of_report="2026-11-20",
    )
    routes = {
        f"{accession_directory_url(NVDA_CIK, FORM144_ACCESSION)}form144.xml": _read(
            "nvda_form144.xml"
        )
    }
    result = _parser(repository, routes).parse_pending_filings()
    assert result.processed == 1
    activity = repository.get_recent_insider_activity("NVDA", days=400)
    notice = activity["form144_notices"][0]
    assert notice["seller_name"] == "Kress Colette"
    assert notice["relationship"] == "Officer"
    assert notice["shares"] == 10000
    assert notice["market_value"] == 1400000
    assert notice["approx_sale_date"] == "2026-12-01"
    assert notice["broker"] == "Goldman Sachs"


def test_parse_failure_does_not_stop_other_filings(tmp_path: Path):
    _, repository = _build_repository(tmp_path / "partial.db")
    bad_accession = "0001045810-26-000199"
    _insert_pending(
        repository,
        accession_number=bad_accession,
        form_type="4",
        primary_name="broken.xml",
    )
    _insert_pending(
        repository,
        accession_number=FORM4_ACCESSION,
        form_type="4",
        primary_name="form4.xml",
    )
    routes = {
        f"{accession_directory_url(NVDA_CIK, bad_accession)}broken.xml": "<not-xml",
        f"{accession_directory_url(NVDA_CIK, FORM4_ACCESSION)}form4.xml": _read("nvda_form4.xml"),
    }
    result = _parser(repository, routes).parse_pending_filings()
    assert result.failed == 1
    assert result.processed == 1
    failed = repository.get_filing(bad_accession)
    parsed = repository.get_filing(FORM4_ACCESSION)
    assert failed is not None and failed["processing_status"] == "failed"
    assert failed["accession_number"] == bad_accession
    assert parsed is not None and parsed["processing_status"] == "processed"


def test_twentyf_and_sixk_hooks_parse_when_present(tmp_path: Path):
    _, repository = _build_repository(tmp_path / "fpi.db")
    _insert_pending(
        repository,
        accession_number=TWENTYF_ACCESSION,
        form_type="20-F",
        primary_name="fpi-20f.htm",
        period_of_report="2025-12-31",
    )
    _insert_pending(
        repository,
        accession_number=SIXK_ACCESSION,
        form_type="6-K",
        primary_name="fpi-6k.htm",
        period_of_report="2026-07-26",
    )
    routes = {
        f"{accession_directory_url(NVDA_CIK, TWENTYF_ACCESSION)}fpi-20f.htm": _read("fpi_20f.html"),
        filing_index_url(NVDA_CIK, TWENTYF_ACCESSION): _load_json("fpi_20f_index.json"),
        f"{accession_directory_url(NVDA_CIK, TWENTYF_ACCESSION)}fpi-20f_htm.xml": _read(
            "fpi_20f_htm.xml"
        ),
        companyfacts_url(NVDA_CIK): _load_json("empty_companyfacts.json"),
        f"{accession_directory_url(NVDA_CIK, SIXK_ACCESSION)}fpi-6k.htm": _read("fpi_6k.html"),
        filing_index_url(NVDA_CIK, SIXK_ACCESSION): _load_json("fpi_6k_index.json"),
        f"{accession_directory_url(NVDA_CIK, SIXK_ACCESSION)}ex991.htm": _read(
            "nvda_8k_ex991.html"
        ),
    }
    result = _parser(repository, routes).parse_pending_filings()
    assert result.processed == 2
    risk = repository.get_section(TWENTYF_ACCESSION, "risk_factors")
    mda = repository.get_section(TWENTYF_ACCESSION, "mda")
    assert risk is not None and "foundry concentration" in risk["text"]
    assert mda is not None and "AI accelerator" in mda["text"]
    metrics = {
        row["metric_key"]: row
        for row in repository.list_metrics(TWENTYF_ACCESSION)
        if row["source"] == "xbrl"
    }
    assert metrics["revenue"]["value"] == 12000000000
    sixk_metrics = repository.list_metrics(SIXK_ACCESSION)
    assert any(row["metric_key"] == "revenue" for row in sixk_metrics)


def test_twentyf_preserves_reported_eur_units(tmp_path: Path):
    _, repository = _build_repository(tmp_path / "twentyf_eur.db")
    _insert_pending(
        repository,
        accession_number=TWENTYF_EUR_ACCESSION,
        form_type="20-F",
        primary_name="fpi-20f.htm",
        period_of_report="2025-12-31",
    )
    routes = {
        f"{accession_directory_url(NVDA_CIK, TWENTYF_EUR_ACCESSION)}fpi-20f.htm": _read(
            "fpi_20f.html"
        ),
        filing_index_url(NVDA_CIK, TWENTYF_EUR_ACCESSION): _load_json("fpi_20f_eur_index.json"),
        f"{accession_directory_url(NVDA_CIK, TWENTYF_EUR_ACCESSION)}fpi-20f-eur_htm.xml": _read(
            "fpi_20f_eur_htm.xml"
        ),
        companyfacts_url(NVDA_CIK): _load_json("empty_companyfacts.json"),
    }
    result = _parser(repository, routes).parse_pending_filings()
    assert result.processed == 1
    metrics = {
        row["metric_key"]: row
        for row in repository.list_metrics(TWENTYF_EUR_ACCESSION)
        if row["source"] == "xbrl"
    }
    assert metrics["revenue"]["value"] == 12000000000
    assert metrics["revenue"]["unit"] == "EUR"
    assert metrics["eps_diluted"]["unit"] == "EUR/share"
    assert metrics["revenue"]["unit"] != "USD"


def test_sixk_exhibit_preserves_reported_eur_units(tmp_path: Path):
    _, repository = _build_repository(tmp_path / "sixk_eur.db")
    _insert_pending(
        repository,
        accession_number=SIXK_EUR_ACCESSION,
        form_type="6-K",
        primary_name="fpi-6k.htm",
        period_of_report="2026-08-26",
    )
    routes = {
        f"{accession_directory_url(NVDA_CIK, SIXK_EUR_ACCESSION)}fpi-6k.htm": _read("fpi_6k.html"),
        filing_index_url(NVDA_CIK, SIXK_EUR_ACCESSION): _load_json("fpi_6k_eur_index.json"),
        f"{accession_directory_url(NVDA_CIK, SIXK_EUR_ACCESSION)}ex991.htm": _read(
            "fpi_6k_eur_ex991.html"
        ),
    }
    result = _parser(repository, routes).parse_pending_filings()
    assert result.processed == 1
    metrics = {
        (row["metric_key"], row["basis"]): row
        for row in repository.list_metrics(SIXK_EUR_ACCESSION)
    }
    assert metrics[("revenue", "gaap")]["value"] == 840000000
    assert metrics[("revenue", "gaap")]["unit"] == "EUR"
    assert metrics[("eps_diluted", "gaap")]["unit"] == "EUR/share"
    assert metrics[("eps_adjusted", "non_gaap")]["unit"] == "EUR/share"
    assert metrics[("revenue", "gaap")]["unit"] != "USD"


def test_eightk_uses_exhibit_period_end_not_announcement_date(tmp_path: Path):
    _, repository = _build_repository(tmp_path / "eightk_period.db")
    _insert_pending(
        repository,
        accession_number=EIGHTK_ANNOUNCE_ACCESSION,
        form_type="8-K",
        primary_name="nvda-8k.htm",
        items=["2.02", "9.01"],
        period_of_report="2026-08-26",
    )
    routes = {
        f"{accession_directory_url(NVDA_CIK, EIGHTK_ANNOUNCE_ACCESSION)}nvda-8k.htm": _read(
            "nvda_8k.html"
        ),
        filing_index_url(NVDA_CIK, EIGHTK_ANNOUNCE_ACCESSION): _load_json("nvda_8k_index.json"),
        f"{accession_directory_url(NVDA_CIK, EIGHTK_ANNOUNCE_ACCESSION)}ex991.htm": _read(
            "nvda_8k_ex991.html"
        ),
    }
    result = _parser(repository, routes).parse_pending_filings()
    assert result.processed == 1
    metrics = repository.list_metrics(EIGHTK_ANNOUNCE_ACCESSION)
    assert metrics
    for row in metrics:
        assert str(row["period_end"])[:10] == "2026-07-26"
        assert str(row["period_end"])[:10] != "2026-08-26"


def test_eightk_leaves_period_end_unset_without_exhibit_period(tmp_path: Path):
    _, repository = _build_repository(tmp_path / "eightk_noperiod.db")
    _insert_pending(
        repository,
        accession_number=EIGHTK_NOPERIOD_ACCESSION,
        form_type="8-K",
        primary_name="nvda-8k.htm",
        items=["2.02", "9.01"],
        period_of_report="2026-08-26",
    )
    routes = {
        f"{accession_directory_url(NVDA_CIK, EIGHTK_NOPERIOD_ACCESSION)}nvda-8k.htm": _read(
            "nvda_8k.html"
        ),
        filing_index_url(NVDA_CIK, EIGHTK_NOPERIOD_ACCESSION): _load_json(
            "nvda_8k_noperiod_index.json"
        ),
        f"{accession_directory_url(NVDA_CIK, EIGHTK_NOPERIOD_ACCESSION)}ex991.htm": _read(
            "nvda_8k_ex991_noperiod.html"
        ),
    }
    result = _parser(repository, routes).parse_pending_filings()
    assert result.processed == 1
    metrics = repository.list_metrics(EIGHTK_NOPERIOD_ACCESSION)
    assert metrics
    assert all(row["period_end"] is None for row in metrics)
