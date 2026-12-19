"""
RUNECLAW Portfolio Tracker -- paper trading ledger.

Upgraded with:
  - Entry price validation (prevents division by zero)
  - Proper daily PnL tracking with date boundaries
  - Peak equity tracking that's robust to edge cases
  - Trade result callback to risk engine for streak tracking
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from bot.compat import UTC
from pathlib import Path
from typing import Any, Optional, Callable, cast

from bot.config import CONFIG
from bot.utils.durable_io import fsync_dir
from bot.utils.logger import audit, trade_log
from bot.utils.state_lock import (
    REVISION_KEY, conflict_path, disk_revision, locked,
)
from bot.utils.models import (
    Direction, PortfolioState, TradeExecution, TradeIdea, TradeStatus,
)
from bot.utils.trailing import make_trailing_state, update_trailing_stop

from bot.utils.atomic_write import atomic_write_json
from bot.utils.paper_money import close_figures, leg_value, open_quantity
from bot.utils.paths import state_path


def _equity_log_fields(symbol: str) -> dict[str, str]:
    """``asset_class=equity`` on a trade-log row while the bucket is on.

    Empty for everything else, so a crypto open or close is the same row
    it was. A fault leaves the row untagged rather than failing the fill.
    """
    try:
        from bot.core.equity_bucket import trade_fields
        return trade_fields(symbol)
    except Exception:
        return {}


@dataclass
class TrailingStopConfig:
    """Configuration for the enhanced trailing stop engine."""
    activation_pct: float = 50.0         # activate after price reaches 50% of TP distance
    trail_distance_atr_mult: float = 2.0  # trail at ATR * this multiplier
    min_profit_lock_pct: float = 0.3      # minimum profit to lock in (0.3% of entry price)


def _file_digest(path: Path) -> str:
    """sha256 of a file's bytes: which damaged file a recovery was made past."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _restore_mark_times(data: dict) -> dict[str, float]:
    """The saved mark times, or an empty map when the file predates them or
    holds junk — an unreadable time is an unknown age, never a fresh one."""
    out: dict[str, float] = {}
    raw = data.get("last_price_at") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f == f and f > 0:
            out[str(k)] = f
    return out


def _restore_pending_limits(data: dict) -> dict[str, dict]:
    """Resting paper limits from a saved book. A file written before the key
    existed has none; a row missing what a fill needs is dropped and said."""
    raw = data.get("pending_limits")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    need = {"trade_id", "idea", "size_usd", "leverage", "placed_at", "placed_market",
            "expires_at", "chase_allowed"}
    for tid, row in raw.items():
        if isinstance(row, dict) and need <= set(row) and isinstance(row.get("idea"), dict):
            out[str(tid)] = row
        else:
            trade_log.warning("Discarding unreadable resting paper limit %s", tid)
    return out


