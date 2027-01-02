"""Watchlist validation, default items, and immutable task snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

WATCHLIST_DOCUMENT_ID = "default"
ALLOWED_MARKETS = frozenset({"us", "hk", "kr", "crypto"})
WatchlistItemInput = Union["WatchlistItem", Mapping[str, Any]]


class WatchlistValidationError(ValueError):
    """Raised when a watchlist payload fails validation."""


class WatchlistConflictError(Exception):
    """Raised when a save uses a stale watchlist version."""

    def __init__(self, current_version: Optional[int] = None):
        super().__init__("Watchlist version is stale; refresh and retry.")
        self.current_version = current_version


@dataclass(frozen=True)
class WatchlistItem:
    """One watchlist entry with independent news and market toggles."""

    id: str
    name: str
    aliases: Tuple[str, ...]
    market: str
    symbol: Optional[str]
    news_enabled: bool
    market_enabled: bool

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serializable mapping for this item."""
        return {
            "id": self.id,
            "name": self.name,
            "aliases": list(self.aliases),
            "market": self.market,
            "symbol": self.symbol,
            "news_enabled": self.news_enabled,
            "market_enabled": self.market_enabled,
        }


@dataclass(frozen=True)
class WatchlistDocument:
    """The single versioned watchlist document."""

    version: int
    items: Tuple[WatchlistItem, ...]

    def to_payload(self) -> Dict[str, Any]:
        """Return the stored JSON document body."""
        return {"items": [item.to_dict() for item in self.items]}


@dataclass(frozen=True)
class WatchlistSnapshot:
    """Immutable watchlist copy captured for one analysis task."""

    version: int
    items: Tuple[WatchlistItem, ...]

    def news_items(self) -> Tuple[WatchlistItem, ...]:
        """Return items with news watching enabled."""
        return tuple(item for item in self.items if item.news_enabled)

    def market_items(self) -> Tuple[WatchlistItem, ...]:
        """Return items with market watching enabled."""
        return tuple(item for item in self.items if item.market_enabled)


def snapshot_watchlist(document: WatchlistDocument) -> WatchlistSnapshot:
    """Copy a watchlist document into a task snapshot.

    Args:
        document: The stored watchlist document.

    Returns:
        An immutable snapshot that later saves cannot mutate.
    """
    return WatchlistSnapshot(version=document.version, items=tuple(document.items))


def validate_watchlist_items(
    raw_items: Sequence[WatchlistItemInput],
) -> Tuple[WatchlistItem, ...]:
    """Validate and normalize watchlist items.

    Args:
        raw_items: Item mappings or WatchlistItem values.

    Returns:
        Normalized items in input order.

    Raises:
        WatchlistValidationError: If any item is invalid or IDs collide.
    """
    if not isinstance(raw_items, (list, tuple)):
        raise WatchlistValidationError("Watchlist items must be a list")

    normalized: List[WatchlistItem] = []
    seen_ids = set()
    seen_market_symbols = set()

    for index, raw_item in enumerate(raw_items):
        item = _normalize_item(raw_item, index)
        if item.id in seen_ids:
            raise WatchlistValidationError(f"Duplicate watchlist id: {item.id}")
        seen_ids.add(item.id)

        if item.symbol:
            market_symbol = (item.market, item.symbol)
            if market_symbol in seen_market_symbols:
                raise WatchlistValidationError(
                    f"Duplicate watchlist symbol {item.symbol} in market {item.market}"
                )
            seen_market_symbols.add(market_symbol)

        normalized.append(item)

    return tuple(normalized)


def default_watchlist_items() -> Tuple[WatchlistItem, ...]:
    """Return the one-time default watchlist used only for first initialization."""
    return validate_watchlist_items(
        [
            _default_item("wl-googl", "Alphabet", ["Google"], "us", "GOOGL", True, True),
            _default_item("wl-nvda", "Nvidia", [], "us", "NVDA", True, True),
            _default_item("wl-aapl", "Apple", [], "us", "AAPL", True, True),
            _default_item("wl-meta", "Meta", [], "us", "META", True, True),
            _default_item("wl-0700hk", "腾讯", ["Tencent"], "hk", "0700.HK", True, False),
            _default_item(
                "wl-mstr",
                "Strategy",
                ["MicroStrategy"],
                "us",
                "MSTR",
                True,
                True,
            ),
            _default_item("wl-hood", "Robinhood", [], "us", "HOOD", True, True),
            _default_item("wl-anthropic", "Anthropic", [], "us", "ANT", True, False),
            _default_item("wl-spacex", "SpaceX", [], "us", "SPCX", True, False),
            _default_item("wl-openai", "OpenAI", [], "us", None, True, False),
            _default_item("wl-deepseek", "DeepSeek", ["深度求索"], "us", None, True, False),
            _default_item("wl-bytedance", "ByteDance", ["字节跳动"], "us", None, True, False),
            _default_item("wl-amd", "AMD", [], "us", "AMD", True, True),
            _default_item("wl-msft", "Microsoft", [], "us", "MSFT", True, True),
            _default_item("wl-orcl", "Oracle", [], "us", "ORCL", True, False),
            _default_item("wl-amzn", "Amazon", [], "us", "AMZN", True, True),
            _default_item("wl-avgo", "Broadcom", [], "us", "AVGO", True, False),
            _default_item("wl-mu", "Micron", [], "us", "MU", True, False),
            _default_item("wl-btc", "BTC", ["Bitcoin", "比特币"], "crypto", "BTC", True, True),
            _default_item("wl-eth", "ETH", ["Ethereum", "以太坊"], "crypto", "ETH", True, True),
            _default_item("wl-qqq", "QQQ", [], "us", "QQQ", False, True),
        ]
    )


