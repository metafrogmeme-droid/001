"""Deep Scan's score: which way the patterns point and how far they agree.

The score was a COUNT: two points a chart pattern, one a candle pattern,
bonuses for an extreme RSI and a volume spike. A count cannot tell a symbol
with three bullish patterns from one with two bullish and one bearish, and
two symbols pointing opposite ways with the same count got the same
percentage (the two 88.24% rows of the 19 Dec 2026 card were 15 of 17, once
each way). The count is kept as ``raw_score``. The rank is now:

    bull_w, bear_w   each pattern's weight on its side: a chart pattern's
                     detector score x 2, a candle pattern 1 x `CANDLE_SCORE`
    consensus        (bull_w - bear_w) / (bull_w + bear_w), in [-1, 1]
    direction        LONG above `DIRECTION_DEADBAND`, SHORT below its
                     negative, otherwise none: mixed is not a direction
    final_score      (bull_w + bear_w) x |consensus|
                       - `DEEPSCAN_MIXED_PENALTY` x the minority weight

so a hit whose patterns disagree scores below one whose patterns agree, and
ties break on agreement, then the count, then the symbol.

A DIRECTION HERE IS READ, NOT ASSUMED. The deep scan once published "LONG
if RSI < 50 or the last bar closed up", a volume ratio of exactly 2.5 or
1.0 and an ATR of 2% of price (`tests/test_the_deepscan_push_publishes_only_
what_it_read.py`). Nothing of that returns: the direction is the measured
pattern weights' sign, the volume ratio and ATR are computed from the bars
or absent, and a hit with no direction, an RSI past its side's limit, thin
volume or no ATR carries NO LEVELS and the reason, never levels drawn anyway.
"""

from __future__ import annotations

from typing import Mapping, Optional, Sequence

from bot.core.scan_levels import scan_levels
from bot.core.signal_confidence import pattern_score_value

CHART_WEIGHT = 2.0
CANDLE_WEIGHT = 1.0
#: A candle pattern carries no detector score of its own.
CANDLE_SCORE = 0.5
#: A chart pattern whose detector score could not be read still points a way;
#: it is weighed as an even one, neither dropped nor trusted.
UNSCORED = 0.5
#: |consensus| at or under this is mixed: no direction.
DIRECTION_DEADBAND = 0.2

TF_90M, TF_4H, TF_BOTH = "90m", "4h", "90m+4h"
#: What the 90m bars are built from, and how many to ask for (100 x 90m).
SOURCE_TF_90M, SOURCE_LIMIT_90M = "15m", 600

#: Why a hit carries no levels.
NO_DIRECTION, NO_RSI, NO_VOLUME, NO_ATR = "mixed", "rsi", "volume", "atr"


def _cfg(cfg=None):
    if cfg is not None:
        return cfg
    from bot.config import CONFIG
    return CONFIG.scan


