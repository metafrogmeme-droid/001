"""How the risk gate weighs a SCANNER idea on a PAPER evaluation.

SCOPE, AND IT IS NARROW ON PURPOSE. This applies to an idea a scan card
built (``source == "scan_skill"``) when the evaluation is a paper one
(``live_mode=False``) and ``SCAN_GATE_REWEIGHT_ENABLED`` is on. A live
evaluation never enters it, whoever asked and whatever the idea's source: an
operator's tap on the same card is held to every gate as it always was. No
engine (analyzer) idea enters it either, live or paper, so the backtests and
the paper forward tests read the gates they were registered under.

WHAT IT CHANGES INSIDE THE SCOPE.

* **CONFIDENCE** is asked once. A scan row already had to clear the
  scanner's own floor (`SCAN_SETUP_SCORE_FLOOR`) to get a card; the gate then
  held the same score to the flat global minimum, a second, different floor
  on one number. Here the floor is the idea's strategy-type floor, and the
  figure compared is the scan score after the gate weights below.
* **TAKER_3BAR, BID_DOMINANCE, MTF_ALIGNMENT** each have a mode. ``hard``
  refuses on a failure, as the house gate does. ``soft`` records the failure
  and takes the gate's penalty off the scan score instead.
* **LIQUIDITY** is read where a fresh order-flow reading for the symbol
  exists (the house reads it before the risk gate, on engine ideas only, so a
  scan card's idea was never held to it). A failure refuses. A measured pass
  may add a boost; a reading nobody had adds nothing.

THE DEFAULTS FOLLOW THE SHADOW LEDGER'S OWN SIGN. A row in the shadow book is
a trade a gate BLOCKED, so a gate whose rows average a NEGATIVE R was right to
block them (`shadow_book.gate_report`: "net_r POSITIVE = the gate blocked
profitable trades; NEGATIVE = the gate saved money"). On the 19 Dec 2026
ledger TAKER_3BAR (-0.313R), BID_DOMINANCE (-0.147R), CONFIDENCE (-0.164R)
and RISK_REWARD (-0.258R) were saving money, so they stay hard by default.
`tests/test_scan_gate_defaults_follow_the_ledger.py` holds the defaults to
that reading on a committed fixture. The soft modes and the boosts are there
to be measured on paper, one env var each.

Three values, as everywhere: a gate that could not be read is UNREAD, which
is neither a pass (no boost) nor a failure (no penalty, no refusal).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

#: The idea sources a scan card writes. Deep Scan builds no idea on the bot.
SCAN_SOURCES = frozenset({"scan_skill"})

LIQUIDITY = "LIQUIDITY"
MTF_ALIGNMENT = "MTF_ALIGNMENT"
TAKER_3BAR = "TAKER_3BAR"
BID_DOMINANCE = "BID_DOMINANCE"
CONFIDENCE = "CONFIDENCE"
RISK_REWARD = "RISK_REWARD"

#: The gates a scan card carries a badge for, in the order it shows them.
CARD_GATES = (LIQUIDITY, MTF_ALIGNMENT, TAKER_3BAR, BID_DOMINANCE,
              CONFIDENCE, RISK_REWARD)

#: Badge states. ``unread`` is not a pass and not a failure.
PASS, SOFT, FAIL, UNREAD, OFF = "pass", "soft", "fail", "unread", "off"

HARD_MODE, SOFT_MODE = "hard", "soft"

_MODE_FIELD = {
    TAKER_3BAR: "gate_mode_taker_3bar",
    BID_DOMINANCE: "gate_mode_bid_dominance",
    MTF_ALIGNMENT: "gate_mode_mtf_alignment",
}
_PENALTY_FIELD = {
    TAKER_3BAR: "gate_penalty_taker_3bar",
    BID_DOMINANCE: "gate_penalty_bid_dominance",
    MTF_ALIGNMENT: "gate_penalty_mtf_alignment",
}
_BOOST_FIELD = {
    LIQUIDITY: "gate_boost_liquidity",
    MTF_ALIGNMENT: "gate_boost_mtf_alignment",
}


def _cfg(cfg=None):
    if cfg is not None:
        return cfg
    from bot.config import CONFIG
    return CONFIG.scan


def in_scope(idea, *, live_mode: bool, cfg=None) -> bool:
    """Is this evaluation a paper evaluation of a scan card's idea?

    ``live_mode`` must be exactly False: anything else (True, or a value
    that is not a bool) is out of scope, which is the house gate unchanged.
    """
    if live_mode is not False:
        return False
    cfg = _cfg(cfg)
    if getattr(cfg, "gate_reweight_enabled", False) is not True:
        return False
    return getattr(idea, "source", None) in SCAN_SOURCES


def gate_mode(gate: str, cfg=None) -> str:
    """``"hard"`` or ``"soft"``. A gate with no mode, or a word this does not
    know, is hard."""
    name = _MODE_FIELD.get(gate)
    if name is None:
        return HARD_MODE
    return SOFT_MODE if getattr(_cfg(cfg), name, HARD_MODE) == SOFT_MODE else HARD_MODE


def gate_penalty(gate: str, cfg=None) -> float:
    name = _PENALTY_FIELD.get(gate)
    return float(getattr(_cfg(cfg), name, 0.0)) if name else 0.0


def gate_boost(gate: str, cfg=None) -> float:
    name = _BOOST_FIELD.get(gate)
    return float(getattr(_cfg(cfg), name, 0.0)) if name else 0.0


@dataclass
class ScanGateTally:
    """What the gates added to and took off one idea's scan score."""

    boosts: dict[str, float] = field(default_factory=dict)
    penalties: dict[str, float] = field(default_factory=dict)

    def boost(self, gate: str, cfg=None) -> float:
        w = gate_boost(gate, cfg)
        if w > 0:
            self.boosts[gate] = w
        return w

    def penalise(self, gate: str, cfg=None) -> float:
        w = gate_penalty(gate, cfg)
        self.penalties[gate] = w
        return w

    @property
    def net(self) -> float:
        return sum(self.boosts.values()) - sum(self.penalties.values())

    def adjusted(self, base: Optional[float]) -> Optional[float]:
        """The scan score after the weights, in [0, 1]; None stays None."""
        if base is None:
            return None
        return max(0.0, min(1.0, float(base) + self.net))

    def tally_words(self) -> str:
        parts = [f"{g} +{w:.2f}" for g, w in self.boosts.items()]
        parts += [f"{g} -{w:.2f}" for g, w in self.penalties.items()]
        return ", ".join(parts) if parts else "no gate weights"


