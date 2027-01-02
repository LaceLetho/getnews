"""Watchlist storage, validation, defaults, and snapshot tests."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any, Dict, List

import pytest

from crypto_news_analyzer.models import StorageConfig
from crypto_news_analyzer.storage.data_manager import DataManager
from crypto_news_analyzer.watchlist import (
    WatchlistConflictError,
    WatchlistItem,
    WatchlistValidationError,
    default_watchlist_items,
    snapshot_watchlist,
    validate_watchlist_items,
)


def _sqlite_manager(db_path: Path) -> DataManager:
    return DataManager(StorageConfig(database_path=str(db_path)))


def _postgres_manager(database_url: str) -> DataManager:
    return DataManager(
        StorageConfig(
            backend="postgres",
            database_url=database_url,
            pgvector_dimensions=1536,
        )
    )


def _item_by_symbol(items: List[WatchlistItem], symbol: str) -> WatchlistItem:
    matches = [item for item in items if item.symbol == symbol]
    assert len(matches) == 1, f"expected one item with symbol {symbol}, got {len(matches)}"
    return matches[0]


def _item_by_name(items: List[WatchlistItem], name: str) -> WatchlistItem:
    matches = [item for item in items if item.name == name]
    assert len(matches) == 1, f"expected one item named {name}, got {len(matches)}"
    return matches[0]


def _payload(**overrides: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "id": "item-1",
        "name": "Apple",
        "aliases": ["AAPL"],
        "market": "us",
        "symbol": "AAPL",
        "news_enabled": True,
        "market_enabled": True,
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def sqlite_manager(tmp_path: Path) -> DataManager:
    manager = _sqlite_manager(tmp_path / "watchlist.db")
    try:
        yield manager
    finally:
        manager.close()


def test_validate_watchlist_items_accepts_unlisted_name_only_entry() -> None:
    items = validate_watchlist_items(
        [
            _payload(
                id="openai",
                name="OpenAI",
                aliases=[],
                market="us",
                symbol=None,
                news_enabled=True,
                market_enabled=False,
            )
        ]
    )

    assert len(items) == 1
    assert items[0].name == "OpenAI"
    assert items[0].symbol is None
    assert items[0].news_enabled is True
    assert items[0].market_enabled is False


def test_validate_watchlist_items_rejects_duplicate_ids() -> None:
    with pytest.raises(WatchlistValidationError, match="id"):
        validate_watchlist_items(
            [
                _payload(id="dup", symbol="AAPL"),
                _payload(id="dup", name="Microsoft", symbol="MSFT"),
            ]
        )


def test_validate_watchlist_items_requires_symbol_when_market_enabled() -> None:
    with pytest.raises(WatchlistValidationError, match="symbol"):
        validate_watchlist_items(
            [
                _payload(
                    id="openai",
                    name="OpenAI",
                    symbol=None,
                    news_enabled=True,
                    market_enabled=True,
                )
            ]
        )


def test_validate_watchlist_items_keeps_news_and_market_toggles_independent() -> None:
    items = validate_watchlist_items(
        [
            _payload(id="news-only", news_enabled=True, market_enabled=False),
            _payload(
                id="market-only",
                name="QQQ",
                symbol="QQQ",
                news_enabled=False,
                market_enabled=True,
            ),
        ]
    )

    assert items[0].news_enabled is True
    assert items[0].market_enabled is False
    assert items[1].news_enabled is False
    assert items[1].market_enabled is True


def test_default_watchlist_merges_apple_and_sets_news_and_market_defaults() -> None:
    items = default_watchlist_items()
    names = [item.name for item in items]
    apple_items = [item for item in items if item.symbol == "AAPL" or item.name == "Apple"]

    assert len(apple_items) == 1
    assert names.count("Apple") == 1

    apple = apple_items[0]
    assert apple.news_enabled is True
    assert apple.market_enabled is True

    for symbol in ("NVDA", "AMD", "MSFT", "GOOGL", "META", "AMZN", "AAPL", "MSTR", "HOOD"):
        item = _item_by_symbol(items, symbol)
        assert item.market_enabled is True

    btc = _item_by_symbol(items, "BTC")
    eth = _item_by_symbol(items, "ETH")
    qqq = _item_by_symbol(items, "QQQ")
    openai = _item_by_name(items, "OpenAI")

    assert btc.news_enabled is True
    assert btc.market_enabled is True
    assert eth.news_enabled is True
    assert eth.market_enabled is True
    assert qqq.news_enabled is False
    assert qqq.market_enabled is True
    assert openai.symbol is None
    assert openai.news_enabled is True
    assert openai.market_enabled is False

    ids = [item.id for item in items]
    assert len(ids) == len(set(ids))
    assert all(item.id for item in items)


def test_sqlite_initializes_defaults_only_when_watchlist_record_is_missing(
    sqlite_manager: DataManager,
) -> None:
    first = sqlite_manager.get_watchlist()
    second = sqlite_manager.get_watchlist()

    assert first.version == 1
    assert second.version == first.version
    assert [item.id for item in second.items] == [item.id for item in first.items]
    assert first.items
    assert _item_by_symbol(list(first.items), "QQQ").news_enabled is False


def test_sqlite_empty_watchlist_is_not_refilled_after_explicit_clear(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "watchlist-clear.db"
    manager = _sqlite_manager(db_path)
    try:
        current = manager.get_watchlist()
        cleared = manager.save_watchlist(current.version, [])
        assert cleared.items == ()
        assert cleared.version == current.version + 1

        reloaded = manager.get_watchlist()
        assert reloaded.items == ()
        assert reloaded.version == cleared.version
    finally:
        manager.close()

    restarted = _sqlite_manager(db_path)
    try:
        after_restart = restarted.get_watchlist()
        assert after_restart.items == ()
        assert after_restart.version == cleared.version
    finally:
        restarted.close()


def test_sqlite_stale_version_asks_caller_to_refresh(sqlite_manager: DataManager) -> None:
    current = sqlite_manager.get_watchlist()
    sqlite_manager.save_watchlist(current.version, list(current.items)[:1])

    with pytest.raises(WatchlistConflictError, match="refresh"):
        sqlite_manager.save_watchlist(current.version, [])

    latest = sqlite_manager.get_watchlist()
    assert latest.version == current.version + 1
    assert len(latest.items) == 1


def test_sqlite_concurrent_save_conflict(tmp_path: Path) -> None:
    db_path = tmp_path / "watchlist-concurrent.db"
    seed = _sqlite_manager(db_path)
    try:
        current = seed.get_watchlist()
        expected_version = current.version
        kept_item = current.items[0]
    finally:
        seed.close()

    barrier = threading.Barrier(2)
    outcomes: List[str] = []
    lock = threading.Lock()

    def _save(label: str) -> None:
        manager = _sqlite_manager(db_path)
        try:
            barrier.wait(timeout=5)
            manager.save_watchlist(expected_version, [kept_item])
            with lock:
                outcomes.append(f"{label}:saved")
        except WatchlistConflictError:
            with lock:
                outcomes.append(f"{label}:conflict")
        finally:
            manager.close()

    threads = [
        threading.Thread(target=_save, args=("a",)),
        threading.Thread(target=_save, args=("b",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert sorted(outcome.split(":")[1] for outcome in outcomes) == ["conflict", "saved"]

    checker = _sqlite_manager(db_path)
    try:
        latest = checker.get_watchlist()
        assert latest.version == expected_version + 1
        assert [item.id for item in latest.items] == [kept_item.id]
    finally:
        checker.close()


def test_sqlite_snapshot_is_stable_after_later_saves(sqlite_manager: DataManager) -> None:
    current = sqlite_manager.get_watchlist()
    snapshot = snapshot_watchlist(current)

    sqlite_manager.save_watchlist(current.version, [])

    assert snapshot.version == current.version
    assert [item.id for item in snapshot.items] == [item.id for item in current.items]
    news_ids = {item.id for item in snapshot.news_items()}
    market_ids = {item.id for item in snapshot.market_items()}
    assert news_ids
    assert market_ids
    assert _item_by_symbol(list(snapshot.items), "QQQ").id in market_ids
    assert _item_by_symbol(list(snapshot.items), "QQQ").id not in news_ids


def test_sqlite_invalid_save_does_not_change_stored_watchlist(
    sqlite_manager: DataManager,
) -> None:
    current = sqlite_manager.get_watchlist()

    with pytest.raises(WatchlistValidationError):
        sqlite_manager.save_watchlist(
            current.version,
            [_payload(id="", name="Broken")],
        )

    latest = sqlite_manager.get_watchlist()
    assert latest.version == current.version
    assert [item.id for item in latest.items] == [item.id for item in current.items]


def test_watchlist_migration_creates_versioned_document_table() -> None:
    migration_sql = Path("migrations/postgresql/016_watchlist_and_screening.sql").read_text(
        encoding="utf-8"
    )

    assert "CREATE TABLE IF NOT EXISTS watchlist" in migration_sql
    assert "version" in migration_sql
    assert "payload JSONB NOT NULL" in migration_sql


def _require_test_database_url() -> str:
    database_url = os.getenv("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("TEST_DATABASE_URL environment variable not set")
    return database_url


def _reset_postgres_watchlist(database_url: str) -> None:
    import psycopg

    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS watchlist")
        conn.commit()


@pytest.mark.real_postgres
def test_postgres_empty_watchlist_is_not_refilled_after_explicit_clear() -> None:
    database_url = _require_test_database_url()
    _reset_postgres_watchlist(database_url)

    manager = _postgres_manager(database_url)
    try:
        current = manager.get_watchlist()
        assert current.items
        cleared = manager.save_watchlist(current.version, [])
        assert cleared.items == ()
    finally:
        manager.close()

    restarted = _postgres_manager(database_url)
    try:
        after_restart = restarted.get_watchlist()
        assert after_restart.items == ()
        assert after_restart.version == cleared.version
    finally:
        restarted.close()


@pytest.mark.real_postgres
def test_postgres_concurrent_save_conflict() -> None:
    database_url = _require_test_database_url()
    _reset_postgres_watchlist(database_url)

    seed = _postgres_manager(database_url)
    try:
        current = seed.get_watchlist()
        expected_version = current.version
        kept_item = current.items[0]
    finally:
        seed.close()

    barrier = threading.Barrier(2)
    outcomes: List[str] = []
    lock = threading.Lock()

    def _save(label: str) -> None:
        manager = _postgres_manager(database_url)
        try:
            barrier.wait(timeout=5)
            manager.save_watchlist(expected_version, [kept_item])
            with lock:
                outcomes.append(f"{label}:saved")
        except WatchlistConflictError:
            with lock:
                outcomes.append(f"{label}:conflict")
        finally:
            manager.close()

    threads = [
        threading.Thread(target=_save, args=("a",)),
        threading.Thread(target=_save, args=("b",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert sorted(outcome.split(":")[1] for outcome in outcomes) == ["conflict", "saved"]

    checker = _postgres_manager(database_url)
    try:
        latest = checker.get_watchlist()
        assert latest.version == expected_version + 1
        assert [item.id for item in latest.items] == [kept_item.id]
    finally:
        checker.close()


@pytest.mark.real_postgres
def test_postgres_stale_version_asks_caller_to_refresh() -> None:
    database_url = _require_test_database_url()
    _reset_postgres_watchlist(database_url)

    manager = _postgres_manager(database_url)
    try:
        current = manager.get_watchlist()
        manager.save_watchlist(current.version, list(current.items)[:1])
        with pytest.raises(WatchlistConflictError, match="refresh"):
            manager.save_watchlist(current.version, [])
        latest = manager.get_watchlist()
        assert latest.version == current.version + 1
        assert len(latest.items) == 1
    finally:
        manager.close()
