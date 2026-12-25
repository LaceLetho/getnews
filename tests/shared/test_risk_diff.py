from __future__ import annotations

from pathlib import Path

from crypto_news_analyzer.filings.risk_diff import (
    RiskDiffer,
    diff_risk_paragraphs,
    split_risk_paragraphs,
)
from crypto_news_analyzer.filings.sections import text_hash
from crypto_news_analyzer.models import StorageConfig
from crypto_news_analyzer.storage.data_manager import DataManager
from crypto_news_analyzer.storage.filing_repository import FilingRepository

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "filings"


def _read(name: str) -> str:
    return (FIXTURE_DIR / name).read_text(encoding="utf-8")


def _build_repository(db_path: Path) -> tuple[DataManager, FilingRepository]:
    data_manager = DataManager(StorageConfig(database_path=str(db_path)))
    repository = FilingRepository(data_manager)
    repository.bootstrap_issuers_if_empty()
    return data_manager, repository


def _insert_processed(
    repository: FilingRepository,
    *,
    accession_number: str,
    form_type: str,
    filed_at: str,
    ticker: str = "NVDA",
    risk_text: str | None = None,
) -> None:
    issuer = repository.get_issuer(ticker)
    assert issuer is not None
    repository.upsert_filing(
        {
            "accession_number": accession_number,
            "ticker": ticker,
            "cik": issuer["cik"],
            "form_type": form_type,
            "filed_at": filed_at,
            "period_of_report": filed_at[:10],
            "primary_doc_url": f"https://www.sec.gov/Archives/{accession_number}.htm",
            "items": [],
            "processing_status": "processed",
        }
    )
    if risk_text is not None:
        repository.upsert_section(
            {
                "accession_number": accession_number,
                "section_key": "risk_factors",
                "text": risk_text,
                "text_hash": text_hash(risk_text),
            }
        )


def test_split_drops_boilerplate_and_forward_looking_disclaimer():
    paragraphs = split_risk_paragraphs(_read("risk_prior_10k.txt"))
    joined = "\n".join(paragraphs)
    assert "TABLE OF CONTENTS" not in joined
    assert "Item 1A" not in joined
    assert "forward-looking statements" not in joined.lower()
    assert any("limited number of suppliers" in paragraph for paragraph in paragraphs)
    assert any("Export controls" in paragraph for paragraph in paragraphs)


def test_paragraph_diff_detects_added_removed_changed_and_number_only_tweaks():
    prior = split_risk_paragraphs(_read("risk_prior_10k.txt"))
    current = split_risk_paragraphs(_read("risk_current_10k.txt"))
    diff = diff_risk_paragraphs(prior, current)

    added_text = " ".join(diff["added"])
    removed_text = " ".join(diff["removed"])
    changed_pairs = diff["changed"]

    assert "Customer concentration in AI data centers" in added_text
    assert "Cybersecurity incidents" in removed_text
    assert changed_pairs
    assert any("HBM memory" in pair["to"] for pair in changed_pairs)
    assert not any("12%" in pair["from"] and "13%" in pair["to"] for pair in changed_pairs)
    assert not any("13%" in paragraph for paragraph in diff["added"])
    assert diff["unchanged_count"] >= 2


def test_tenk_diffs_against_prior_tenk(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "tenk.db")
    try:
        _insert_processed(
            repository,
            accession_number="0001045810-25-000010",
            form_type="10-K",
            filed_at="2025-02-26T16:00:00",
            risk_text=_read("risk_prior_10k.txt"),
        )
        _insert_processed(
            repository,
            accession_number="0001045810-26-000010",
            form_type="10-K",
            filed_at="2026-02-25T16:00:00",
            risk_text=_read("risk_current_10k.txt"),
        )
        result = RiskDiffer(repository).diff_processed_filings()
        assert result.stored == 2
        first = repository.get_risk_diff("0001045810-25-000010")
        assert first is not None
        assert first["status"] == "no_baseline"
        latest = repository.get_risk_diff("0001045810-26-000010")
        assert latest is not None
        assert latest["status"] == "complete"
        assert latest["baseline_kind"] == "prior_same_form"
        assert latest["prior_accession"] == "0001045810-25-000010"
        assert any("Customer concentration" in paragraph for paragraph in latest["added"])
        assert any("Cybersecurity incidents" in paragraph for paragraph in latest["removed"])
        assert latest["changed"]
        assert (
            repository.get_latest_risk_diff("NVDA")["current_accession"] == "0001045810-26-000010"
        )
    finally:
        data_manager.close()