class PortfolioTracker:
    """In-memory paper trading portfolio with PnL tracking."""

    def __init__(
        self,
        initial_balance: Optional[float] = None,
        on_trade_close: Optional[Callable[[float], None]] = None,
        state_file: Optional[str] = None,
        trailing_config: Optional[TrailingStopConfig] = None,
        commission_pct: Optional[float] = None,
    ) -> None:
        # C2-47 FIX: Use `is not None` instead of `or` to allow explicit 0.0
        self.balance = initial_balance if initial_balance is not None else CONFIG.paper_balance_usd
        # BT-H1: optional per-portfolio commission override. When None, fall back
        # to the live CONFIG.risk.commission_pct. The backtest passes its
        # BacktestConfig.commission_pct here so the fee actually charged matches
        # the fee reported (previously the config knob was silently ignored).
        self._commission_pct = commission_pct
        self.trailing_config = trailing_config or TrailingStopConfig()
        self._initial_balance = self.balance
        self._peak_equity = self.balance
        self._max_drawdown_ever: float = 0.0  # M-01: track historical max drawdown
        self._last_daily_reset: Optional[str] = None  # M-08: track last daily PnL reset date
        # The revision this process last LOADED or WROTE. `None` = we have
        # never seen the file, so we have nothing to be stale against. See
        # bot/utils/state_lock.py for why a plain write lock is not enough:
        # this tracker loads once and then overwrites the whole file, so two
        # writers do not interleave edits — the second stamps its entire stale
        # world over the first.
        self._state_revision: Optional[int] = None
        # The sha256 of a damaged primary this tracker recovered PAST (it
        # loaded the backup instead). The next save may replace exactly that
        # file, after copying it aside; see `_save_state_locked`. `None` when
        # the primary read cleanly, or once the damaged file is replaced.
        self._recovered_past: Optional[str] = None
        self._positions: dict[str, TradeExecution] = {}
        self._history: list[TradeExecution] = []
        self._daily_pnl: dict[str, float] = {}  # date-string -> pnl
        # The replayed bar's UTC day while a backtest drives this tracker
        # (`pin_replay_day`); None live, where the day is the wall clock's.
        self._sim_day: Optional[str] = None
        self._on_trade_close = on_trade_close  # callback for risk engine streak tracking
        self._lock = threading.RLock()
        # STRATEGY: trailing stop after 1R profit
        # Tracks best favorable price and trailing state per position
        # Keys: trade_id -> {"best_price": float, "trailing_active": bool,
        #                     "initial_risk": float, "atr": float}
        self._trailing_state: dict[str, dict] = {}
        #: Resting paper limits, trade_id -> row (`rest_limit`). A paper
        #: confirm of a limit idea rests here and fills only when the market
        #: reaches it, as the live order does (bot/core/paper_limits.py).
        self._pending_limits: dict[str, dict] = {}
        # Mark-to-market: latest prices for unrealized PnL
        self._last_prices: dict[str, float] = {}  # asset -> price
        #: asset -> epoch seconds of the mark above. `_last_prices` is
        #: restored from disk with no time on it, and the paper book is marked
        #: only when a command reads it, so a mark could be hours or a restart
        #: old and nothing could say so. Absent for a restored price means
        #: "age unknown", never "fresh".
        self._last_price_at: dict[str, float] = {}
        # C2-49: rate-limit missing price warnings per symbol
        self._missing_price_warned: dict[str, int] = {}
        # C2-34: combined state saver — when set, _auto_save delegates to this
        # instead of writing portfolio_state.json independently
        self._combined_saver: Optional[Callable[[], None]] = None
        # Persistence: only auto-load if no explicit initial_balance was given
        # (explicit balance = test/reset mode; default = production mode)
        self._state_file: str = str(state_path(state_file or CONFIG.portfolio_state_file))
        self._persistence_active: bool = False  # enabled after successful load or explicit save
        if initial_balance is None:
            self._load_state_on_init()
        if state_file is not None:
            self._persistence_active = True

    # -- Public API --

    # Resting paper limits. The paper book used to open a limit idea at its
    # limit price the moment it was confirmed; live places that limit and
    # waits, and about 30% of live limits never filled (2026-08-18 to
    # 2026-10-14). These rows are the waiting; `bot/core/paper_limits.py`
    # decides when one fills, drifts or expires, on live's own rules.

    def rest_limit(self, idea: TradeIdea, size_usd: float, leverage: int = 1, *,
                   fill_label: str = "", placed_market: float,
                   expires_in_seconds: float, chase_allowed: bool) -> dict:
        """Rest a paper limit for ``idea``; returns the row. Nothing is held
        from the balance while it rests: the fill reads the balance, and a
        fill the balance cannot carry is dropped with that reason."""
        if not (isinstance(size_usd, (int, float)) and size_usd > 0):
            raise ValueError("a resting limit needs a positive size")
        now = time.time()
        row = {
            "trade_id": idea.id,
            "idea": idea.model_dump(mode="json"),
            "size_usd": float(size_usd),
            "leverage": int(leverage),
            "fill_label": str(fill_label or ""),
            "placed_at": now,
            "placed_market": float(placed_market),
            "expires_at": now + float(expires_in_seconds),
            "chase_allowed": bool(chase_allowed),
        }
        with self._lock:
            if idea.id in self._pending_limits or idea.id in self._positions:
                raise ValueError(f"{idea.id} already rests or is open")
            self._pending_limits[idea.id] = row
            self._auto_save()
        audit(trade_log, f"PAPER limit rests: {idea.direction.value} {idea.asset} @ {idea.entry_price}",
              action="paper_limit", result="RESTING",
              data={"trade_id": idea.id, "asset": idea.asset, "limit": idea.entry_price,
                    "placed_market": placed_market, "expires_in_s": expires_in_seconds})
        return dict(row)

    @property
    def pending_limits(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._pending_limits.values()]

    def drop_limit(self, trade_id: str, reason: str) -> Optional[dict]:
        """Take a resting limit off the book without a fill; the row, or None."""
        with self._lock:
            row = self._pending_limits.pop(trade_id, None)
            if row is not None:
                self._auto_save()
        if row is not None:
            audit(trade_log, f"PAPER limit {reason}: {row['idea'].get('asset')}",
                  action="paper_limit", result=reason.upper(),
                  data={"trade_id": trade_id, "reason": reason})
        return row

    def fill_limit(self, trade_id: str, fill_price: float, *,
                   stop_loss: Optional[float] = None,
                   take_profit: Optional[float] = None) -> TradeExecution:
        """Fill a resting limit at ``fill_price``: the row leaves the book and
        the position opens with the idea's own stop and target, or the ones
        given (a drift chase shifts both, as live does). A fill that raises
        (the balance cannot carry it) leaves the row dropped."""
        with self._lock:
            row = self._pending_limits.pop(trade_id, None)
        if row is None:
            raise ValueError(f"no resting limit {trade_id}")
        update: dict = {"entry_price": float(fill_price)}
        if stop_loss is not None:
            update["stop_loss"] = float(stop_loss)
        if take_profit is not None:
            update["take_profit"] = float(take_profit)
        idea = TradeIdea.model_validate(row["idea"]).model_copy(update=update)
        try:
            return self.open_position(idea, row["size_usd"], leverage=row["leverage"],
                                      fill_label=row.get("fill_label", ""))
        except Exception:
            with self._lock:
                self._auto_save()
            raise

    def open_position(self, idea: TradeIdea, size_usd: float, leverage: int = 1,
                      venue: str = "bitget", *, fill_label: str = "") -> TradeExecution:
        """Open a new paper position from an approved TradeIdea.

        ``venue`` records WHERE the trade is, and defaults to the venue every
        existing position is on. It is a parameter rather than something read
        from config because the caller is the only thing that knows: the engine
        takes it from the executor it is about to place through.
        """
        with self._lock:
            result = self._open_position_locked(
                idea, size_usd, leverage, venue, fill_label=fill_label)
            self._auto_save()
            return result

    def _open_position_locked(self, idea: TradeIdea, size_usd: float, leverage: int = 1,
                              venue: str = "bitget", *, fill_label: str = "") -> TradeExecution:
        # Guard: prevent division by zero or negative entry
        if idea.entry_price <= 0:
            audit(trade_log, f"Invalid entry price: {idea.entry_price}",
                  action="open_position", result="REJECTED")
            raise ValueError(f"Entry price must be positive, got {idea.entry_price}")

        # C2-15 FIX: Reject (not clamp) when size exceeds balance.
        # Silent clamping causes the risk engine's exposure tracking to diverge
        # from actual position size — a phantom position.
        if size_usd > self.balance:
            audit(trade_log,
                  f"Position size ${size_usd:.2f} exceeds available balance ${self.balance:.2f}",
                  action="open_position", result="REJECTED",
                  data={"requested": round(size_usd, 2), "balance": round(self.balance, 2)})
            raise ValueError(
                f"Insufficient balance: position ${size_usd:.2f} exceeds available ${self.balance:.2f}"
            )

        if size_usd <= 0:
            audit(trade_log, "Insufficient balance for position",
                  action="open_position", result="REJECTED")
            raise ValueError("Insufficient balance to open position")

        # size_usd is the margin. Quantity is notional (margin * leverage)
        # over the entry, at 8 decimal places.
        qty = open_quantity(size_usd, leverage, idea.entry_price)

        # The one reading of the idea's confidence, recorded at the fill for
        # the position's cards (`confidence_on_entry` reads it back).
        from bot.core.signal_confidence import displayed_confidence
        _conf = displayed_confidence(idea)
        trade = TradeExecution(
            trade_id=idea.id,
            asset=idea.asset,
            direction=idea.direction,
            entry_price=idea.entry_price,
            quantity=qty,
            stop_loss=idea.stop_loss,
            take_profit=idea.take_profit,
            status=TradeStatus.EXECUTED,
            is_paper=True,
            leverage=leverage,
            strategy_type=getattr(idea, 'strategy_type', 'swing'),
            venue=venue,
            fill_label=fill_label,
            opened_at=datetime.now(UTC),
            confidence_at_entry=_conf.value,
            confidence_basis=_conf.basis,
        )

        self.balance -= size_usd
        self._positions[idea.id] = trade
        # A NEW POSITION IS MARKED AT ITS FILL until a fresher price arrives.
        # The book kept an asset's last mark after its position closed and
        # valued the next position in that asset at it: a backtest's ETH long
        # filled at 1,670 was marked at 2,329, a price from a position closed
        # months before, and `_update_peak` kept that fake +39% as the
        # high-water mark. The drawdown gate then read 10-15% against a peak
        # the book never had and refused every entry for the last 94 days of
        # the run. The fill is the newest price this book has for the asset.
        self._last_prices[idea.asset] = idea.entry_price
        self._last_price_at[idea.asset] = time.time()

        # STRATEGY: trailing stop after 1R profit -- initialize tracking
        initial_risk = abs(idea.entry_price - idea.stop_loss)
        # M2 fix: read sl_mult from config instead of hardcoding
        sl_mult = CONFIG.analyzer.sl_atr_mult_default
        canonical_atr = initial_risk / sl_mult if initial_risk > 0 else idea.entry_price * 0.02
        # The breakeven floor is this book's round trip: its commission on the
        # entry leg and on the exit leg, as `close_position` charges them.
        ts = make_trailing_state(idea.entry_price, idea.direction.value, initial_risk,
                                 canonical_atr,
                                 fee_round_trip_pct=2.0 * self._commission_rate())
        ts["entry_price"] = idea.entry_price  # needed for activation check
        self._trailing_state[idea.id] = ts

        audit(trade_log, f"Opened {trade.direction.value} {trade.asset}",
              action="open_position", result="EXECUTED",
              data={"trade_id": trade.trade_id, "size_usd": round(size_usd, 2),
                    "qty": qty, "entry": idea.entry_price,
                    **_equity_log_fields(trade.asset)})
        return trade

    def _notify_trade_close(self, net_pnl: float, symbol: str) -> None:
        """Hand a close to the streak callback, with the symbol when it fits.

        The historical callback is ``(pnl) -> None``. A book that wants the
        symbol accepts it as a keyword. The cast is the seam between those
        two shapes; a callback that has no such parameter raises TypeError
        before its body runs and is called the old way.
        """
        if self._on_trade_close is None:
            return
        try:
            hook = cast(Callable[..., None], self._on_trade_close)
            try:
                hook(net_pnl, symbol=symbol)
            except TypeError:
                self._on_trade_close(net_pnl)
        except Exception as exc:
            audit(trade_log, f"Trade close callback error: {exc}",
                  action="trade_close_callback", result="ERROR")

    def close_position(self, trade_id: str, exit_price: float) -> Optional[TradeExecution]:
        """Close an existing position at the given price.
        C2-23 FIX: callback is deferred to AFTER the lock is released,
        preventing the A→B / B→A deadlock between portfolio._lock and risk._lock."""
        net_pnl = None
        with self._lock:
            result = self._close_position_locked(trade_id, exit_price)
            if result is not None:
                net_pnl = result.pnl
                self._auto_save()

        # C2-23: Call _on_trade_close OUTSIDE the lock to prevent deadlock.
        # Lock ordering contract: risk._lock → portfolio._lock (never reversed).
        asset = ""
        if result is not None:
            asset = str(getattr(result, "asset", "") or "")
        if net_pnl is not None:
            self._notify_trade_close(net_pnl, asset)

        return result

    def _close_position_locked(self, trade_id: str, exit_price: float) -> Optional[TradeExecution]:
        trade = self._positions.pop(trade_id, None)
        if trade is None:
            return None

        # H-13 FIX: Guard exit price BEFORE popping trailing state,
        # so invalid exit doesn't lose trailing data.
        # Guard: exit price must be positive
        if exit_price <= 0:
            audit(trade_log, f"Invalid exit price: {exit_price}",
                  action="close_position", result="ERROR")
            self._positions[trade_id] = trade  # put it back
            return None

        # Clean up trailing state (only after validation passes)
        self._trailing_state.pop(trade_id, None)

        # Margin is the collateral locked (entry notional / leverage).
        # Commission is the rate on the entry notional and the exit notional.
        # BT-H1: honor the per-portfolio override when set (backtest), else live config.
        lev = getattr(trade, 'leverage', 1) or 1
        commission_pct = self._commission_rate()
        settled = close_figures(
            trade.entry_price,
            exit_price,
            trade.quantity,
            lev,
            commission_pct,
            is_long=trade.direction == Direction.LONG,
        )
        pnl = settled.gross
        commission = settled.commission
        net_pnl = settled.net
        margin_usd = settled.margin

        trade = cast(TradeExecution, trade.model_copy(update={
            "status": TradeStatus.EXECUTED,
            "exit_price": exit_price,
            "pnl": round(net_pnl, 2),
            "gross_pnl": round(pnl, 2),
            "commission": round(commission, 2),
            "closed_at": datetime.now(UTC),
        }))

        self.balance += margin_usd + net_pnl
        # H-12 FIX: Clamp balance to zero to prevent negative balance from leveraged losses
        if self.balance < 0:
            audit(trade_log, f"Balance went negative ({self.balance:.2f}), clamping to 0",
                  action="close_position", result="BALANCE_CLAMPED")
            self.balance = 0.0
        self._history.append(trade)
        # C2-50 FIX: Cap trade history to prevent unbounded memory/serialization growth
        if len(self._history) > 1000:
            logging.getLogger(__name__).info("Trade history truncated: %d -> 1000 entries", len(self._history))
            self._history = self._history[-1000:]
        self._record_daily_pnl(net_pnl)
        self._update_peak()

        # C2-23: _on_trade_close callback is now called by close_position()
        # AFTER the lock is released, to prevent lock ordering inversion.

        audit(trade_log, f"Closed {trade.asset} PnL=${net_pnl:.2f} (gross=${pnl:.2f}, comm=${commission:.2f})",
              action="close_position", result="CLOSED",
              data={"trade_id": trade_id, "pnl": round(net_pnl, 2),
                    "gross_pnl": round(pnl, 2), "commission": round(commission, 2),
                    "exit": exit_price, "balance": round(self.balance, 2),
                    **_equity_log_fields(trade.asset)})
        return trade

    def check_stops(self, prices: dict[str, float]) -> list[TradeExecution]:
        """Check all open positions against current prices for SL/TP hits.
        Includes trailing stop logic for live/paper trading.
        C2-23 FIX: callbacks deferred to after lock release."""
        closed: list[TradeExecution] = []
        with self._lock:
            for tid, pos in list(self._positions.items()):
                price = prices.get(pos.asset)
                if price is None or price <= 0:
                    continue

                sl = pos.stop_loss

                # STRATEGY: trailing stop via shared utility
                ts = self._trailing_state.get(tid)
                if ts is not None:
                    ts["entry_price"] = pos.entry_price  # ensure entry_price is set
                    sl, _ = update_trailing_stop(ts, price, sl, pos.direction.value)

                hit_sl = (price <= sl) if pos.direction == Direction.LONG else (price >= sl)
                hit_tp = (price >= pos.take_profit) if pos.direction == Direction.LONG else (price <= pos.take_profit)
                if hit_sl or hit_tp:
                    result = self._close_position_locked(tid, price)
                    if result:
                        closed.append(result)
            if closed:
                self._auto_save()

        # C2-23: Notify risk engine OUTSIDE the lock for each closed trade.
        # The symbol goes with the P&L so an equity stop, while the bucket
        # is on, can stay out of the crypto streak the same way a manual
        # close does. A callback that only accepts the P&L still gets it.
        for trade in closed:
            if trade.pnl is None:
                continue
            self._notify_trade_close(float(trade.pnl), str(trade.asset or ""))

        return closed

    def snapshot(self) -> PortfolioState:
        """Current portfolio state."""
        with self._lock:
            return self._snapshot_locked()

    def mark_to_market(self, prices: dict[str, float]) -> None:
        """Update last-known prices for unrealized PnL computation.
        Call this before snapshot() whenever fresh prices are available."""
        with self._lock:
            now = time.time()
            for asset, price in prices.items():
                if price > 0:
                    self._last_prices[asset] = price
                    self._last_price_at[asset] = now
            # LB-4 FIX: Update peak equity on every mark-to-market tick.
            # Without this, peak only updates on trade close / snapshot,
            # so intra-bar equity highs are missed and drawdown is overstated.
            self._update_peak()

    def paper_mark(self, asset: str) -> tuple[Optional[float], Optional[float]]:
        """``(mark, age_sec)`` for one asset — the price this book values the
        position at, and how old that price is.

        Three answers, kept apart: ``(None, None)`` is no mark on record;
        ``(price, None)`` is a mark with no recorded time — a price restored
        from a previous run, whose age nobody knows and which a reader must
        not call current; ``(price, age)`` is a mark set by `mark_to_market`
        in this process. The chat prompt prints the age beside the mark
        because a stale paper mark printed bare reads exactly like a live one.
        """
        with self._lock:
            price = self._last_prices.get(asset)
            at = self._last_price_at.get(asset)
        if price is None or price <= 0:
            return None, None
        if at is None:
            return float(price), None
        return float(price), max(0.0, time.time() - float(at))

    # C-02 FIX: Removed _update_trailing_stops_locked() and its public wrapper
    # update_trailing_stops(). The canonical trailing stop system lives in
    # bot.utils.trailing and is invoked via check_stops(). Having a second
    # trailing stop engine here caused dual-update conflicts with different
    # activation criteria and trail distances.

    def get_trailing_status(self) -> dict:
        """Return current trailing stop info for all open positions.
        C2-37 FIX: current_sl reflects the trailing-adjusted stop, not the original."""
        with self._lock:
            status = {}
            for tid, pos in self._positions.items():
                ts = self._trailing_state.get(tid, {})
                price = self._last_prices.get(pos.asset, pos.entry_price)
                # C2-37: Compute the effective SL from trailing state
                effective_sl = pos.stop_loss
                if ts:
                    ts_copy = dict(ts)
                    ts_copy["entry_price"] = pos.entry_price
                    from bot.utils.trailing import update_trailing_stop
                    computed_sl, _ = update_trailing_stop(
                        ts_copy, price, pos.stop_loss, pos.direction.value
                    )
                    effective_sl = computed_sl
                status[tid] = {
                    "asset": pos.asset,
                    "direction": pos.direction.value,
                    "entry_price": pos.entry_price,
                    "current_price": price,
                    "current_sl": effective_sl,
                    "original_sl": pos.stop_loss,
                    "take_profit": pos.take_profit,
                    "trailing_active": ts.get("trailing_active", False),
                    "best_price": ts.get("best_price", pos.entry_price),
                    "atr": ts.get("atr", 0),
                }
            return status

    def _commission_rate(self) -> float:
        """The commission this book charges on each leg, in percent.

        The backtest's override when it passed one (BT-H1), else the live
        config's. One reading for the close's charge and the trail's
        breakeven, so the two cannot disagree about what a round trip costs.
        """
        return (self._commission_pct if self._commission_pct is not None
                else CONFIG.risk.commission_pct)

    def _leg(self, pos: TradeExecution, price: float) -> tuple[float, float]:
        """``(margin + unrealized, unrealized)`` for one open position.

        One reading for the exposure total, the equity snapshot and the
        peak. ``price`` is the mark the caller already chose (the last
        price, or the entry when no mark is on record).
        """
        lev = getattr(pos, "leverage", 1) or 1
        return leg_value(
            pos.entry_price,
            pos.quantity,
            lev,
            price,
            is_long=pos.direction == Direction.LONG,
        )

    def get_position_value(self, asset: str | None = None) -> float:
        """Public API for mark-to-market position value.

        If *asset* is given, return value for that asset only.
        Otherwise return total open position value.
        Used by risk engine for exposure checks (replaces private _last_prices access).

        C-01 FIX: Returns margin + unrealized PnL, not full notional,
        so leveraged positions are valued correctly.
        """
        with self._lock:
            total = 0.0
            for p in self._positions.values():
                if asset is not None and p.asset != asset:
                    continue
                price = self._last_prices.get(p.asset, None)
                if price is None:
                    price = p.entry_price
                    # C2-49 FIX: rate-limit warning — log first occurrence and every 10th
                    count = self._missing_price_warned.get(p.asset, 0) + 1
                    self._missing_price_warned[p.asset] = count
                    if count == 1 or count % 10 == 0:
                        logging.getLogger(__name__).warning(
                            "No market price for %s — falling back to entry price %.8f (stale valuation, seen %d times)",
                            p.asset, p.entry_price, count,
                        )
                else:
                    self._missing_price_warned.pop(p.asset, None)  # reset on success
                total += self._leg(p, price)[0]
            return total

    def _snapshot_locked(self) -> PortfolioState:
        # C-01 FIX: For leveraged positions, open_value should be margin + unrealized PnL,
        # not full notional. open_position() deducts margin (= entry_price * qty / leverage)
        # from balance, so equity = balance + sum(margin + unrealized) for each position.
        open_value = 0.0
        unrealized_pnl = 0.0
        unpriced = 0
        for p in self._positions.values():
            current_price = self._last_prices.get(p.asset, None)
            if current_price is None:
                current_price = p.entry_price
                unpriced += 1
                # C2-49 FIX: rate-limit warning (shares counter with get_position_value)
                count = self._missing_price_warned.get(p.asset, 0) + 1
                self._missing_price_warned[p.asset] = count
                if count == 1 or count % 10 == 0:
                    logging.getLogger(__name__).warning(
                        "No market price for %s — falling back to entry price %.8f (stale valuation, seen %d times)",
                        p.asset, p.entry_price, count,
                    )
            else:
                self._missing_price_warned.pop(p.asset, None)
            contrib, upnl = self._leg(p, current_price)
            unrealized_pnl += upnl
            open_value += contrib

        equity = self.balance + open_value
        self._update_peak()

        wins = [t for t in self._history if t.pnl > 0]
        total = len(self._history)
        today_key = self._today_key()

        # M-08 FIX: Reset daily realized PnL when the date rolls over
        if self._last_daily_reset is not None and self._last_daily_reset != today_key:
            # New day: previous day's realized PnL is already stored in _daily_pnl
            # under its own date key. Nothing to zero out -- just note the transition.
            pass
        self._last_daily_reset = today_key

        realized_daily = self._daily_pnl.get(today_key, 0.0)
        # Include unrealized PnL in daily figure for conservative risk management:
        # this ensures risk checks account for paper losses before they are realized,
        # preventing the system from opening new positions while sitting on large
        # unrealized drawdowns that could breach daily loss limits on close.
        daily_pnl = realized_daily + unrealized_pnl
        # M-01 FIX: Use historical max drawdown, not just current drawdown
        current_drawdown = ((self._peak_equity - equity) / self._peak_equity * 100) if self._peak_equity > 0 else 0
        max_drawdown = max(self._max_drawdown_ever, current_drawdown, 0)

        # M-02 NOTE: Commission is deferred to exit (charged as entry + exit fee at close time).
        # This is a deliberate design choice for PnL reconciliation with exchange statements.
        # Unrealized PnL therefore does not include commission drag -- acceptable tradeoff.
        total_gross = round(sum(t.gross_pnl for t in self._history), 2)
        total_commission = round(sum(t.commission for t in self._history), 2)

        return PortfolioState(
            balance_usd=round(self.balance, 2),
            equity_usd=round(equity, 2),
            open_positions=len(self._positions),
            total_trades=total,
            unpriced_positions=unpriced,
            win_rate=round(len(wins) / total, 2) if total > 0 else 0.0,
            total_pnl=round(sum(t.pnl for t in self._history), 2),
            total_gross_pnl=total_gross,
            total_commission=total_commission,
            daily_pnl=round(daily_pnl, 2),
            max_drawdown_pct=round(max_drawdown, 2),
            current_drawdown_pct=round(current_drawdown, 2),
        )

    @property
    def open_positions(self) -> list[TradeExecution]:
        with self._lock:
            return list(self._positions.values())

    @property
    def trade_history(self) -> list[TradeExecution]:
        with self._lock:
            return list(self._history)

    # -- Internal --

    def pin_replay_day(self, when: datetime) -> None:
        """Pin the day the daily P&L is keyed by to a replayed bar (backtest
        only). Live never calls this, so live keys by the wall clock as before.
        Named apart from `RiskEngine.set_sim_time`, which pins a clock and not a
        day: one name on two classes is a call the reachability sweep cannot
        resolve (`tests/unreachable_methods_baseline.txt`).

        A REPLAY WAS ONE DAY LONG. The writer and the reader both keyed by
        `datetime.now(UTC)`, and a two-month replay runs in seconds, so every
        close landed on the same "today": the 5% daily-loss cap became a
        cap on the whole run, and the breaker's day rollover (which the risk
        engine already reads in bar time) cleared it only for this reader to
        re-trip it on the run's total. The risk engine's clock is pinned the
        same way (`RiskEngine.set_sim_time`).
        """
        self._sim_day = when.astimezone(UTC).date().isoformat()

    def _today_key(self) -> str:
        """The UTC day the daily P&L is keyed by: the replayed bar's under a
        backtest, the wall clock's otherwise. One rule for the writer
        (`_record_daily_pnl`) and the reader (`_snapshot_locked`)."""
        if self._sim_day is not None:
            return self._sim_day
        return datetime.now(UTC).date().isoformat()  # M5: UTC, not local

    def _record_daily_pnl(self, pnl: float) -> None:
        key = self._today_key()
        self._daily_pnl[key] = self._daily_pnl.get(key, 0.0) + pnl
        # L6 fix: prune entries older than 30 days to prevent unbounded growth
        if len(self._daily_pnl) > 30:
            sorted_keys = sorted(self._daily_pnl.keys())
            for old_key in sorted_keys[:-30]:
                del self._daily_pnl[old_key]

    def _update_peak(self) -> None:
        # C-01 FIX: Use margin + unrealized PnL, not full notional
        open_val = 0.0
        for p in self._positions.values():
            price = self._last_prices.get(p.asset, p.entry_price)
            open_val += self._leg(p, price)[0]
        equity = self.balance + open_val
        if equity > self._peak_equity:
            self._peak_equity = equity
        # M-01 FIX: Track historical max drawdown
        if self._peak_equity > 0:
            current_dd = (self._peak_equity - equity) / self._peak_equity * 100
            if current_dd > self._max_drawdown_ever:
                self._max_drawdown_ever = current_dd

    def rebaseline_peak_when_flat(self) -> Optional[tuple[float, float]]:
        """Move the drawdown high-water mark to the current balance, on a FLAT
        book only. Returns ``(peak_before, peak_after)``, or ``None`` when a
        position is open, in which case nothing changed.

        The peak only ever rises (`_update_peak`), so a book that lost money
        and went flat measures its drawdown against a high it left behind:
        driven from production, a $9,342.59 practice balance against a
        $10,777.40 peak read 13.3% with no position open, over a 10% cap, and
        every later idea tripped the breaker before anything was opened. With
        no position the equity IS the balance, so the new mark is a
        measurement and not a guess; with one open the mark would depend on
        an unrealized figure, so that is refused here, under the same lock a
        fill takes. The balance, the history and `_max_drawdown_ever` (the
        record of how deep the book has been) are kept.

        This is the paper book's own mark. A live drawdown is measured
        against the live equity peak on the risk engine, which this never
        reads or writes.
        """
        with self._lock:
            if self._positions:
                return None
            before = float(self._peak_equity)
            self._peak_equity = float(self.balance)
            self._auto_save()
            return before, float(self._peak_equity)

    # -- Persistence --

    def save_state(self, path: Optional[str] = None) -> None:
        """Serialize full portfolio state to a JSON file (thread-safe).
        Also enables auto-save for subsequent trade executions."""
        with self._lock:
            self._save_state_locked(path)
            self._persistence_active = True

    def _save_state_locked(self, path: Optional[str] = None) -> None:
        target = path or self._state_file
        state: dict[str, Any] = {
            "schema_version": 1,  # F-09 FIX: version tag for future migrations
            "balance": self.balance,
            "initial_balance": self._initial_balance,
            "peak_equity": self._peak_equity,
            "max_drawdown_ever": self._max_drawdown_ever,
            "last_daily_reset": self._last_daily_reset,
            "positions": {
                tid: t.model_dump(mode="json") for tid, t in self._positions.items()
            },
            "history": [t.model_dump(mode="json") for t in self._history],
            "daily_pnl": dict(self._daily_pnl),
            "trailing_state": dict(self._trailing_state),
            "pending_limits": {tid: dict(r) for tid, r in self._pending_limits.items()},
            "last_prices": dict(self._last_prices),
            "last_price_at": dict(self._last_price_at),
            "saved_at": datetime.now(UTC).isoformat(),
        }
        try:
            target_path = Path(target)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            # H6: hold the cross-process lock across the read-check AND the
            # write. Checking outside it is the same TOCTOU the lock exists to
            # close — two processes could both read "revision 4" and both
            # decide they are safe to write revision 5.
            with locked(target_path):
                on_disk = disk_revision(target_path)
                # The one unreadable file this tracker may write over: the
                # damaged primary it recovered past, still byte-for-byte what
                # it was, and copied aside first. Without this every save after
                # a recovery was refused as a CONFLICT (disk unreadable), the
                # book never persisted again, and each restart recovered the
                # same backup: everything since the recovery lost, every time.
                # A file that changed since is somebody else's, and the guard
                # below still refuses it.
                replacing = self._rescue_recovered_primary(target_path)
                if not replacing and self._is_stale_write(on_disk, target_path, state):
                    return
                if replacing:
                    # The damaged file's own revision, when it has one, may
                    # be ahead of the backup's; the new one is past both.
                    base = max((r for r in (on_disk, self._state_revision)
                                if r is not None), default=0)
                else:
                    base = on_disk or 0
                state[REVISION_KEY] = base + 1
                # C2-33: fsync before the rename (inside the helper) so a crash
                # cannot publish a rename the data has not landed behind.
                atomic_write_json(str(target_path), state, indent=2, default=str)
                # Persist the rename itself (not just the tmp contents) so it
                # survives a crash/power loss. Best-effort.
                fsync_dir(str(target_path))
                self._state_revision = state[REVISION_KEY]
                self._recovered_past = None
                # F-09: the backup is written AFTER the primary and holds the
                # SAME state. It used to be a copy of the PREVIOUS file, so a
                # recovery landed one save behind: a book whose last save was a
                # close came back with that position open. A backup that did
                # not land is said at WARNING, because the next recovery would
                # be that much older and nothing else would record it.
                backup = target_path.with_suffix(".json.bak")
                try:
                    atomic_write_json(str(backup), state, indent=2, default=str)
                except Exception as e:
                    trade_log.warning(
                        "portfolio backup not written (%s): a recovery from %s "
                        "would now be older than the book", e, backup.name)
        except Exception as exc:
            audit(trade_log, f"Failed to save portfolio state: {exc}",
                  action="save_state", result="ERROR")

    def _rescue_recovered_primary(self, target_path: Path) -> bool:
        """True when the file at ``target_path`` is the damaged primary this
        tracker recovered past, and it has now been copied aside.

        The copy is named ``<file>.unreadable-<time>`` so nothing that restores
        books by pattern (``portfolio_*.json``) reads it as one. A copy that
        fails answers False, and the ordinary guard then refuses the write:
        a damaged file is never replaced before it is kept.
        """
        if self._recovered_past is None:
            return False
        try:
            if _file_digest(target_path) != self._recovered_past:
                return False
            kept = target_path.with_name(
                f"{target_path.name}.unreadable-"
                f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')}")
            shutil.copy2(str(target_path), str(kept))
        except Exception as exc:
            audit(trade_log,
                  f"The damaged portfolio file {target_path.name} could not be "
                  f"copied aside ({type(exc).__name__}), so it is not replaced.",
                  action="save_state", result="NOT_RESCUED",
                  level=logging.WARNING)
            return False
        audit(trade_log,
              f"Copied the damaged portfolio file aside as {kept.name} before "
              f"replacing it with the book recovered from its backup.",
              action="save_state", result="RESCUED", level=logging.WARNING,
              data={"kept": kept.name})
        return True

    def _is_stale_write(self, on_disk: Optional[int], target_path: Path,
                        state: dict) -> bool:
        """True when writing `state` would destroy somebody else's newer book.

        Called under the lock. Two cases refuse:

        * disk is AHEAD of what we loaded — another process has written since
          we last looked, and this tracker never re-reads, so our whole
          in-memory world is stale. Overwriting it is how a trade vanishes.
        * disk is UNREADABLE (`None`) — it might be newer than ours and we
          cannot tell. Absent is 0; unreadable is not a measurement, and
          guessing 0 here licenses exactly the overwrite this guards.

        The refused state goes to a `.conflict-<pid>.json` sidecar so nothing
        is lost, and the event is audited rather than swallowed. With the API
        bridge reduced to one worker this should never fire — a guard that
        fires routinely is a workflow, and this one is meant to stay quiet and
        be believed when it does not.
        """
        ours = self._state_revision
        if on_disk is not None and (ours is None or on_disk <= ours):
            return False
        where = conflict_path(target_path)
        try:
            atomic_write_json(str(where), state, indent=2, default=str)
        except Exception as exc:                       # pragma: no cover
            trade_log.error("could not park the conflicting state: %s", exc)
        audit(trade_log,
              f"REFUSED to overwrite the portfolio book: on-disk revision "
              f"{'unreadable' if on_disk is None else on_disk} vs ours "
              f"{ours}. Another process has written since this one loaded, so "
              f"this state is stale. Parked at {where.name} — nothing lost, "
              f"nothing overwritten.",
              action="save_state", result="CONFLICT",
              data={"on_disk": on_disk, "ours": ours, "parked": where.name})
        return True

    def load_state(self, path: Optional[str] = None) -> bool:
        """Deserialize portfolio state from a JSON file (thread-safe).
        Returns True if state was loaded, False if starting fresh."""
        with self._lock:
            return self._load_state_locked(path)

    def _load_state_locked(self, path: Optional[str] = None) -> bool:
        target = path or self._state_file
        target_path = Path(target)
        if not target_path.exists():
            return False
        try:
            with open(target_path, "r") as f:
                data = json.load(f)
            # F-09 FIX: validate required schema fields before loading
            if "balance" not in data:
                raise ValueError("Missing 'balance' field in state file")
            # Remember what we read. Without this every save would look stale
            # against a file that already has a revision, and the guard would
            # refuse every write instead of none of them — a guard that always
            # fires is as useless as one that never does, and louder about it.
            try:
                self._state_revision = int(data.get(REVISION_KEY, 0))
            except (TypeError, ValueError):
                self._state_revision = 0
            self.balance = float(data["balance"])
            self._initial_balance = float(data.get("initial_balance", self.balance))
            self._peak_equity = float(data.get("peak_equity", self.balance))
            self._max_drawdown_ever = float(data.get("max_drawdown_ever", 0.0))
            self._last_daily_reset = data.get("last_daily_reset", None)
            # Restore open positions
            self._positions = {}
            for tid, tdata in data.get("positions", {}).items():
                self._positions[tid] = TradeExecution.model_validate(tdata)
            self._pending_limits = _restore_pending_limits(data)
            # Restore trade history
            self._history = [
                TradeExecution.model_validate(t) for t in data.get("history", [])
            ]
            # Restore daily PnL
            self._daily_pnl = {
                k: float(v) for k, v in data.get("daily_pnl", {}).items()
            }
            # Restore trailing state (C2-51 FIX: validate required keys)
            raw_trailing = data.get("trailing_state", {})
            self._trailing_state = {}
            _required_trailing_keys = {"best_price", "trailing_active", "initial_risk", "atr"}
            for tid, ts in raw_trailing.items():
                if not isinstance(ts, dict):
                    trade_log.warning("Discarding invalid trailing state for %s: not a dict", tid)
                    continue
                missing = _required_trailing_keys - set(ts.keys())
                if missing:
                    trade_log.warning("Discarding incomplete trailing state for %s: missing %s", tid, missing)
                    continue
                self._trailing_state[tid] = ts
            # Restore last prices — and WHEN each was marked. An older state
            # file carries no `last_price_at`, and a price with no time on it
            # is a price of unknown age (paper_mark answers None for it).
            self._last_prices = {
                k: float(v) for k, v in data.get("last_prices", {}).items()
            }
            self._last_price_at = _restore_mark_times(data)
            audit(trade_log, f"Loaded portfolio state from {target}",
                  action="load_state", result="OK",
                  data={"balance": self.balance,
                        "open_positions": len(self._positions),
                        "history_count": len(self._history)})
            return True
        except Exception as exc:
            # F-09 FIX: Attempt backup recovery before starting fresh
            backup_path = target_path.with_suffix(".json.bak")
            if backup_path.exists() and path != str(backup_path):
                audit(trade_log,
                      f"Primary state corrupted ({exc}), trying backup {backup_path}",
                      action="load_state", result="TRYING_BACKUP",
                      level=logging.WARNING)
                recovered = self._load_state_locked(str(backup_path))
                if recovered:
                    try:
                        self._recovered_past = _file_digest(target_path)
                    except OSError:
                        self._recovered_past = None
                    audit(trade_log,
                          f"Recovered portfolio state from backup "
                          f"{backup_path.name}. The backup holds the last save "
                          f"that wrote both copies. {target_path.name} is kept "
                          f"as it is and copied aside before it is replaced.",
                          action="load_state", result="RECOVERED",
                          level=logging.WARNING)
                    return True
            audit(trade_log,
                  f"CRITICAL: Corrupted state file {target}, starting fresh: {exc}",
                  action="load_state", result="CORRUPTED",
                  level=logging.CRITICAL,
                  data={"file": str(target), "error": str(exc)})
            return False

    def _export_state_dict(self) -> dict[str, Any]:
        """C2-34: Extract portfolio state as a dict without writing to disk.
        Must be called with self._lock held."""
        return {
            "schema_version": 1,
            "balance": self.balance,
            "initial_balance": self._initial_balance,
            "peak_equity": self._peak_equity,
            "max_drawdown_ever": self._max_drawdown_ever,
            "last_daily_reset": self._last_daily_reset,
            "positions": {
                tid: t.model_dump(mode="json") for tid, t in self._positions.items()
            },
            "history": [t.model_dump(mode="json") for t in self._history],
            "daily_pnl": dict(self._daily_pnl),
            "trailing_state": dict(self._trailing_state),
            "pending_limits": {tid: dict(r) for tid, r in self._pending_limits.items()},
            "last_prices": dict(self._last_prices),
            "last_price_at": dict(self._last_price_at),
        }

    def _load_from_state_dict(self, data: dict[str, Any]) -> None:
        """C2-34: Restore portfolio from a state dict (no file I/O).
        Must be called with self._lock held."""
        if "balance" not in data:
            raise ValueError("Missing 'balance' field in state dict")
        self.balance = float(data["balance"])
        self._initial_balance = float(data.get("initial_balance", self.balance))
        self._peak_equity = float(data.get("peak_equity", self.balance))
        self._max_drawdown_ever = float(data.get("max_drawdown_ever", 0.0))
        self._last_daily_reset = data.get("last_daily_reset", None)
        self._positions = {}
        for tid, tdata in data.get("positions", {}).items():
            self._positions[tid] = TradeExecution.model_validate(tdata)
        self._pending_limits = _restore_pending_limits(data)
        self._history = [
            TradeExecution.model_validate(t) for t in data.get("history", [])
        ]
        self._daily_pnl = {
            k: float(v) for k, v in data.get("daily_pnl", {}).items()
        }
        # C2-51 FIX: validate trailing state keys on restore (same as _load_state_locked)
        raw_trailing = data.get("trailing_state", {})
        self._trailing_state = {}
        _required_trailing_keys = {"best_price", "trailing_active", "initial_risk", "atr"}
        for tid, ts in raw_trailing.items():
            if not isinstance(ts, dict):
                trade_log.warning("Discarding invalid trailing state for %s: not a dict", tid)
                continue
            missing = _required_trailing_keys - set(ts.keys())
            if missing:
                trade_log.warning("Discarding incomplete trailing state for %s: missing %s", tid, missing)
                continue
            self._trailing_state[tid] = ts
        self._last_prices = {
            k: float(v) for k, v in data.get("last_prices", {}).items()
        }
        self._last_price_at = _restore_mark_times(data)

    def _auto_save(self) -> None:
        """Save state after trade execution. Called within the lock.
        Only active if state was loaded on init or persistence was explicitly enabled.
        C2-34: delegates to combined saver when wired, for atomic consistency."""
        if not self._persistence_active:
            return
        try:
            if self._combined_saver is not None:
                self._combined_saver()
            else:
                self._save_state_locked()
        except Exception as exc:
            audit(trade_log, f"Auto-save failed: {exc}",
                  action="auto_save", result="ERROR")

    def _load_state_on_init(self) -> None:
        """Attempt to load persisted state on construction."""
        target_path = Path(self._state_file)
        if target_path.exists():
            loaded = self._load_state_locked()
            if loaded:
                self._persistence_active = True
                audit(trade_log,
                      "Portfolio state restored from disk",
                      action="init", result="RESTORED")