def _f(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def _count(value) -> Optional[int]:
    """A whole count, or None for anything that is not one."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def pattern_weights(chart_patterns: Optional[Sequence[Mapping]],
                    candle_patterns: Optional[Mapping]) -> tuple[float, float]:
    """``(bull_w, bear_w)``. A neutral pattern is on neither side."""
    bull = bear = 0.0
    for cp in chart_patterns or ():
        score = pattern_score_value(cp.get("confidence"))
        w = CHART_WEIGHT * (UNSCORED if score is None else max(0.0, min(1.0, score)))
        if cp.get("signal") == "bullish":
            bull += w
        elif cp.get("signal") == "bearish":
            bear += w
    for signal in (candle_patterns or {}).values():
        if signal == "bullish":
            bull += CANDLE_WEIGHT * CANDLE_SCORE
        elif signal == "bearish":
            bear += CANDLE_WEIGHT * CANDLE_SCORE
    return bull, bear


def consensus_of(bull_w: float, bear_w: float) -> Optional[float]:
    """In [-1, 1], or None when no pattern points either way."""
    total = bull_w + bear_w
    return ((bull_w - bear_w) / total) if total > 0 else None


def direction_of(consensus: Optional[float]) -> Optional[str]:
    if consensus is None:
        return None
    if consensus > DIRECTION_DEADBAND:
        return "LONG"
    if consensus < -DIRECTION_DEADBAND:
        return "SHORT"
    return None


def raw_count(chart_patterns, candle_patterns, rsi, vol_spike) -> int:
    """The old point count, unchanged: what ``raw_score`` (and ``score``) hold."""
    score = len(chart_patterns or ()) * 2 + len(candle_patterns or ()) * 1
    r = _f(rsi)
    if r is not None and (r < 30 or r > 70):
        score += 2
    if vol_spike:
        score += 1
    return score


def score_hit(hit: dict, cfg=None) -> dict:
    """Stamp ``raw_score``, ``consensus``, ``direction`` and ``final_score``
    on a hit, in place, from its own patterns. Returns the hit."""
    bull, bear = pattern_weights(hit.get("chart_patterns"), hit.get("candle_patterns"))
    c = consensus_of(bull, bear)
    hit["raw_score"] = raw_count(hit.get("chart_patterns"), hit.get("candle_patterns"),
                                 hit.get("rsi"), hit.get("vol_spike"))
    hit["consensus"] = None if c is None else round(c, 4)
    hit["direction"] = direction_of(c)
    if c is None:
        hit["final_score"] = 0.0
    else:
        penalty = float(_cfg(cfg).deepscan_mixed_penalty)
        hit["final_score"] = round(max(0.0, (bull + bear) * abs(c) - penalty * min(bull, bear)), 6)
    return hit


def sort_key(hit: Mapping, position: Optional[Mapping[str, int]] = None) -> tuple:
    """Best first: the final score, then agreement, then the pattern count,
    then the symbol's place in the sweep's universe (when one is given), then
    the symbol and timeframe, so no two hits ever tie and the order is the
    same run to run."""
    c, score, count = _f(hit.get("consensus")), _f(hit.get("final_score")), _count(hit.get("raw_score"))
    symbol = str(hit.get("symbol", ""))
    # A symbol the universe does not name comes after every one it does.
    place = 0 if position is None else position.get(symbol, len(position))
    # A hit nobody scored sorts after every hit that was, a measured zero
    # included: no score is not a score of zero.
    return (score is None, -(score if score is not None else 0.0),
            -(abs(c) if c is not None else -1.0),
            -(count if count is not None else -1),
            place, symbol, str(hit.get("tf", "")))


def rank(hits: Sequence[dict], universe: Optional[Sequence[str]] = None) -> list[dict]:
    """The hits, best first (`sort_key`).

    ``universe`` is the order the sweep reads its symbols in, majors first. A
    full tie breaks on it, as it did when the list was a stable sort over the
    sweep's own order, and never on which fetch answered first.
    """
    position: Optional[dict[str, int]] = None
    if universe is not None:
        position = {}
        for i, symbol in enumerate(universe):
            position.setdefault(str(symbol), i)
    return sorted(hits, key=lambda h: sort_key(h, position))


def levels_refusal(hit: Mapping, atr, cfg=None) -> Optional[str]:
    """Why this hit gets no levels, or None. In the order a reader would ask."""
    cfg = _cfg(cfg)
    side = hit.get("direction")
    if side not in ("LONG", "SHORT"):
        return NO_DIRECTION
    rsi = _f(hit.get("rsi"))
    # The same limits the /fullscan cards hold a side to.
    if rsi is not None and ((side == "LONG" and rsi > float(cfg.rsi_long_max))
                            or (side == "SHORT" and rsi < float(cfg.rsi_short_min))):
        return NO_RSI
    vr = _f(hit.get("vol_ratio"))
    if not hit.get("vol_spike") and (vr is None or vr < float(cfg.deepscan_min_vol_ratio)):
        return NO_VOLUME
    a = _f(atr)
    if a is None or a <= 0:
        return NO_ATR
    return None


def stamp_levels(hit: dict, *, atr, highs=None, lows=None, cfg=None) -> dict:
    """Put entry, stop and targets on a hit (`scan_levels`, the /fullscan
    helper), or ``no_levels`` with the reason. Never both, never neither."""
    why = levels_refusal(hit, atr, cfg)
    levels = None
    if why is None:
        levels = scan_levels(hit["direction"], _f(hit.get("price")), _f(atr),
                             highs=highs, lows=lows, cfg=cfg)
        if levels is None:
            why = NO_ATR
    if levels is None:
        hit["no_levels"] = why
        return hit
    hit.update(entry=levels.entry, stop_loss=levels.stop, tp1=levels.tp1, tp2=levels.tp2,
               rr=round(levels.rr, 2), sl_basis=levels.sl_basis, tp_basis=levels.tp_basis,
               entry_offset_atr=levels.offset_atr, sl_pct=round(levels.stop_pct, 3),
               tp1_past_extreme=levels.tp1_past_extreme)
    return hit


LEVEL_KEYS = ("entry", "stop_loss", "tp1", "tp2", "rr", "sl_basis", "tp_basis",
              "entry_offset_atr", "sl_pct", "tp1_past_extreme")


def deepscan_timeframes(timeframe: str, cfg=None) -> Optional[list[str]]:
    """The passes for a Deep Scan mode of its own, or None when ``timeframe``
    is not one (the caller then resolves it as any other timeframe).

    ``"90m"`` is one pass, ``"90m+4h"`` two. A plain ``"4h"`` becomes the two
    passes only with ``DEEPSCAN_90M_ENABLED``; the second pass doubles
    the reads, so it is asked for.
    """
    if timeframe == TF_90M:
        return [TF_90M]
    if timeframe == TF_BOTH:
        return [TF_90M, TF_4H]
    if timeframe == TF_4H and getattr(_cfg(cfg), "deepscan_90m_enabled", False) is True:
        return [TF_90M, TF_4H]
    return None


def merge_timeframes(hits: Sequence[dict], cfg=None) -> list[dict]:
    """One hit a symbol from the 90m and 4h passes.

    * on one timeframe only: that hit, as it is;
    * on both, pointing the same way: the 4h hit (its patterns, its levels,
      which are placed on 4h bars as /fullscan's are) with ``tf`` ``90m+4h``,
      the two final scores added and the consensus weighed by them;
    * on both, and they disagree (opposite ways, or one mixed): the 4h hit
      under its own ``tf``, its score reduced by the mixed penalty times the
      90m score, and ``tf_conflict`` set. The levels stay the 4h hit's.

    ``tf_scores`` records each pass's own final score either way.
    """
    penalty = float(_cfg(cfg).deepscan_mixed_penalty)
    by_symbol: dict[str, dict[str, dict]] = {}
    order: list[str] = []
    for h in hits:
        sym = str(h.get("symbol", ""))
        if sym not in by_symbol:
            by_symbol[sym] = {}
            order.append(sym)
        by_symbol[sym][str(h.get("tf", ""))] = h
    out: list[dict] = []
    for sym in order:
        got = by_symbol[sym]
        slow, fast = got.get(TF_4H), got.get(TF_90M)
        if slow is None or fast is None:
            out.extend(got.values())
            continue
        f_slow, f_fast = _f(slow.get("final_score")), _f(fast.get("final_score"))
        if f_slow is None or f_fast is None:
            # A pass nobody scored cannot be weighed against the other: the
            # scored hit stands as it was (the 4h one when neither is).
            out.append(fast if f_slow is None and f_fast is not None else slow)
            continue
        merged = dict(slow)
        merged["tf_scores"] = {TF_90M: f_fast, TF_4H: f_slow}
        same = slow.get("direction") is not None and slow.get("direction") == fast.get("direction")
        if same:
            merged["tf"] = TF_BOTH
            merged["final_score"] = round(f_slow + f_fast, 6)
            n_slow, n_fast = _count(slow.get("raw_score")), _count(fast.get("raw_score"))
            merged["raw_score"] = None if n_slow is None or n_fast is None else n_slow + n_fast
            cs, cf = _f(slow.get("consensus")), _f(fast.get("consensus"))
            if cs is not None and cf is not None and (f_slow + f_fast) > 0:
                merged["consensus"] = round((cs * f_slow + cf * f_fast) / (f_slow + f_fast), 4)
        else:
            merged["tf_conflict"] = True
            merged["final_score"] = round(max(0.0, f_slow - penalty * f_fast), 6)
        out.append(merged)
    return out


def normalize(hits: Sequence[dict]) -> None:
    """``score_norm`` in [0, 1] against this batch's best, in place.

    Off ``final_score`` where the hits carry one, else the count in
    ``score`` (a caller that ranked nothing). All-zero is 0.0, never a
    division. A hit that carries no figure gets ``None``: it was not scored,
    which is not the same as scoring nothing.
    """
    def figure(h) -> Optional[float]:
        return _f(h.get("final_score") if "final_score" in h else h.get("score"))

    read = [f for f in (figure(h) for h in hits) if f is not None]
    best = max(read, default=0.0)
    for h in hits:
        f = figure(h)
        h["score_norm"] = None if f is None else ((f / best) if best > 0 else 0.0)