def document_from_payload(version: int, payload: Any) -> WatchlistDocument:
    """Build a watchlist document from a stored payload.

    Args:
        version: Stored document version.
        payload: JSON object or decoded mapping with an items list.

    Returns:
        A validated watchlist document.

    Raises:
        WatchlistValidationError: If the payload is not a valid document.
    """
    if not isinstance(payload, Mapping):
        raise WatchlistValidationError("Watchlist payload must be an object")
    raw_items = payload.get("items", [])
    if raw_items is None:
        raw_items = []
    items = validate_watchlist_items(raw_items)
    return WatchlistDocument(version=int(version), items=items)


def _default_item(
    item_id: str,
    name: str,
    aliases: Iterable[str],
    market: str,
    symbol: Optional[str],
    news_enabled: bool,
    market_enabled: bool,
) -> Dict[str, Any]:
    return {
        "id": item_id,
        "name": name,
        "aliases": list(aliases),
        "market": market,
        "symbol": symbol,
        "news_enabled": news_enabled,
        "market_enabled": market_enabled,
    }


def _normalize_item(raw_item: WatchlistItemInput, index: int) -> WatchlistItem:
    if isinstance(raw_item, WatchlistItem):
        raw_mapping: Mapping[str, Any] = raw_item.to_dict()
    elif isinstance(raw_item, Mapping):
        raw_mapping = raw_item
    else:
        raise WatchlistValidationError(f"Watchlist item {index} must be an object")

    item_id = _required_text(raw_mapping.get("id"), f"Watchlist item {index} id")
    name = _required_text(raw_mapping.get("name"), f"Watchlist item {item_id} name")
    market = _required_text(raw_mapping.get("market"), f"Watchlist item {item_id} market")
    market = market.lower()
    if market not in ALLOWED_MARKETS:
        raise WatchlistValidationError(f"Watchlist item {item_id} has unsupported market: {market}")

    aliases = _normalize_aliases(raw_mapping.get("aliases"), item_id)
    symbol = _normalize_symbol(raw_mapping.get("symbol"), item_id)
    news_enabled = _normalize_bool(
        raw_mapping.get("news_enabled"),
        f"Watchlist item {item_id} news_enabled",
        default=False,
    )
    market_enabled = _normalize_bool(
        raw_mapping.get("market_enabled"),
        f"Watchlist item {item_id} market_enabled",
        default=False,
    )
    if market_enabled and not symbol:
        raise WatchlistValidationError(
            f"Watchlist item {item_id} needs a symbol when market watching is enabled"
        )

    return WatchlistItem(
        id=item_id,
        name=name,
        aliases=aliases,
        market=market,
        symbol=symbol,
        news_enabled=news_enabled,
        market_enabled=market_enabled,
    )


def _required_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WatchlistValidationError(f"{field_name} cannot be empty")
    return value.strip()


def _normalize_aliases(value: Any, item_id: str) -> Tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise WatchlistValidationError(f"Watchlist item {item_id} aliases must be a list")

    aliases: List[str] = []
    seen = set()
    for alias in value:
        if not isinstance(alias, str) or not alias.strip():
            raise WatchlistValidationError(
                f"Watchlist item {item_id} aliases must be non-empty strings"
            )
        normalized = alias.strip()
        key = normalized.lower()
        if key in seen:
            continue
        seen.add(key)
        aliases.append(normalized)
    return tuple(aliases)


def _normalize_symbol(value: Any, item_id: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise WatchlistValidationError(f"Watchlist item {item_id} symbol must be a string")
    symbol = value.strip()
    if not symbol:
        return None
    return symbol.upper()


def _normalize_bool(value: Any, field_name: str, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise WatchlistValidationError(f"{field_name} must be a boolean")
