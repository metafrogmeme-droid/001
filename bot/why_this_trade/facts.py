"""What a prompt is told about a signal: text and numbers, copied out.

``signal_facts`` READS a signal and returns a new dict of strings, numbers,
booleans and None. Nothing it returns refers to the signal, so nothing
downstream of it can change one. It is handed only what the bot already
holds when the signal is shown: the signal's own fields, the ATR the engine
kept for it, the funding rate the analysis cached, and the configured margin
mode and leverage standard. It fetches nothing.

THREE THINGS ARE NOT SENT TO THE MODEL, on purpose:

* the pair. The copy rules allow no token mention in the model's sentence,
  so the model is not told the name and the strategy's own reasons have it
  replaced with "this market". The pair is kept in the facts for the card's
  heading and for the check that the sentence does not name it.
* the entry, stop and target as prices. The model is told how far apart they
  are, in percent of the entry. A sentence cannot quote a level it was never
  given, and ``card.line_violations`` refuses a number that is not in the
  message.
* a size. The risk gate sizes a trade when it is confirmed, per account; at
  signal time there is no size on record, and the message says so.

ABSENT IS SAID, NEVER ZERO. A figure nobody measured is ``None`` here and
"not on record" in the message.
"""
from __future__ import annotations

import hashlib
import math
import re
from typing import Any, Optional

NOT_ON_RECORD = "not on record"
#: What stands where the strategy's reasons named the asset.
THIS_MARKET = "this market"
#: The most characters of the strategy's reasons a prompt is handed.
REASONS_MAX = 600
#: The most entries of ``signals_used`` a prompt is handed.
SIGNALS_MAX = 8
#: The quotes a ticker may carry when a text names the pair.
_QUOTES = ("USDT", "USDC", "USD")


def _num(value: Any) -> Optional[float]:
    """A finite float, or None. A bool is not a number."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _word(value: Any, limit: int = 40) -> Optional[str]:
    """A short label on record, or None. ``unknown`` and blank are absent."""
    if value is None:
        return None
    text = " ".join(str(getattr(value, "value", value)).split())[:limit]
    if not text or text.lower() in ("unknown", "none", "null"):
        return None
    return text


def _label(value: Any, limit: int = 40) -> Optional[str]:
    """A code-style label (``momentum_confluence``) as words. A sentence that
    repeated the underscore would be refused as markup, and the card with it;
    the model is handed the words instead."""
    word = _word(value, limit)
    return None if word is None else (" ".join(word.replace("_", " ").split()) or None)


def base_symbol(asset: Any) -> str:
    """``BTC`` from ``BTC/USDT`` or ``BTC/USDT:USDT``; the text as it came
    when it has no quote."""
    text = str(asset or "").strip().upper().split(":")[0]
    return text.split("/")[0] if "/" in text else text


def asset_words(asset: Any) -> list[str]:
    """The words that name this signal's asset: its ticker, and the common
    names the news matcher already maps to that ticker."""
    base = base_symbol(asset)
    if not base:
        return []
    words = [base]
    try:
        from bot.core.news import _NAME_ALIASES

        words += sorted(name for name, ticker in _NAME_ALIASES.items()
                        if ticker == base)
    except Exception:  # noqa: BLE001 -- the ticker alone still names it
        pass
    return words


def asset_pattern(words: list[str]) -> Optional[re.Pattern[str]]:
    """A pattern for a mention of the asset. The ticker is matched in upper
    case only (``OP`` and ``ONE`` are words in lower case), with its quote
    when it carries one; a common name is matched in any case."""
    if not words:
        return None
    quote = "|".join(_QUOTES)
    parts = [rf"(?<![A-Za-z0-9])\$?{re.escape(words[0])}"
             rf"(?:[/\-_]?(?:{quote})(?::(?:{quote}))?)?(?![A-Za-z0-9])"]
    parts += [rf"(?i:\b{re.escape(name)}\b)" for name in words[1:]]
    return re.compile("|".join(parts))


def _reasons(idea: Any, words: list[str]) -> Optional[str]:
    """The strategy's own reasons as one line, the asset's name replaced."""
    raw = getattr(idea, "reasoning", None)
    if not isinstance(raw, str):
        return None
    # The reasons without the provenance tag stapled in front of them
    # (`thesis_prose`): a tag with nothing after it is not a reason.
    from bot.formatters.thesis_text import thesis_prose

    prose = thesis_prose(raw)
    if prose is None:
        return None
    text = " ".join(re.sub(r"<[^<>]{0,200}>", " ", prose).split())
    pattern = asset_pattern(words)
    if pattern is not None:
        text = pattern.sub(THIS_MARKET, text)
    text = text[:REASONS_MAX].strip()
    return text or None


def eligible(idea: Any) -> bool:
    """Whether this is a signal a strategy made, so there is something to
    explain.

    A hand-typed ticket is the person's own trade: no rule made it, and a
    card saying one did would be false. A drift re-offer carries another
    idea's confidence over rebuilt levels with no analysis behind them. The
    readings are the ones the rest of the bot asks (``quality_reading``,
    ``entry_typed``, ``confidence_inherited_from``).
    """
    if idea is None:
        return False
    try:
        from bot.risk.quality_ladder import quality_reading

        if not quality_reading(idea).measured:
            return False
    except Exception:  # noqa: BLE001 -- a reading that fails is not a yes
        return False
    if getattr(idea, "entry_typed", False):
        return False
    if getattr(idea, "confidence_inherited_from", None) is not None:
        return False
    return bool(_word(getattr(idea, "id", None), 80))


def signal_key(idea: Any) -> Optional[str]:
    """The key a signal's card is kept under: the key of the call it
    re-offers when it is a re-offer, its own id otherwise. The same key the
    website's signal stream holds the call under."""
    repeat = getattr(idea, "repeat_of", None)
    if isinstance(repeat, str) and repeat.strip():
        return repeat.strip()
    return _word(getattr(idea, "id", None), 80)


