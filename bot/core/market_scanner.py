"""
RUNECLAW Market Scanner -- detects tradeable opportunities.
Fetches top movers from spot + futures markets, screens for volume
anomalies and momentum, classifies by asset category, and emits
structured MarketSignal objects for downstream analysis.

Supported universes:
  - "all_markets" (default) — spot crypto + ALL TradFi futures in one scan
  - "all"        — spot crypto only
  - "solana"     — Solana ecosystem priority
  - "stocks"     — US stock tokenized perps
  - "hybrid"     — crypto + stocks combined
  - Single-category: "metals", "commodities", "etfs", "pre_ipo", "tradfi"
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime
from bot.compat import UTC
from typing import TYPE_CHECKING, Any, Optional, cast

import ccxt.async_support as ccxt

from bot.config import (
    CONFIG, SOLANA_ECOSYSTEM_SYMBOLS, US_STOCK_SYMBOLS,
    METAL_PERPETUALS, COMMODITY_PERPETUALS, PRE_IPO_PERPETUALS,
    ETF_PERPETUALS, TRADFI_PERPETUALS, STOCK_PERPETUALS, TAIWAN_STOCK_PERPETUALS,
    PRIORITY_SYMBOLS,
)
from bot.utils.logger import audit, system_log
from bot.utils.models import MarketSignal

if TYPE_CHECKING:  # annotation only; the module is imported lazily in scan_venue
    from bot.core.venue_scan import VenueScan


# ── Symbol → Category classification ────────────────────────────
_METAL_SET = set(METAL_PERPETUALS)
_COMMODITY_SET = set(COMMODITY_PERPETUALS)
_PRE_IPO_SET = set(PRE_IPO_PERPETUALS)
_ETF_SET = set(ETF_PERPETUALS)
_TRADFI_SET = set(TRADFI_PERPETUALS)
_STOCK_SET = set(US_STOCK_SYMBOLS)
_PRIORITY_SET = set(PRIORITY_SYMBOLS)
_STOCK_PERP_SET = set(STOCK_PERPETUALS) | set(TAIWAN_STOCK_PERPETUALS)


def has_futures_market(scanner_instance, symbol: str) -> bool:
    """Check if a symbol has a futures market on the exchange.
    
    Uses the cached set from the last scan cycle. If cache is empty
    (first scan not yet completed), returns True (optimistic).
    """
    if not scanner_instance._futures_symbols:
        return True  # no cache yet, assume available
    spot_fmt = symbol.split(":")[0] if ":" in symbol else symbol
    return spot_fmt in scanner_instance._futures_symbols


def _is_stock_suffix_base(symbol: str) -> bool:
    """Bitget's own naming convention for tokenized-equity perps it lists
    without a bare-ticker name: base ends in "STOCK" (QNTSTOCK, RTXSTOCK…).
    Lets NEW stock listings enter the universe between config updates."""
    base = symbol.split("/")[0]
    return len(base) > 5 and base.endswith("STOCK")


def _class_scan_enabled(category: str) -> bool:
    """Per-class TradFi toggle for the all_markets scan (evidence-driven —
    see the SCAN_CLASS_* config comments). Crypto and unknown categories
    are always on; explicit single-category universes bypass this."""
    return {
        "Commodity": CONFIG.scan_class_commodities,
        "Stock": CONFIG.scan_class_stocks,
        "Metal": CONFIG.scan_class_metals,
        "ETF": CONFIG.scan_class_etfs,
        "Pre-IPO": CONFIG.scan_class_pre_ipo,
    }.get(category, True)


# Hyperliquid builder-market classification (bases are "XYZ-<NAME>").
# HL-native cross-asset perps (WTI $120M/day, S&P 500, gold, natgas,
# memory-sector equities…) that exist on no CEX — discoverable only via
# the venue-native scan overlay when the active trading venue is
# Hyperliquid. Unknown XYZ- names default to Stock (equities dominate
# the builder listings).
_HL_BUILDER_CLASS: dict[str, str] = {
    "CL": "Commodity", "BRENTOIL": "Commodity", "NATGAS": "Commodity",
    "GOLD": "Metal", "SILVER": "Metal",
    "SP500": "ETF", "XYZ100": "ETF", "EWY": "ETF",
}


def _ticker_time(tick: dict) -> Optional[datetime]:
    """When the venue says this ticker was taken, or None when it does not say.

    ccxt's unified ``timestamp`` is epoch milliseconds or None. A bool, a
    non-number, a non-finite or a non-positive value is not a time, and is
    None here rather than a guess: absent is not a measurement.
    """
    raw = tick.get("timestamp") if isinstance(tick, dict) else None
    if raw is None or isinstance(raw, bool):
        return None
    try:
        ms = float(raw)
    except (TypeError, ValueError):
        return None
    if ms != ms or ms in (float("inf"), float("-inf")) or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _classify_symbol(symbol: str) -> str:
    """Return the asset category for a given symbol."""
    base = symbol.split("/")[0]
    if base.startswith("XYZ-"):
        return _HL_BUILDER_CLASS.get(base[4:], "Stock")
    if symbol in _METAL_SET:
        return "Metal"
    if symbol in _COMMODITY_SET:
        return "Commodity"
    if symbol in _PRE_IPO_SET:
        return "Pre-IPO"
    if symbol in _ETF_SET:
        return "ETF"
    if symbol in _STOCK_PERP_SET or symbol in _STOCK_SET:
        return "Stock"
    if _is_stock_suffix_base(symbol):
        return "Stock"  # auto-discovered *STOCK listing not yet in config
    return "Crypto"


# Category display config: (icon, sort_priority)
CATEGORY_META: dict[str, tuple[str, int]] = {
    "Crypto":    ("\U0001f4b0", 0),
    "Metal":     ("\u2699\ufe0f", 1),
    "Commodity": ("\U0001f6e2\ufe0f", 2),
    "ETF":       ("\U0001f4ca", 3),
    "Pre-IPO":   ("\U0001f680", 4),
    "Stock":     ("\U0001f4c8", 5),
}

_DEFAULT_CATEGORY_ICON = "\U0001f4b0"  # \ud83d\udcb0 (crypto), fallback for unknown cats


def category_icon(category: str) -> str:
    """Display emoji for an asset category (fallback = crypto coin)."""
    return CATEGORY_META.get(category, (_DEFAULT_CATEGORY_ICON, 99))[0]


def category_sort_key(category: str) -> int:
    """Display-order priority for a category (Crypto=0 \u2026 Stock=5, unknown=99)."""
    return CATEGORY_META.get(category, ("", 99))[1]


def category_for_symbol(symbol: str) -> str:
    """Asset category for a raw symbol string (e.g. a TradeIdea.asset that has
    no asset_category field). Delegates to the scanner's classifier."""
    return _classify_symbol(symbol)


