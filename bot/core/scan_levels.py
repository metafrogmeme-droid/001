"""A scan card's entry, stop and targets: the one reading of them.

The levels were written twice, once for the website's card
(`_build_scan_payload`) and once for Telegram's (`_scan_batch`), and a third
time as prose in `scan_row_idea` ("stop 2.5 ATR and target 3 ATR"). Both
copies placed the entry 0.3 ATR off the price and then measured the stop
(2.5 ATR) and the target (3 ATR) from the PRICE, so from the entry every card
risked 2.2 ATR for 3.3 ATR: R:R 1.5 on every market, and a reward/risk gate
with nothing to tell apart.

What a card carries now:

* **entry**: a pullback of ``entry_offset_atr`` ATRs from the price, a
  resting limit. 0.15 by default (`SCAN_ENTRY_OFFSET_ATR`).
* **stop**: the TIGHTER of the swing extreme of the last N closed bars, with
  an ATR buffer beyond it, and a cap of ``min(cap_atr x ATR, cap_pct % of the
  entry)``. The basis the stop came from travels with it (`sl_basis`). A swing
  level closer to the entry than ``sl_min_atr`` ATRs is not a stop.
* **first target**: structure (the opposite extreme of the last N closed
  bars) when it is at least ``tp_min_r`` risks away, else ``tp1_r`` risks
  (`tp_basis` says which).
* **second target**: ``tp2_r`` risks, and always beyond the first.
* **R:R**: read off those levels, so it differs from card to card.

The bars are closed 4h bars (the scanner drops the forming one before it
measures anything). A window with a null in it is a window nobody read: the
cap and the R multiple are used, never the null.

Pure. No exchange, no engine, no clock.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional, Sequence

#: Where a stop came from.
SL_SWING = "swing"
SL_CAP_ATR = "cap_atr"
SL_CAP_PCT = "cap_pct"

#: Where the first target came from.
TP_STRUCTURE = "structure"
TP_R_MULTIPLE = "r_multiple"

LONG, SHORT = "LONG", "SHORT"


@dataclass(frozen=True)
class ScanLevels:
    """The levels of one scan card. ``rr`` is ``|tp1 - entry| / |entry - stop|``."""

    entry: float
    stop: float
    tp1: float
    tp2: float
    rr: float
    sl_basis: str
    tp_basis: str
    #: The stop's distance from the entry, as a percent of the entry.
    stop_pct: float
    #: The pullback the entry rests at, in ATRs.
    offset_atr: float
    #: True when the first target sits past the extreme of the closed bars the
    #: structure target reads (`tp_structure_bars`): no high (LONG) or low
    #: (SHORT) in that window reached it. False when one did, None when the
    #: window was not read. A TAG for measuring such cards apart: it refuses
    #: nothing and hides nothing.
    tp1_past_extreme: Optional[bool] = None


def _number(value) -> Optional[float]:
    """A finite float, or None. A bool is a flag and a string is not a price."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        try:
            # numpy scalars are neither, and are numbers.
            import numpy as _np
            if not isinstance(value, _np.floating | _np.integer):
                return None
        except ImportError:  # pragma: no cover - numpy is a hard dependency
            return None
    f = float(value)
    return f if math.isfinite(f) else None


def _digits(value: float) -> float:
    """Ten significant digits. `round(x, 8)` left a sub-cent market three."""
    return float(f"{value:.10g}")


def _window(series: Optional[Sequence], bars: int) -> Optional[list[float]]:
    """The last ``bars`` values, or None when the window is absent, short of
    one bar, or holds a value that is not a positive number."""
    if series is None:
        return None
    tail = list(series)[-int(bars):]
    if not tail:
        return None
    out = []
    for raw in tail:
        v = _number(raw)
        if v is None or v <= 0:
            return None
        out.append(v)
    return out