def test_tenq_diffs_against_prior_tenq(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "tenq.db")
    try:
        _insert_processed(
            repository,
            accession_number="0001045810-26-000020",
            form_type="10-Q",
            filed_at="2026-05-28T16:00:00",
            risk_text=_read("risk_prior_10q.txt"),
        )
        _insert_processed(
            repository,
            accession_number="0001045810-26-000021",
            form_type="10-Q",
            filed_at="2026-08-27T16:00:00",
            risk_text=_read("risk_current_10q.txt"),
        )
        RiskDiffer(repository).diff_processed_filings()
        latest = repository.get_risk_diff("0001045810-26-000021")
        assert latest is not None
        assert latest["baseline_kind"] == "prior_same_form"
        assert latest["prior_accession"] == "0001045810-26-000020"
        assert any("foundry" in paragraph for paragraph in latest["added"])
        assert latest["removed"] == []
        assert latest["changed"] == []
    finally:
        data_manager.close()


def test_tenq_no_material_change_uses_latest_tenk(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "tenq_10k.db")
    try:
        _insert_processed(
            repository,
            accession_number="0001045810-26-000010",
            form_type="10-K",
            filed_at="2026-02-25T16:00:00",
            risk_text=_read("risk_prior_10k.txt"),
        )
        _insert_processed(
            repository,
            accession_number="0001045810-26-000020",
            form_type="10-Q",
            filed_at="2026-05-28T16:00:00",
            risk_text=_read("risk_prior_10q.txt"),
        )
        _insert_processed(
            repository,
            accession_number="0001045810-26-000030",
            form_type="10-Q",
            filed_at="2026-08-27T16:00:00",
            risk_text=_read("risk_10q_no_material_change.txt"),
        )
        RiskDiffer(repository).diff_processed_filings()
        latest = repository.get_risk_diff("0001045810-26-000030")
        assert latest is not None
        assert latest["status"] == "complete"
        assert latest["baseline_kind"] == "latest_10k"
        assert latest["prior_accession"] == "0001045810-26-000010"
        assert latest["added"] == []
        assert latest["removed"] == []
        assert latest["changed"] == []
        assert latest["unchanged_count"] == len(split_risk_paragraphs(_read("risk_prior_10k.txt")))
    finally:
        data_manager.close()


def test_tenq_missing_section_uses_latest_tenk(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "tenq_missing.db")
    try:
        _insert_processed(
            repository,
            accession_number="0001045810-26-000010",
            form_type="10-K",
            filed_at="2026-02-25T16:00:00",
            risk_text=_read("risk_prior_10k.txt"),
        )
        _insert_processed(
            repository,
            accession_number="0001045810-26-000031",
            form_type="10-Q",
            filed_at="2026-08-27T16:00:00",
            risk_text=None,
        )
        RiskDiffer(repository).diff_processed_filings()
        latest = repository.get_risk_diff("0001045810-26-000031")
        assert latest is not None
        assert latest["baseline_kind"] == "latest_10k"
        assert latest["prior_accession"] == "0001045810-26-000010"
        assert latest["added"] == []
        assert latest["removed"] == []
    finally:
        data_manager.close()


def test_twentyf_diffs_against_prior_twentyf(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "twentyf.db")
    try:
        repository.upsert_issuer(
            {
                "ticker": "TSMX",
                "cik": "0001046179",
                "name": "Fixture FPI",
                "exchange": "NYSE",
                "filer_kind": "fpi",
                "enabled": True,
                "fiscal_year_end": "1231",
            }
        )
        _insert_processed(
            repository,
            accession_number="0001046179-25-000010",
            form_type="20-F",
            filed_at="2025-04-16T16:00:00",
            ticker="TSMX",
            risk_text=_read("risk_prior_20f.txt"),
        )
        _insert_processed(
            repository,
            accession_number="0001046179-26-000010",
            form_type="20-F",
            filed_at="2026-04-16T16:00:00",
            ticker="TSMX",
            risk_text=_read("risk_current_20f.txt"),
        )
        RiskDiffer(repository).diff_processed_filings()
        latest = repository.get_risk_diff("0001046179-26-000010")
        assert latest is not None
        assert latest["form_type"] == "20-F"
        assert latest["baseline_kind"] == "prior_same_form"
        assert any("export licensing" in paragraph.lower() for paragraph in latest["added"])
    finally:
        data_manager.close()