def strategy_floor(idea) -> float:
    """The idea's strategy-type confidence floor: the ONE floor in scope.

    Read whether or not `PER_STRATEGY_CONFIDENCE_FLOOR_ENABLED` is on. That
    flag decides the house rule; in scope the per-type floor is the rule. A
    table that cannot answer falls back to the flat global, the stricter one
    for every type but scalp.
    """
    from bot.config import CONFIG
    try:
        strategy = str(getattr(idea, "strategy_type", None) or "swing")
        return float(CONFIG.strategy_types.get_min_confidence(strategy))
    except Exception:  # noqa: BLE001 -- a floor that cannot be read is the stricter one
        return float(CONFIG.risk.min_confidence)


def confidence_line(idea, tally: ScanGateTally) -> tuple[bool, str]:
    """``(cleared, check line)`` for the in-scope CONFIDENCE reading."""
    from bot.risk.confidence_floor import confidence_for_floor

    floor = strategy_floor(idea)
    base = confidence_for_floor(idea)
    score = tally.adjusted(base)
    if score is None:
        return False, f"CONFIDENCE: unread < {floor} minimum (scan score, strategy-type floor)"
    how = f"scan score {base:.2f}, {tally.tally_words()}"
    if score >= floor:
        return True, f"CONFIDENCE: {score:.2f} OK (min {floor} strategy-type floor; {how})"
    return False, f"CONFIDENCE: {score:.2f} < {floor} minimum (strategy-type floor; {how})"