def scan_levels(direction, price, atr, *, highs: Optional[Sequence] = None,
                lows: Optional[Sequence] = None, cfg=None) -> Optional[ScanLevels]:
    """The levels for one row, or None when it has no side, price or ATR.

    ``highs`` and ``lows`` are the row's closed bars, oldest first. Without
    them the stop is the cap and the target an R multiple.
    ``cfg`` is a `ScanSetupConfig`; the running one when not given.
    """
    if cfg is None:
        from bot.config import CONFIG
        cfg = CONFIG.scan
    if direction not in (LONG, SHORT):
        return None
    px, vol = _number(price), _number(atr)
    if px is None or vol is None or px <= 0 or vol <= 0:
        return None
    sign = 1.0 if direction == LONG else -1.0

    offset = float(cfg.entry_offset_atr)
    entry = px - sign * offset * vol
    if entry <= 0:
        return None

    # ── The stop: the tighter of the swing and the cap ──
    cap_atr = float(cfg.sl_cap_atr) * vol
    cap_pct = float(cfg.sl_cap_pct) / 100.0 * entry
    if cap_atr <= cap_pct:
        risk, sl_basis = cap_atr, SL_CAP_ATR
    else:
        risk, sl_basis = cap_pct, SL_CAP_PCT
    # The far side for the stop is the lows on a long, the highs on a short.
    against = _window(lows if direction == LONG else highs, cfg.sl_swing_bars)
    if against is not None:
        extreme = min(against) if direction == LONG else max(against)
        swing_stop = extreme - sign * float(cfg.sl_swing_buffer_atr) * vol
        swing_risk = sign * (entry - swing_stop)
        if float(cfg.sl_min_atr) * vol <= swing_risk < risk:
            risk, sl_basis = swing_risk, SL_SWING
    stop = entry - sign * risk
    if stop <= 0 or risk <= 0:
        return None

    # ── The first target: structure when it is far enough, else R ──
    tp_basis = TP_R_MULTIPLE
    reward = float(cfg.tp1_r) * risk
    toward = _window(highs if direction == LONG else lows, cfg.tp_structure_bars)
    past_extreme: Optional[bool] = None
    if toward is not None:
        level = max(toward) if direction == LONG else min(toward)
        structure_reward = sign * (level - entry)
        if structure_reward >= float(cfg.tp_min_r) * risk:
            reward, tp_basis = structure_reward, TP_STRUCTURE
        # A structure target IS the extreme; an R target is past it when its
        # reward reaches further than the extreme's.
        past_extreme = tp_basis == TP_R_MULTIPLE and reward > structure_reward
    tp1 = entry + sign * reward
    rr = reward / risk
    # Always beyond the first: a structure target can sit past tp2_r risks.
    tp2 = entry + sign * max(float(cfg.tp2_r), rr + 1.0) * risk
    if tp1 <= 0 or tp2 <= 0:
        return None

    return ScanLevels(
        entry=_digits(entry), stop=_digits(stop), tp1=_digits(tp1), tp2=_digits(tp2),
        rr=rr, sl_basis=sl_basis, tp_basis=tp_basis,
        stop_pct=risk / entry * 100.0, offset_atr=offset, tp1_past_extreme=past_extreme)


def stop_words(levels: ScanLevels, cfg=None) -> str:
    """What the stop is, for a sentence: its basis in words."""
    if cfg is None:
        from bot.config import CONFIG
        cfg = CONFIG.scan
    if levels.sl_basis == SL_SWING:
        return (f"stop beyond the swing of the last {int(cfg.sl_swing_bars)} "
                f"closed 4h bars")
    if levels.sl_basis == SL_CAP_ATR:
        return f"stop capped at {float(cfg.sl_cap_atr):g} ATR"
    return f"stop capped at {float(cfg.sl_cap_pct):g}% of the entry"


def target_words(levels: ScanLevels) -> str:
    """What the first target is, for a sentence."""
    if levels.tp_basis == TP_STRUCTURE:
        return f"target at structure ({levels.rr:.2f}R)"
    return f"target at {levels.rr:g}R"