def group_by_category(items: list, key: Any) -> "dict[str, list]":
    """Group ``items`` into an insertion-stable dict ``category -> [items]``,
    with categories ordered by their CATEGORY_META display priority.

    ``key`` maps an item to its category string \u2014 e.g. ``lambda s: s.asset_category``
    for MarketSignals, or ``lambda i: category_for_symbol(i.asset)`` for
    TradeIdeas. The single shared primitive every scan/signal renderer uses so
    category grouping is identical everywhere.
    """
    by_cat: dict[str, list] = {}
    for it in items:
        by_cat.setdefault(key(it), []).append(it)
    return {c: by_cat[c] for c in sorted(by_cat, key=category_sort_key)}


class MarketScanner:
    """Scans the Bitget spot + futures markets for actionable signals."""

    def __init__(self) -> None:
        self._exchange: Optional[ccxt.Exchange] = None
        self._futures_exchange: Optional[ccxt.Exchange] = None
        self._volume_history: dict[str, list[float]] = {}  # rolling window
        self._lock = threading.RLock()
        # GETCLAW: cache of symbols with valid futures markets.
        # Built from fetch_tickers(USDT-FUTURES) response each scan cycle.
        # Spot symbols not in this set are filtered out before analysis.
        self._futures_symbols: set[str] = set()
        self._futures_symbols_raw: set[str] = set()  # raw exchange format
        # Venue-native data client (non-Bitget active venue only)
        self._venue_data_exchange: Optional[ccxt.Exchange] = None
        self._venue_data_exchange_id: Optional[str] = None
        # Keyless clients for `/scan <venue>`, one per venue id — separate
        # from the active-venue client above on purpose (see venue_data_exchange).
        self._venue_clients: dict[str, ccxt.Exchange] = {}
        # One ccxt client per (event loop, slot). The scan batch runs on a
        # worker loop (bot/core/scan_lane.py) and the gateway stays on the
        # engine loop. A client opened on one cannot serve the other, and
        # sharing one client would put a website read behind the batch's
        # rate limiter for as long as the batch takes.
        self._loop_clients: dict[tuple[int, str], ccxt.Exchange] = {}
        # New-listing detection (bot/core/catalog_watch.py) — diffs the
        # futures catalog each scan against a persisted seen-set; the
        # proactive monitor drains and alerts.
        from bot.core.catalog_watch import CatalogWatch
        self._catalog_watch = CatalogWatch()

    async def _client_on_this_loop(self, slot: str, factory):
        """The client for ``slot`` on the loop that is running now.

        Created on first use and never handed to another loop. ``factory``
        is called with no arguments and returns a new ccxt client.
        """
        try:
            lid = id(asyncio.get_running_loop())
        except RuntimeError:
            lid = 0
        key = (lid, slot)
        client = self._loop_clients.get(key)
        if client is not None:
            return client
        client = factory()
        self._loop_clients[key] = client
        return client

    async def _get_exchange(self) -> ccxt.Exchange:
        """Spot exchange for crypto/stock scanning.

        Market data is ALWAYS production: Bitget demo trading is a separate
        matching engine whose candles/liquidity measure the wrong market (see
        tests/test_data_loader_venue.py), so scanning must never opt into it
        even when order execution runs in demo mode.
        """
        def _build():
            return ccxt.bitget({
                "aiohttp_trust_env": True,  # honor HTTPS_PROXY/CA env (no-op without proxy)
                "timeout": CONFIG.market_data_timeout_ms,
                "enableRateLimit": True,
            })
        client = await self._client_on_this_loop("spot", _build)
        # The attribute is the client this process closes on shutdown when
        # the scan lane was never started. It must not be replaced by a
        # client that belongs to the other loop.
        if self._exchange is None:
            self._exchange = client
        return client

    async def _get_futures_exchange(self) -> ccxt.Exchange:
        """Futures (swap) exchange for TradFi perpetuals scanning.

        Always production for the same reason as _get_exchange.
        """
        def _build():
            return ccxt.bitget({
                "aiohttp_trust_env": True,  # honor HTTPS_PROXY/CA env (no-op without proxy)
                "timeout": CONFIG.market_data_timeout_ms,
                "enableRateLimit": True,
                "options": {
                    "defaultType": "swap",
                },
            })
        client = await self._client_on_this_loop("futures", _build)
        if self._futures_exchange is None:
            self._futures_exchange = client
        return client

    async def _get_venue_data_exchange(self) -> Optional[ccxt.Exchange]:
        """Public (keyless) market-data client for the ACTIVE trading venue
        when it is not Bitget — the data path for venue-native symbols the
        venue overlay discovers. None on Bitget; cached per venue id and
        rebuilt automatically after a /venue switch."""
        from bot.core.venues import get_venue
        venue = get_venue()
        if venue.id == "bitget":
            return None
        slot = f"venue:{venue.id}"
        if self._venue_data_exchange_id != venue.id:
            # A /venue switch: every loop's client for the old venue goes.
            for key in [k for k in self._loop_clients
                        if k[1].startswith("venue:") and k[1] != slot]:
                old = self._loop_clients.pop(key, None)
                if old is not None:
                    try:
                        await old.close()
                    except Exception:
                        pass
            self._venue_data_exchange = None
            self._venue_data_exchange_id = venue.id

        def _build():
            return getattr(ccxt, venue.id)({
                "aiohttp_trust_env": True,
                "timeout": CONFIG.market_data_timeout_ms,
                "enableRateLimit": True,
                "options": {"defaultType": "swap"},
            })

        # One client per event loop, the futures client's rule. This one was
        # shared: the scan lane and the engine loop both read the active
        # venue's market data through it, and ccxt's session is bound to the
        # loop that opened it ("Timeout context manager should be used
        # inside a task" on the second loop).
        client = await self._client_on_this_loop(slot, _build)
        if self._venue_data_exchange is None:
            self._venue_data_exchange = client
        return client

    async def venue_data_exchange(self, venue_id: str) -> ccxt.Exchange:
        """Public (keyless) market-data client for ANY venue, cached per id.

        The data path for `/scan <venue>`, which looks at a venue whether or
        not anyone trades there. Bitget is the futures client the engine
        already holds. `_get_venue_data_exchange` — the ACTIVE venue's
        client, rebuilt on a /venue switch and routed to by the engine for
        :USDC symbols — is a separate cache on purpose: an on-demand look at
        Bybit must not evict the client the engine is analysing with.
        """
        from bot.core.venues import get_venue
        venue = get_venue(venue_id)
        if venue.id == "bitget":
            return await self._get_futures_exchange()
        client = self._venue_clients.get(venue.id)
        if client is None:
            factory = getattr(ccxt, getattr(venue, "ccxt_id", "") or venue.id)
            # The venue's own host and market type: Bybit EU is ccxt's Bybit
            # class on api.bybit.eu, reading spot. Without it `/scan bybiteu`
            # read bybit.com's perps under Bybit EU's name.
            client = factory({
                "aiohttp_trust_env": True,
                "timeout": CONFIG.market_data_timeout_ms,
                "enableRateLimit": True,
                **venue.data_client_config(),
            })
            self._venue_clients[venue.id] = client
        return client

    async def scan_venue(self, venue_id: str) -> VenueScan:
        """`/scan <venue>`: one venue's own market list, ranked by 24h move.

        Three outcomes, kept apart on purpose (see bot/core/venue_scan.py):
        the venue answered with movers, answered with none above the volume
        floor, or did not answer — `error` set, and `signals`/`markets` say
        nothing. The overlay this grew from returns [] for the last two
        alike, which an overlay can afford and a command cannot.

        A ticker that reports no 24h move keeps `change_pct_24h = None` and
        sorts last: `_process_ticker` writes 0.0 for a missing percentage,
        and 0.0 is also a real, measured, flat market.
        """
        from bot.core.venue_scan import VenueScan
        from bot.core.venues import get_venue, valid_venue_ids

        vid = (venue_id or "").strip().lower()
        if vid not in valid_venue_ids():
            raise ValueError(f"unknown venue '{venue_id}' "
                             f"(valid: {', '.join(valid_venue_ids())})")
        venue = get_venue(vid)
        out = VenueScan(venue_id=venue.id, display_name=venue.display_name)
        try:
            exchange = await self.venue_data_exchange(venue.id)
            tickers = await exchange.fetch_tickers()
        except Exception as exc:
            out.error = f"{type(exc).__name__}: {str(exc)[:160]}"
            audit(system_log, f"Venue scan {venue.id} failed: {exc}",
                  action="scan", result="PARTIAL")
            return out
        tickers = tickers or {}
        out.markets = len(tickers)
        for symbol, tick in tickers.items():
            if not isinstance(tick, dict):
                continue
            category = _classify_symbol(symbol)
            min_vol = (CONFIG.min_crypto_volume_usd if category == "Crypto"
                       else CONFIG.min_tradfi_volume_usd)
            sig = self._process_ticker(symbol, tick, min_vol=min_vol)
            if sig is None:
                continue
            if tick.get("percentage") is None:
                sig.change_pct_24h = None
            out.signals.append(sig)
        out.signals.sort(key=lambda s: (s.change_pct_24h is None,
                                        -abs(s.change_pct_24h or 0.0)))
        top_n = max(1, int(getattr(CONFIG, "top_movers_count", 20) or 20))
        out.signals = out.signals[:top_n]
        audit(system_log,
              f"Venue scan {venue.id}: {len(out.signals)} of {out.markets} markets",
              action="scan", result="OK" if out.signals else "EMPTY",
              data={"venue": venue.id, "markets": out.markets,
                    "count": len(out.signals)})
        return out

    # ── Main scan entry point ────────────────────────────────────

    async def scan(self) -> list[MarketSignal]:
        """
        Fetch tickers, rank by 24h change, filter for volume spikes.
        Returns the top N signals sorted by momentum, with asset_category set.
        """
        from bot.config import RUNTIME
        from bot.core.testnet_book import note_primary_book
        note_primary_book()
        universe = RUNTIME.asset_universe

        # Futures-only universes
        FUTURES_UNIVERSES: dict[str, set[str]] = {
            "metals": _METAL_SET,
            "commodities": _COMMODITY_SET,
            "pre_ipo": _PRE_IPO_SET,
            "etfs": _ETF_SET,
            "tradfi": _TRADFI_SET,
        }

        if universe == "all_markets":
            # ── Unified scan: spot + futures in parallel ──
            return await self._scan_all_markets()
        elif universe in FUTURES_UNIVERSES:
            return await self._scan_futures(FUTURES_UNIVERSES[universe])
        else:
            return await self._scan_spot(universe)

    # ── Unified all-markets scan ─────────────────────────────────

    async def _scan_all_markets(self) -> list[MarketSignal]:
        """Fetch spot crypto AND futures TradFi tickers in parallel."""
        spot_task = self._fetch_spot_tickers()
        futures_task = self._fetch_futures_tickers()

        spot_result: Any
        futures_result: Any
        spot_result, futures_result = await asyncio.gather(
            spot_task, futures_task, return_exceptions=True,
        )
        # WHICH VENUE ANSWERED, recorded beside the signals. `return_exceptions`
        # folds a venue that did not answer into an empty half of the universe,
        # and an empty list at the end reads as "no signals" — a market claim
        # from a read that failed. The type name only: a driver's message can
        # carry a host or a key, and this reading is printed on a chat card.
        self.last_fetch_errors = {
            "spot": None if isinstance(spot_result, dict) else type(spot_result).__name__,
            "futures": None if isinstance(futures_result, dict) else type(futures_result).__name__,
        }

        signals: list[MarketSignal] = []
        seen_symbols: set[str] = set()

        # GETCLAW: build futures symbol cache from the futures ticker response.
        # This lets us reject spot-only tokens BEFORE wasting LLM analysis time.
        if isinstance(futures_result, dict):
            self._futures_symbols_raw = set(futures_result.keys())
            # Build spot-format lookup: "BTC/USDT:USDT" → "BTC/USDT"
            self._futures_symbols = set()
            for fs in self._futures_symbols_raw:
                # Strip :USDT suffix to match spot format
                spot_fmt = fs.split(":")[0] if ":" in fs else fs
                self._futures_symbols.add(spot_fmt)
            # New-listing detection — reuses this cycle's tickers, no
            # extra API calls; fail-open inside.
            if getattr(CONFIG, "catalog_watch_enabled", True):
                self._catalog_watch.observe(self._futures_symbols_raw,
                                            futures_result)
            # Counterfactual shadow book tick — same free ticker map;
            # advances paper fills/exits of gate-rejected ideas so every
            # gate carries a measured price tag. Fail-open.
            if getattr(CONFIG, "shadow_book_enabled", False):
                try:
                    from bot.core.shadow_book import SHADOW_BOOK
                    SHADOW_BOOK.update(futures_result)
                except Exception as _sb_exc:
                    system_log.debug("shadow book tick skipped: %s", _sb_exc)
                # Deep Scan's own ledger rides the same map. Its own try: a
                # fault in one book must not skip the other's tick.
                try:
                    from bot.core.deepscan_shadow import DEEPSCAN_SHADOW
                    DEEPSCAN_SHADOW.update(futures_result)
                except Exception as _ds_exc:
                    system_log.debug("deepscan shadow tick skipped: %s", _ds_exc)

        # ── Crypto discovery ─────────────────────────────────────────
        # FUTURES-FIRST (default): the crypto universe is gated on the
        # USDT-FUTURES perp's 24h volume — the market this bot actually
        # trades. The legacy spot path measured SPOT volume (systematically
        # different liquidity) and silently excluded perp-only listings.
        # Symbols with a spot pair are emitted in spot form so every
        # existing analysis path is unchanged; perp-only symbols are
        # emitted in futures form ("X/USDT:USDT") and the engine routes
        # their data fetches to the futures exchange.
        _vol_source = str(getattr(CONFIG, "scan_volume_source", "futures")).lower()
        if _vol_source != "spot" and isinstance(futures_result, dict):
            spot_symbols = set(spot_result.keys()) if isinstance(spot_result, dict) else set()
            perp_only = 0
            for symbol, tick in futures_result.items():
                if symbol in _TRADFI_SET or _is_stock_suffix_base(symbol):
                    continue  # TradFi handled by its own pass below
                spot_fmt = symbol.split(":")[0] if ":" in symbol else symbol
                if not spot_fmt.endswith("/USDT"):
                    continue
                emit_symbol = spot_fmt if spot_fmt in spot_symbols else symbol
                if emit_symbol == symbol:
                    perp_only += 1
                sig = self._process_ticker(emit_symbol, tick,
                                           min_vol=CONFIG.min_crypto_volume_usd)
                if sig:
                    seen_symbols.add(emit_symbol)
                    signals.append(sig)
            if perp_only > 0:
                audit(system_log,
                      f"Futures-first scan: {perp_only} perp-only listings included",
                      action="scan_filter", result="OK")
        elif isinstance(spot_result, dict):
            # Legacy spot-volume path (SCAN_VOLUME_SOURCE=spot)
            filtered_count = 0
            for symbol, tick in spot_result.items():
                if not symbol.endswith("/USDT"):
                    continue
                # GETCLAW: skip spot-only symbols (no futures = can't trade)
                if self._futures_symbols and symbol not in self._futures_symbols:
                    filtered_count += 1
                    continue
                sig = self._process_ticker(symbol, tick, min_vol=CONFIG.min_crypto_volume_usd)
                if sig:
                    seen_symbols.add(symbol)
                    signals.append(sig)
            if filtered_count > 0:
                audit(system_log,
                      f"Futures filter: {filtered_count} spot-only symbols skipped",
                      action="scan_filter", result="OK")
        else:
            audit(system_log, f"Spot fetch error: {spot_result}",
                  action="scan", result="PARTIAL")

        # Process futures tickers (TradFi perpetuals). Curated lists plus
        # auto-discovery of Bitget's *STOCK-suffix equity listings, so a
        # new stock perp enters the universe without a config release
        # (still gated by min_tradfi_volume_usd and slot allocation).
        if isinstance(futures_result, dict):
            for symbol, tick in futures_result.items():
                if symbol not in _TRADFI_SET and not _is_stock_suffix_base(symbol):
                    continue
                if not _class_scan_enabled(_classify_symbol(symbol)):
                    continue
                sig = self._process_ticker(symbol, tick, min_vol=CONFIG.min_tradfi_volume_usd)
                if sig:
                    seen_symbols.add(symbol)
                    signals.append(sig)
        else:
            audit(system_log, f"Futures fetch error: {futures_result}",
                  action="scan", result="PARTIAL")

        # Venue-native overlay: when the ACTIVE trading venue is not Bitget,
        # also scan the venue's own catalog — markets Bitget cannot see
        # (Hyperliquid builder perps: WTI, S&P 500, gold, natgas…). Bases
        # already discovered on Bitget are skipped (same underlying).
        try:
            venue_sigs = await self._scan_active_venue_extra(seen_symbols)
            for sig in venue_sigs:
                seen_symbols.add(sig.symbol)
            signals.extend(venue_sigs)
        except Exception as exc:
            audit(system_log, f"Venue-native overlay failed: {exc}",
                  action="scan", result="PARTIAL")

        if not signals:
            audit(system_log, "All-markets scan: no signals",
                  action="scan", result="EMPTY")
            return []

        # Sort by absolute momentum, then allocate slots per category
        signals.sort(key=lambda s: abs(s.momentum_score), reverse=True)
        top = self._allocate_slots(signals)

        self._evict_stale(seen_symbols)

        cats: dict[str, int] = {}
        for s in top:
            cats[s.asset_category] = cats.get(s.asset_category, 0) + 1
        audit(system_log,
              f"All-markets scan: {len(top)} signals from {len(signals)} pairs",
              action="scan", result="OK",
              data={"count": len(top), "categories": cats})
        return top

    async def _scan_active_venue_extra(
            self, seen_symbols: set[str]) -> list[MarketSignal]:
        """Venue-native market discovery (SCAN_VENUE_NATIVE_MARKETS).

        Only active when the operator's trading venue is NOT Bitget: pulls
        the active venue's own tickers and admits markets whose base is not
        already in the universe — on Hyperliquid that is the XYZ- builder
        perps (classified via _HL_BUILDER_CLASS) and HL-only crypto. Floors:
        min_tradfi_volume_usd for TradFi classes, min_crypto_volume_usd for
        crypto. Fail-open: any venue error returns [] and the Bitget scan
        stands alone. Zero-cost no-op while trading on Bitget.
        """
        if not getattr(CONFIG, "scan_venue_native_markets", True):
            return []
        exchange = await self._get_venue_data_exchange()
        if exchange is None:
            return []  # Bitget active — its own scan already covers it
        try:
            tickers = await exchange.fetch_tickers()
        except Exception as exc:
            audit(system_log, f"Venue-native tickers failed: {exc}",
                  action="scan", result="PARTIAL")
            return []

        seen_bases = {s.split("/")[0].split(":")[0] for s in seen_symbols}
        out: list[MarketSignal] = []
        for symbol, tick in (tickers or {}).items():
            base = symbol.split("/")[0]
            if base in seen_bases:
                continue  # same underlying already discovered on Bitget
            category = _classify_symbol(symbol)
            if category != "Crypto" and not _class_scan_enabled(category):
                continue
            min_vol = (CONFIG.min_crypto_volume_usd if category == "Crypto"
                       else CONFIG.min_tradfi_volume_usd)
            sig = self._process_ticker(symbol, tick, min_vol=min_vol)
            if sig:
                out.append(sig)
        if out:
            cats: dict[str, int] = {}
            for s in out:
                cats[s.asset_category] = cats.get(s.asset_category, 0) + 1
            audit(system_log,
                  f"Venue-native overlay: {len(out)} extra market(s) from the "
                  f"active venue", action="scan", result="OK",
                  data={"count": len(out), "categories": cats})
        return out

    def _allocate_slots(self, signals: list[MarketSignal]) -> list[MarketSignal]:
        """
        Smart slot allocation that guarantees TradFi coverage.

        Allocation order:
          1. Non-Crypto (TradFi) slots are RESERVED first (metals, stocks, ETFs,
             commodities, pre-IPO) so the crypto-heavy priority list can't crowd
             them out. With ``scan_tradfi_full_coverage`` ON (default) EVERY
             present TradFi perp is reserved; otherwise ``scan_min_per_category``
             per category.
          2. Priority symbols (from PRIORITY_SYMBOLS) — capped to leave the
             reserved TradFi slots intact.
          3. Fill the reserved TradFi slots.
          4. Remaining slots filled by strongest movers overall.

        Bug fix: previously priority symbols were added first with no cap and
        the final ``result[:max_total]`` truncation cut whatever was appended
        last — which was exactly the category entries. Once the crypto
        PRIORITY_SYMBOLS list grew toward ``top_movers_count``, every
        metal/stock/ETF slot was silently truncated to zero, so those markets
        never reached analysis. TradFi is now reserved up front.
        """
        max_total = CONFIG.top_movers_count
        full_coverage = CONFIG.scan_tradfi_full_coverage
        min_per_cat = max(1, CONFIG.scan_min_per_category)

        by_cat: dict[str, list[MarketSignal]] = {}
        for s in signals:
            by_cat.setdefault(s.asset_category, []).append(s)

        # 0. Drop classes whose REFERENCE market is closed. A stock perp trades
        #    around the clock, but its candles only flow while Wall Street
        #    does; overnight the MTF fetch for NFLX/HOOD/BBSTOCK stalls to the
        #    90s per-symbol cap and the sweep burns minutes on symbols that
        #    cannot produce a thesis. 2026-09-03 00:xx UTC: 163 timeouts in 36
        #    batches, "mtf x96", every named symbol a US-stock perp, 33 analyze
        #    phases cancelled in a row -- and the reservation below was holding
        #    slots for them AHEAD of crypto.
        #
        #    The clock is order_rules.reference_session_state, the seam M-21
        #    built; black_swan was its only caller and the scanner never asked.
        #    Only "closed" drops. "unknown" (no tzdata) keeps the class: a
        #    sweep that skipped stock perps forever because a container lacked
        #    a timezone package, logging "session closed" as the reason, would
        #    be a measurement manufactured from a failed read.
        #
        #    Recorded on self so /status can say the universe shrank and why --
        #    "4 of 60" with no explanation reads as a smaller market, not a
        #    closed one.
        self._session_dropped = {}
        try:
            from bot.core.order_rules import reference_session_state
            _now = datetime.now(UTC)
            for _cat in list(by_cat):
                if reference_session_state(_cat, _now) == "closed":
                    self._session_dropped[_cat] = len(by_cat.pop(_cat))
            if self._session_dropped:
                system_log.info("Sweep: skipped %s -- reference session closed",
                                ", ".join(f"{k} x{v}" for k, v in self._session_dropped.items()))
        except Exception as _exc:
            # The clock failing must not cost the sweep; it costs only the
            # optimisation. The universe stays whole and nothing is reported
            # as dropped, because nothing was.
            system_log.debug("session gate skipped: %s", _exc)
        if self._session_dropped:
            # Steps 2 and 4 walk `signals`, not `by_cat`: dropping a class
            # from the category map alone let every stock perp back in through
            # the final fill pass. The first run of the test caught exactly
            # that -- the log said "skipped Stock x3" and the output had them.
            signals = [s for s in signals if s.asset_category not in self._session_dropped]

        # 1. Reserve slots for each PRESENT non-Crypto category. Crypto is
        #    deliberately excluded — it is already saturated by the priority
        #    list and the fill pass, so it needs no reservation. Full-coverage
        #    reserves the entire (small, curated) TradFi universe; the reserve
        #    is still bounded by max_total so crypto keeps whatever is left.
        non_crypto_cats = sorted(
            (c for c in by_cat if c != "Crypto"),
            key=lambda c: CATEGORY_META.get(c, ("", 99))[1],
        )

        def _cat_quota(cat: str) -> int:
            n = len(by_cat[cat])
            return n if full_coverage else min(min_per_cat, n)

        reserved = min(max_total, sum(_cat_quota(c) for c in non_crypto_cats))
        priority_budget = max(0, max_total - reserved)

        result: list[MarketSignal] = []
        used: set[str] = set()

        # 2. Priority symbols — always included, but capped at priority_budget so
        #    the reserved TradFi slots survive the final truncation.
        for s in signals:
            if len(result) >= priority_budget:
                break
            if s.symbol in _PRIORITY_SET and s.symbol not in used:
                result.append(s)
                used.add(s.symbol)

        # 3. Fill the reserved TradFi slots (full universe or per-category min),
        #    never exceeding max_total.
        for cat in non_crypto_cats:
            quota = _cat_quota(cat)
            count = 0
            for s in by_cat[cat]:
                if len(result) >= max_total:
                    break
                if s.symbol not in used:
                    result.append(s)
                    used.add(s.symbol)
                    count += 1
                    if count >= quota:
                        break

        # 4. Fill remaining from overall top movers (crypto + any leftover TradFi)
        if len(result) < max_total:
            for s in signals:
                if s.symbol not in used:
                    result.append(s)
                    used.add(s.symbol)
                    if len(result) >= max_total:
                        break

        return result[:max_total]

    # ── Spot-only scan ───────────────────────────────────────────

    async def _scan_spot(self, universe: str) -> list[MarketSignal]:
        """Original spot-only scan logic."""
        try:
            tickers = await self._fetch_spot_tickers()
        except Exception as exc:
            audit(system_log, f"Scanner exchange error: {exc}",
                  action="scan", result="ERROR")
            return []

        signals: list[MarketSignal] = []
        seen_symbols: set[str] = set()

        for symbol, tick in tickers.items():
            if not symbol.endswith("/USDT"):
                continue
            sig = self._process_ticker(symbol, tick, min_vol=CONFIG.min_crypto_volume_usd)
            if sig:
                seen_symbols.add(symbol)
                signals.append(sig)

        signals.sort(key=lambda s: abs(s.momentum_score), reverse=True)

        # Universe-specific filtering
        if universe == "solana":
            solana_set = set(SOLANA_ECOSYSTEM_SYMBOLS)
            sol = [s for s in signals if s.symbol in solana_set]
            other = [s for s in signals if s.symbol not in solana_set]
            top = (sol + other)[:CONFIG.top_movers_count]
        elif universe == "stocks":
            top = [s for s in signals if s.symbol in _STOCK_SET][:CONFIG.top_movers_count]
        elif universe == "hybrid":
            stock_sigs = [s for s in signals if s.symbol in _STOCK_SET]
            crypto_sigs = [s for s in signals if s.symbol not in _STOCK_SET]
            half = max(CONFIG.top_movers_count // 2, 5)
            top = (stock_sigs[:half] + crypto_sigs[:half])[:CONFIG.top_movers_count]
        else:
            top = signals[:CONFIG.top_movers_count]

        self._evict_stale(seen_symbols)
        audit(system_log, f"Scan complete: {len(top)} signals from {len(signals)} pairs",
              action="scan", result="OK", data={"count": len(top)})
        return top

    # ── Futures-only scan ────────────────────────────────────────

    async def _scan_futures(self, symbol_filter: set[str]) -> list[MarketSignal]:
        """Scan only futures perpetuals matching the given symbol set."""
        try:
            tickers = await self._fetch_futures_tickers()
        except Exception as exc:
            audit(system_log, f"Scanner futures error: {exc}",
                  action="scan", result="ERROR")
            return []

        signals: list[MarketSignal] = []
        seen_symbols: set[str] = set()

        for symbol, tick in tickers.items():
            if symbol not in symbol_filter:
                continue
            sig = self._process_ticker(symbol, tick, min_vol=CONFIG.min_tradfi_volume_usd)
            if sig:
                seen_symbols.add(symbol)
                signals.append(sig)

        signals.sort(key=lambda s: abs(s.momentum_score), reverse=True)
        top = signals[:CONFIG.top_movers_count]

        self._evict_stale(seen_symbols)
        audit(system_log, f"Futures scan: {len(top)} signals from {len(signals)} pairs",
              action="scan", result="OK", data={"count": len(top)})
        return top

    # ── Ticker fetchers ──────────────────────────────────────────

    async def _fetch_spot_tickers(self) -> dict:
        exchange = await self._get_exchange()
        return cast(dict, await exchange.fetch_tickers())

    async def _fetch_futures_tickers(self) -> dict:
        exchange = await self._get_futures_exchange()
        return cast(dict, await exchange.fetch_tickers(params={
            "productType": "USDT-FUTURES",
        }))

    # ── Shared processing ────────────────────────────────────────

    def _process_ticker(
        self, symbol: str, tick: dict, min_vol: float = 50_000,
    ) -> Optional[MarketSignal]:
        """Convert a raw ticker dict into a MarketSignal, or None if filtered."""
        # Skip delisted or suspended tickers
        if tick.get("active") is False:
            return None
        tick_status = tick.get("info", {}).get("status", "").lower()
        if tick_status in ("delisted", "suspended"):
            return None

        try:
            change = float(tick.get("percentage", 0) or 0)
            volume = float(tick.get("quoteVolume", 0) or 0)
            price = float(tick.get("last", 0) or 0)
        except (TypeError, ValueError):
            return None

        if price <= 0 or volume < min_vol:
            return None

        ratio, spike = self._measure_volume(symbol, volume)
        momentum = self._momentum_score(change, spike)
        category = _classify_symbol(symbol)

        return MarketSignal(
            symbol=symbol,
            price=price,
            change_pct_24h=round(change, 2),
            volume_usd_24h=round(volume, 2),
            volume_spike=spike,
            # The ratio the presets gate on, carried as measured. It used to
            # be computed for the flag and dropped, so the model's 0.0 stood
            # in for it and Momentum Hunter's 3x gate refused every live
            # signal. None is unmeasured, and does not clear a gate.
            volume_spike_ratio=None if ratio is None else round(ratio, 3),
            momentum_score=round(momentum, 3),
            timestamp=datetime.now(UTC),
            asset_category=category,
            # The venue's own time for this ticker; the line above is ours.
            ticker_ts=_ticker_time(tick),
        )

    # ── Internal helpers ─────────────────────────────────────────

    #: The multiple of its rolling average at which 24h turnover is a SPIKE.
    SPIKE_RATIO = 2.0

    def _detect_volume_spike(self, symbol: str, current_vol: float) -> bool:
        """True if turnover is >2x its rolling average AND large enough to mean it.

        The flag half of `_measure_volume`, which records this scan's volume
        and measures the ratio the flag is read from. One reading: the flag
        is the ratio past `SPIKE_RATIO`, never a second computation of it.

        A SPIKE NEEDS LIQUIDITY TO SPIKE FROM, and this is the mirror of the
        note `black_swan._MIN_BAR_NOTIONAL` already carries about collapses:
        a ratio over a baseline of nothing is arithmetically correct and means
        nothing. Here the only floor was `min_vol` in `_process_ticker`, and
        that answers a DIFFERENT QUESTION — "is this symbol worth scanning at
        all" — on a scale set per asset class:

            MIN_CRYPTO_VOLUME_USD   1,500,000
            MIN_TRADFI_VOLUME_USD       5,000

        Three hundred times apart, and the low one is where the tokenised
        equities live. A Stock or ETF perp sitting just over its listing floor
        doubles its 24h turnover on a few thousand dollars of trades — one
        modest order — and every such symbol then pages. Reported live: an
        overnight channel taking 60+ volume and anomaly messages, the named
        symbols being NFLX, DFEN and DIASTOCK.

        One number cannot answer both questions. The listing floor decides what
        is scanned; this one decides whether a multiple of it is worth
        believing, and it is deliberately flat across asset classes because the
        question — "did real money change hands" — does not vary by class.

        Tuneable rather than hard-coded: the right floor depends on the
        universe an operator scans, and `0` restores the previous behaviour
        for anyone who wants every multiple.
        """
        return self._measure_volume(symbol, current_vol)[1]

    def _measure_volume(self, symbol: str, current_vol: float) -> tuple[Optional[float], bool]:
        """(ratio, spike): this scan's turnover over the symbol's rolling
        average, and whether that is a spike. Records the scan.

        The ratio is None, UNMEASURED, when there are fewer than three prior
        scans to average, when that average is zero, or when the turnover is
        under `CONFIG.min_spike_notional_usd`: the docstring above says why a
        multiple over a baseline of nothing means nothing, and the gates that
        read the ratio (`volume_ratio_clears`) treat None as not clearing.
        A ratio is measured whether it is 0.4x or 5x; only a believable one
        is reported, and the flag is that ratio past `SPIKE_RATIO`.
        """
        # Note: rapid rescans may dampen spike detection as recent high volumes
        # are included in the baseline. This is acceptable for the 5-min scan interval.
        with self._lock:
            history = self._volume_history.setdefault(symbol, [])
            ratio: Optional[float] = None
            if len(history) >= 3:
                avg = sum(history) / len(history)
                if avg > 0 and current_vol >= CONFIG.min_spike_notional_usd:
                    ratio = current_vol / avg
            history.append(current_vol)
            if len(history) > 20:
                self._volume_history[symbol] = history[-20:]
        return ratio, (ratio is not None and ratio > self.SPIKE_RATIO)

    @staticmethod
    def _momentum_score(change_pct: float, volume_spike: bool) -> float:
        """
        Simple momentum heuristic in [-1, 1].
        Positive = bullish, negative = bearish.
        """
        base = max(min(change_pct / 10.0, 1.0), -1.0)
        if volume_spike:
            base *= 1.3
        return max(min(base, 1.0), -1.0)

    def _evict_stale(self, seen_symbols: set[str]) -> None:
        """Remove volume history for symbols not seen in this scan."""
        with self._lock:
            stale = [s for s in self._volume_history if s not in seen_symbols]
            for s in stale:
                del self._volume_history[s]
            if len(self._volume_history) > 500:
                excess = len(self._volume_history) - 500
                for key in list(self._volume_history)[:excess]:
                    del self._volume_history[key]

    async def close_this_loop(self) -> None:
        """Close clients opened on the loop that is running now.

        The scan lane calls this on its own loop. The gateway loop's
        ``close`` calls it too, and then releases the venue clients, which
        are not loop-keyed and must be closed from the loop that owns the
        process shutdown.
        """
        try:
            lid = id(asyncio.get_running_loop())
        except RuntimeError:
            lid = 0
        for key, client in list(self._loop_clients.items()):
            if key[0] != lid:
                continue
            self._loop_clients.pop(key, None)
            try:
                await client.close()
            except Exception:
                pass
            if client is self._exchange:
                self._exchange = None
            if client is self._futures_exchange:
                self._futures_exchange = None

    async def close(self) -> None:
        """Close this loop's clients, then the venue clients.

        A client left on ``_exchange`` by a caller that assigned it directly
        (not through ``_client_on_this_loop``) is closed here too.
        """
        await self.close_this_loop()
        if self._exchange is not None:
            try:
                await self._exchange.close()
            except Exception:
                pass
            self._exchange = None
        if self._futures_exchange is not None:
            try:
                await self._futures_exchange.close()
            except Exception:
                pass
            self._futures_exchange = None
        for client in list(self._venue_clients.values()):
            try:
                await client.close()
            except Exception:
                pass
        self._venue_clients = {}