def clears_scan_floor(idea, cfg=None) -> bool:
    """Would this idea clear CONFIDENCE in scope with no gate weights applied?

    What a scan card asks before it offers a button to a PAPER caller. With
    the scope off this is the house rule.
    """
    from bot.risk.confidence_floor import clears_confidence_floor, confidence_for_floor

    if getattr(_cfg(cfg), "gate_reweight_enabled", False) is not True:
        return clears_confidence_floor(idea)
    score = confidence_for_floor(idea)
    return score is not None and score >= strategy_floor(idea)


def scan_floor_for(idea, cfg=None) -> float:
    """The floor `clears_scan_floor` compares against, for a sentence."""
    from bot.risk.confidence_floor import min_confidence_for

    if getattr(_cfg(cfg), "gate_reweight_enabled", False) is not True:
        return min_confidence_for(idea)
    return strategy_floor(idea)


def bid_dominance_passed(gate20: dict, cfg=None) -> bool:
    """The in-scope bid-dominance verdict: the measured ratio against the
    scanner's own required ratio. A ratio nobody read keeps the house's
    verdict (fail-closed on an unavailable book)."""
    ratio = gate20.get("bid_ask_ratio")
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
        return bool(gate20.get("passed"))
    return float(ratio) >= float(_cfg(cfg).gate_bid_dominance_ratio)


# ── What the risk gate calls, in scope only ─────────────────────────────

#: The tag `scan_row_idea` stamps on a scan card's idea: the trend the scan
#: read off its own 4h bars. The house MTF reader does not parse it, so a
#: live evaluation of the same idea reads what it always read.
TREND_TAG = "SCAN_TREND_4H="


def tally_for(idea, *, live_mode: bool, cfg=None) -> Optional[ScanGateTally]:
    """A fresh tally when this evaluation is in scope, else None.

    The risk gate asks once and branches on ``is not None``: out of scope it
    holds no tally and runs every line it ran before this module existed.
    """
    return ScanGateTally() if in_scope(idea, live_mode=live_mode, cfg=cfg) else None


def settle(gate: str, ok: bool, reason: str, tally: ScanGateTally,
           passed: list, failed: list, cfg=None) -> None:
    """Book one measured gate reading onto the check lists.

    A pass is a pass (with the gate's boost, where it has one). A failure
    refuses when the gate is hard, and when it is soft is recorded on the
    passed list as a soft failure with its penalty taken off the scan score.
    """
    if ok:
        w = tally.boost(gate, cfg)
        passed.append(f"{gate}: {reason}" + (f" (scan score +{w:.2f})" if w > 0 else ""))
    elif gate_mode(gate, cfg) == SOFT_MODE:
        w = tally.penalise(gate, cfg)
        passed.append(f"{gate}: soft fail, scan score -{w:.2f} ({reason})")
    else:
        failed.append(f"{gate}: {reason}")


def scan_trend(idea) -> str:
    """``"bullish"``, ``"bearish"`` or ``""`` from the idea's scan-trend tag."""
    for tag in getattr(idea, "signals_used", None) or ():
        if isinstance(tag, str) and tag.startswith(TREND_TAG):
            word = tag[len(TREND_TAG):].strip().lower()
            return word if word in ("bullish", "bearish") else ""
    return ""


def settle_mtf(idea, house_refusal: Optional[str], tally: ScanGateTally,
               passed: list, failed: list, cfg=None) -> None:
    """MTF_ALIGNMENT in scope: the house reading first, then the scan's 4h
    trend. A switched-off gate, or a trend nobody read, is the house's own
    skip line: no boost and no refusal."""
    from bot.config import CONFIG

    if house_refusal is not None:
        settle(MTF_ALIGNMENT, False, house_refusal.split(": ", 1)[-1],
               tally, passed, failed, cfg)
        return
    trend = scan_trend(idea)
    if CONFIG.risk.mtf_alignment_gate_enabled is not True or not trend:
        passed.append("MTF_ALIGNMENT: aligned or skipped (no data)")
        return
    direction = str(getattr(idea.direction, "value", idea.direction)).upper()
    opposed = (trend == "bearish") == (direction == "LONG")
    settle(MTF_ALIGNMENT, not opposed,
           (f"4h trend {trend.upper()} opposes {direction} entry (scan bars)" if opposed
            else f"4h trend {trend} aligned (scan bars)"),
           tally, passed, failed, cfg)