def is_reoffer(idea: Any) -> bool:
    repeat = getattr(idea, "repeat_of", None)
    return isinstance(repeat, str) and bool(repeat.strip())


def _pct(part: float, whole: float) -> float:
    return round(abs(part) / whole * 100.0, 2)


def signal_facts(idea: Any, *, atr: Any = None, funding_rate: Any = None,
                 leverage: Any = None, margin_mode: Any = None) -> Optional[dict]:
    """The facts of one signal, or None when it has none to explain.

    ``atr`` is the ATR the engine kept for this idea, ``funding_rate`` the
    rate the analysis cached (a fraction per interval), ``leverage`` the
    venue leverage standard an order starts from and ``margin_mode`` the
    configured mode. Each may be None, and is then said to be not on record.
    Never raises; reads ``idea`` and writes nothing to it.
    """
    try:
        return _signal_facts(idea, atr, funding_rate, leverage, margin_mode)
    except Exception:  # noqa: BLE001 -- no facts, no card; the signal is untouched
        return None


def _signal_facts(idea: Any, atr: Any, funding_rate: Any, leverage: Any,
                  margin_mode: Any) -> Optional[dict]:
    if not eligible(idea):
        return None
    entry = _num(getattr(idea, "entry_price", None))
    stop = _num(getattr(idea, "stop_loss", None))
    target = _num(getattr(idea, "take_profit", None))
    side = _word(getattr(idea, "direction", None), 8)
    side = side.upper() if side else None
    if entry is None or entry <= 0 or stop is None or target is None:
        return None
    if side not in ("LONG", "SHORT") or stop == entry or target == entry:
        return None
    pair = _word(getattr(idea, "asset", None), 40)
    if pair is None:
        return None
    words = asset_words(pair)

    stop_pct = _pct(entry - stop, entry)
    target_pct = _pct(target - entry, entry)

    # The ratio the signal's own card prints, and what the fees leave of it
    # (`printed_rr`, `idea_net_rr`). Three answers after fees: a ratio, a
    # target that does not cover the fees, and a leg nobody could read.
    rr: Optional[float] = None
    net_rr: Optional[float] = None
    fee_losing: Optional[bool] = None
    try:
        from bot.core.signal_levels import printed_rr
        from bot.core.trade_costs import idea_net_rr

        rr = printed_rr(entry, stop, target)
        costed = idea_net_rr(idea) if rr is not None else None
        if costed is not None:
            fee_losing = bool(costed.fee_losing)
            net_rr = None if costed.net is None else round(float(costed.net), 2)
    except Exception:  # noqa: BLE001 -- a ratio nobody could read is not on record
        rr, net_rr, fee_losing = None, None, None

    atr_value: Optional[float] = None
    try:
        from bot.core.signal_levels import atr_on_record

        atr_value = atr_on_record(atr)
    except Exception:  # noqa: BLE001
        atr_value = None
    atr_pct = None if atr_value is None else _pct(atr_value, entry)
    stop_atr = (None if atr_value is None
                else round(abs(entry - stop) / atr_value, 2))

    mode = _word(margin_mode, 12)
    mode = mode.lower() if mode else None
    lev = _num(leverage)
    lev_int = int(lev) if lev is not None and lev >= 1 else None
    liq_pct: Optional[float] = None
    if mode == "isolated" and lev_int is not None:
        try:
            from bot.guardian.digital_twin import liquidation_move_frac

            frac = liquidation_move_frac(lev_int)
            liq_pct = None if frac is None else round(frac * 100.0, 2)
        except Exception:  # noqa: BLE001
            liq_pct = None
    stop_first = None if liq_pct is None else bool(stop_pct < liq_pct)

    rate = _num(funding_rate)
    funding_pct = None if rate is None else round(rate * 100.0, 4)
    if rate is None:
        funding_side = None
    elif rate == 0:
        funding_side = "flat"
    else:
        pays = (side == "LONG") == (rate > 0)
        funding_side = "pays" if pays else "receives"

    signals = getattr(idea, "signals_used", None)
    used = [w for w in (_label(s, 40) for s in (signals or ())[:SIGNALS_MAX])
            if w] if isinstance(signals, (list, tuple)) else []
    pattern = asset_pattern(words)
    if pattern is not None:
        used = [pattern.sub(THIS_MARKET, w) for w in used]

    return {
        "pair": pair,
        "asset_words": words,
        "side": side,
        "strategy_type": _label(getattr(idea, "strategy_type", None)),
        "signal_type": _label(getattr(idea, "signal_type", None)),
        "timeframe": _word(getattr(idea, "timeframe", None), 12),
        "htf_trend": _word(getattr(idea, "htf_trend", None), 12),
        "reasons": _reasons(idea, words),
        "signals_used": used,
        "stop_distance_pct": stop_pct,
        "target_distance_pct": target_pct,
        "reward_to_risk": rr,
        "net_reward_to_risk": net_rr,
        "target_below_fees": fee_losing,
        "atr_pct": atr_pct,
        "stop_distance_atr": stop_atr,
        "margin_mode": mode,
        "venue_leverage": lev_int,
        "liquidation_distance_pct": liq_pct,
        "stop_before_liquidation": stop_first,
        "funding_rate_pct": funding_pct,
        "funding_side": funding_side,
    }