def test_eightk_form4_and_form144_are_not_diffed(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "skip_forms.db")
    try:
        _insert_processed(
            repository,
            accession_number="0001045810-26-000200",
            form_type="8-K",
            filed_at="2026-08-27T16:00:00",
        )
        _insert_processed(
            repository,
            accession_number="0001045810-26-000210",
            form_type="4",
            filed_at="2026-08-28T16:00:00",
        )
        _insert_processed(
            repository,
            accession_number="0001045810-26-000220",
            form_type="144",
            filed_at="2026-08-29T16:00:00",
        )
        _insert_processed(
            repository,
            accession_number="0001045810-26-000301",
            form_type="6-K",
            filed_at="2026-08-30T16:00:00",
        )
        result = RiskDiffer(repository).diff_processed_filings()
        assert result.stored == 0
        assert repository.get_latest_risk_diff("NVDA") is None
        assert repository.get_risk_diff("0001045810-26-000200") is None
        assert repository.get_risk_diff("0001045810-26-000301") is None
    finally:
        data_manager.close()


def test_ant_without_periodic_report_does_not_crash(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "ant.db")
    try:
        _insert_processed(
            repository,
            accession_number="0002130357-26-000001",
            form_type="8-K",
            filed_at="2026-11-20T16:00:00",
            ticker="ANT",
        )
        result = RiskDiffer(repository).diff_processed_filings()
        assert result.failed == 0
        assert result.stored == 0
        assert repository.get_latest_risk_diff("ANT") is None
    finally:
        data_manager.close()


def test_missing_tenk_section_is_not_stored_as_complete_deletion(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "missing_10k.db")
    try:
        _insert_processed(
            repository,
            accession_number="0001045810-25-000010",
            form_type="10-K",
            filed_at="2025-02-26T16:00:00",
            risk_text=_read("risk_prior_10k.txt"),
        )
        _insert_processed(
            repository,
            accession_number="0001045810-26-000010",
            form_type="10-K",
            filed_at="2026-02-25T16:00:00",
            risk_text=None,
        )
        RiskDiffer(repository).diff_processed_filings()
        stored = repository.get_risk_diff("0001045810-26-000010")
        assert stored is not None
        assert stored["status"] == "missing_section"
        assert stored["prior_accession"] == "0001045810-25-000010"
        assert stored["added"] == []
        assert stored["removed"] == []
        assert stored["changed"] == []
    finally:
        data_manager.close()


def test_first_periodic_report_stores_no_baseline(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "first_10k.db")
    try:
        _insert_processed(
            repository,
            accession_number="0002130357-26-000010",
            form_type="10-K",
            filed_at="2026-12-01T16:00:00",
            ticker="ANT",
            risk_text=_read("risk_prior_10k.txt"),
        )
        RiskDiffer(repository).diff_processed_filings()
        stored = repository.get_risk_diff("0002130357-26-000010")
        assert stored is not None
        assert stored["status"] == "no_baseline"
        assert stored["prior_accession"] is None
        assert stored["added"] == []
    finally:
        data_manager.close()


def test_risk_diff_is_idempotent(tmp_path: Path):
    data_manager, repository = _build_repository(tmp_path / "idempotent.db")
    try:
        _insert_processed(
            repository,
            accession_number="0001045810-25-000010",
            form_type="10-K",
            filed_at="2025-02-26T16:00:00",
            risk_text=_read("risk_prior_10k.txt"),
        )
        _insert_processed(
            repository,
            accession_number="0001045810-26-000010",
            form_type="10-K",
            filed_at="2026-02-25T16:00:00",
            risk_text=_read("risk_current_10k.txt"),
        )
        differ = RiskDiffer(repository)
        differ.diff_processed_filings()
        first = repository.get_risk_diff("0001045810-26-000010")
        differ.diff_processed_filings()
        second = repository.get_risk_diff("0001045810-26-000010")
        assert first is not None and second is not None
        assert first["added"] == second["added"]
        assert first["removed"] == second["removed"]
        assert first["changed"] == second["changed"]
    finally:
        data_manager.close()