def settle_bid(gate20: dict, tally: ScanGateTally, passed: list, failed: list,
               cfg=None) -> None:
    """BID_DOMINANCE in scope, against the scanner's own required ratio."""
    ok = bid_dominance_passed(gate20, cfg)
    ratio = gate20.get("bid_ask_ratio")
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
        reason = str(gate20.get("reason") or "order book not read")
    else:
        need = float(_cfg(cfg).gate_bid_dominance_ratio)
        reason = (f"favoured side {float(ratio):.2f}:1 "
                  f"{'meets' if ok else 'is under'} {need:.2f}:1 required (scan)")
    settle(BID_DOMINANCE, ok, reason, tally, passed, failed, cfg)


def settle_liquidity(order_flow, sig, position_usd, symbol: str,
                     tally: ScanGateTally, passed: list, failed: list,
                     cfg=None) -> None:
    """LIQUIDITY in scope, off a fresh same-symbol order-flow reading.

    ``sig`` is the reading the bid-dominance gate just vetted for symbol and
    age, or None. The guard itself answers None both for a book that is deep
    enough and for a book it never resolved, so a pass is claimed (and
    boosted) only where the book component was read.
    """
    if order_flow is None or sig is None:
        passed.append("LIQUIDITY: skipped (no fresh order flow data)")
        return
    try:
        size = float(position_usd) if position_usd is not None else 0.0
    except (TypeError, ValueError):
        size = 0.0
    refusal = order_flow.liquidity_guard(sig, position_size_usd=size, symbol=symbol)
    if refusal:
        failed.append(refusal if str(refusal).startswith(f"{LIQUIDITY}:")
                      else f"{LIQUIDITY}: {refusal}")
        return
    if "book" not in (getattr(sig, "components_ok", None) or ()):
        passed.append("LIQUIDITY: skipped (order book not read)")
        return
    settle(LIQUIDITY, True, "spread and top depth OK", tally, passed, failed, cfg)


def settle_confidence(idea, tally: ScanGateTally, passed: list, failed: list) -> None:
    """CONFIDENCE in scope: asked once, last, after the gate weights."""
    ok, line = confidence_line(idea, tally)
    (passed if ok else failed).append(line)


# ── The badges a scan card carries ──────────────────────────────────────

def scan_trend_word(price, sma20, sma50) -> str:
    """``"bullish"``, ``"bearish"`` or ``""`` from the scan's own 4h bars.

    Bullish is the price above the SMA50 with the SMA20 at or above it;
    bearish the mirror. Anything else, or a figure nobody read, is no trend.
    """
    vals = []
    for v in (price, sma20, sma50):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v <= 0:
            return ""
        vals.append(float(v))
    px, s20, s50 = vals
    if px > s50 and s20 >= s50:
        return "bullish"
    if px < s50 and s20 <= s50:
        return "bearish"
    return ""


def _badge(gate: str, state: str, note: str) -> dict:
    return {"gate": gate, "state": state, "note": note}


def mtf_badge(direction: str, htf_trend: str, cfg=None) -> dict:
    from bot.config import CONFIG
    if CONFIG.risk.mtf_alignment_gate_enabled is not True:
        return _badge(MTF_ALIGNMENT, OFF, "this gate is switched off")
    if htf_trend not in ("bullish", "bearish"):
        return _badge(MTF_ALIGNMENT, UNREAD, "no clear 4h trend was read")
    opposed = (htf_trend == "bearish") == (direction == "LONG")
    if not opposed:
        return _badge(MTF_ALIGNMENT, PASS, f"4h trend {htf_trend}")
    state = SOFT if gate_mode(MTF_ALIGNMENT, cfg) == SOFT_MODE else FAIL
    return _badge(MTF_ALIGNMENT, state, f"4h trend {htf_trend} opposes {direction}")