def _said(value: Any) -> str:
    """The value when it is on record, else the words for one nobody read."""
    return NOT_ON_RECORD if value is None else str(value)


def _plain_number(value: float) -> str:
    """A figure as the model reads it: no exponent, no trailing zeros."""
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return text or "0"


def facts_message(facts: dict) -> str:
    """The one message every agent is sent. The same facts give the same
    text, byte for byte, so its hash names what a card was written from."""
    f = facts
    n = _plain_number
    strategy = " / ".join(w for w in (f.get("strategy_type"), f.get("signal_type")) if w)
    lines = [
        "A signal made by the strategy's rules, already shown to the reader:",
        f"- side: {f['side']}",
        f"- strategy: {strategy or NOT_ON_RECORD}",
        f"- timeframe: {_said(f.get('timeframe'))}",
        f"- higher-timeframe trend: {_said(f.get('htf_trend'))}",
        f"- the strategy's own reasons: {_said(f.get('reasons'))}",
        "- inputs the strategy used: "
        + (", ".join(f.get("signals_used") or ()) or NOT_ON_RECORD),
        f"- entry to stop: {n(f['stop_distance_pct'])}% of the entry price",
        f"- entry to target: {n(f['target_distance_pct'])}% of the entry price",
        "- reward to risk: "
        + (NOT_ON_RECORD if f.get("reward_to_risk") is None
           else n(f["reward_to_risk"])),
        "- reward to risk after fees: "
        + ("the target does not cover the fees" if f.get("target_below_fees")
           else NOT_ON_RECORD if f.get("net_reward_to_risk") is None
           else n(f["net_reward_to_risk"])),
        "- ATR: "
        + (NOT_ON_RECORD if f.get("atr_pct") is None else
           f"{n(f['atr_pct'])}% of the entry price; the stop is "
           f"{n(f['stop_distance_atr'])} ATR from the entry"),
        "Risk controls:",
        "- size: set by the bot's risk gate when a trade is confirmed, per "
        f"account; at signal time it is {NOT_ON_RECORD}",
        f"- margin mode: {_said(f.get('margin_mode'))}",
        "- leverage: "
        + (NOT_ON_RECORD if f.get("venue_leverage") is None else
           f"at most {f['venue_leverage']}x (the risk gate may lower it at confirm)"),
        "- distance to liquidation: "
        + (NOT_ON_RECORD if f.get("liquidation_distance_pct") is None else
           f"about {n(f['liquidation_distance_pct'])}% from the entry at "
           f"{f['venue_leverage']}x isolated margin (an estimate); the stop is "
           + ("nearer than that" if f.get("stop_before_liquidation")
              else "not nearer than that")),
        "- funding: "
        + (NOT_ON_RECORD if f.get("funding_rate_pct") is None else
           f"{n(f['funding_rate_pct'])}% per interval; "
           + {"pays": "this side pays it", "receives": "this side receives it",
              "flat": "neither side pays"}[f["funding_side"]]),
    ]
    return "\n".join(lines)


def facts_hash(facts: dict) -> str:
    return hashlib.sha256(facts_message(facts).encode("utf-8")).hexdigest()