def taker_badge(order_flow, symbol: str, direction: str, cfg=None) -> dict:
    if order_flow is None:
        return _badge(TAKER_3BAR, UNREAD, "read when the card is tapped")
    try:
        got = order_flow.check_taker_3bar_gate(symbol, direction)
    except Exception as exc:  # noqa: BLE001 -- a badge that cannot be read says so
        return _badge(TAKER_3BAR, UNREAD, f"could not be read ({type(exc).__name__})")
    if len(got.get("ratios") or ()) < 3:
        return _badge(TAKER_3BAR, UNREAD, "fewer than three taker bars on record")
    if got.get("passed"):
        return _badge(TAKER_3BAR, PASS, "three taker bars confirm")
    state = SOFT if gate_mode(TAKER_3BAR, cfg) == SOFT_MODE else FAIL
    return _badge(TAKER_3BAR, state, "the last three taker bars do not confirm")


def card_gate_badges(*, direction: str, score, costed, htf_trend: str,
                     symbol: str, order_flow=None, strategy_type: str = "swing",
                     cfg=None) -> list[dict]:
    """The six badges for one scan card, in `CARD_GATES` order.

    What the PAPER gate would say of this card as it stands, from what the
    scan itself read. LIQUIDITY and BID_DOMINANCE need an order-book reading
    the scan does not take, so they are UNREAD here and read at the tap.

    ``costed`` is the card's `trade_costs.NetRewardRisk` (None when a level
    could not be read). The RISK_REWARD badge reads the ratio AFTER FEES, the
    one the card prints, and stays honest about the gate, which reads the
    ratio before them: under the minimum before fees is ``fail`` (the gate
    refuses it); over it before fees and under it after them, or a target
    that does not cover the fees, is ``soft`` (the gate passes it, so it
    needs your OK, not your rule); over it after fees is ``pass``.
    """
    from types import SimpleNamespace

    from bot.config import CONFIG

    cfg = _cfg(cfg)
    out = [_badge(LIQUIDITY, UNREAD, "read when the card is tapped"),
           mtf_badge(direction, htf_trend, cfg),
           taker_badge(order_flow, symbol, direction, cfg),
           _badge(BID_DOMINANCE, UNREAD, "read when the card is tapped")]
    tally = ScanGateTally()
    for b in out:
        if b["state"] == SOFT:
            tally.penalise(b["gate"], cfg)
        elif b["state"] == PASS:
            tally.boost(b["gate"], cfg)
    stand_in = SimpleNamespace(strategy_type=strategy_type, source="scan_skill")
    floor = scan_floor_for(stand_in, cfg)
    base = None if isinstance(score, bool) or not isinstance(score, (int, float)) else float(score)
    adj = tally.adjusted(base)
    if adj is None:
        out.append(_badge(CONFIDENCE, UNREAD, "the scan score could not be read"))
    else:
        out.append(_badge(CONFIDENCE, PASS if adj >= floor else FAIL,
                          f"{adj:.2f} against a floor of {floor:g}"))
    out.append(_rr_badge(costed, float(CONFIG.strategy_types.get_min_rr(strategy_type))))
    return out


def _rr_badge(costed, min_rr: float) -> dict:
    """The RISK_REWARD badge off a `NetRewardRisk` (see `card_gate_badges`).
    The 0.01 is the paper gate's own tolerance on the same comparison."""
    gross = getattr(costed, "gross", None)
    if costed is None or isinstance(gross, bool) or not isinstance(gross, (int, float)) \
            or gross != gross:
        return _badge(RISK_REWARD, UNREAD, "the ratio could not be read")
    if gross < min_rr - 0.01:
        return _badge(RISK_REWARD, FAIL, f"{gross:.2f} against a minimum of {min_rr:g}")
    if costed.fee_losing:
        return _badge(RISK_REWARD, SOFT,
                      f"{gross:.2f} before fees; the target does not cover the fees")
    net = float(costed.net)
    if net >= min_rr - 0.01:
        return _badge(RISK_REWARD, PASS, f"{net:.2f} after fees against a minimum of {min_rr:g}")
    return _badge(RISK_REWARD, SOFT,
                  f"{gross:.2f} before fees, {net:.2f} after, against a minimum of {min_rr:g}")
