"""Per-user strategy gate — the chosen preset, enforced at confirm time.

The Guardian principle on the bot's own confirm path: the user picks a
strategy in their own words (a preset from the same catalogue the
marketplace serves), and this gate makes that choice REFUSE non-compliant
confirms for them. Deterministic, tighten-only: it can veto a trade, it can
never create one, and it never touches the operator's global stance.

Honesty rules (the same contract the web Authority Envelope carries):
- Only gates the confirm-time facts can truly evaluate are enforced.
  A TradeIdea carries its asset, its confidence and its side; it does NOT
  carry the scan-time regime or volume-spike readings, or any RSI. So
  `confidence_threshold`, an explicit `symbols` list and a `direction` rule
  enforce here; `regime`, `volume_spike_min` and the "top3_volume" symbol
  rule apply when `/run` scans (where those facts exist) and are reported
  as `scan_only`; `rsi_threshold` and `rsi_min` bind only in the backtest,
  because `/run` holds no candle window either, and are reported as
  `backtest_only`. The gate never claims more protection than it delivers.
- Every refusal names its rule with the numbers that tripped it.
- No selection → ok (an unselected user confirms exactly as before).

Pure: preset + idea facts in, verdict out. The engine does the I/O.
"""

from __future__ import annotations

from typing import Any, Optional

from bot.utils.market_symbols import base_ticker, perp_symbol  # noqa: F401  (re-exported)

# The spellings live in a leaf (`bot/utils/market_symbols.py`) so a money
# module can read them without this module's imports; the names stay here
# because every caller reads them from here.
_base = base_ticker


#: Read only by the backtest: no idea and no `/run` scan carries an RSI.
BACKTEST_ONLY_GATES = ("rsi_threshold", "rsi_min")
#: Applied when `/run` scans, never at confirm.
SCAN_GATES = ("regime", "volume_spike_min",
              "fast_period", "slow_period", "ma_timeframe",
              "momentum_period", "trend_period", "atr_period", "momentum_threshold",
              "bar_timeframe")


def side_rule(raw: Any) -> Optional[str]:
    """The side a preset or community rule allows.

    ``"LONG"`` or ``"SHORT"`` for ``long_only`` / ``short_only`` (also
    ``long`` / ``short``, any case, ``-`` for ``_``); None when no rule is
    set; ``""`` when a rule is set but its spelling is not one of those, which
    every caller refuses instead of admitting both sides. The one reading for
    the confirm gates, ``/run`` and the backtest.
    """
    key = str(raw or "").strip().lower().replace("-", "_")
    if not key:
        return None
    return {"long_only": "LONG", "long": "LONG",
            "short_only": "SHORT", "short": "SHORT"}.get(key, "")


def idea_side(direction: Any) -> Optional[str]:
    """An idea's side, ``"LONG"`` or ``"SHORT"``, or None when it cannot be read.

    ``Direction`` is a ``(str, Enum)``: ``str(Direction.LONG)`` is
    ``"Direction.LONG"``, so the value is read, never the ``str()``. Reading the
    ``str()`` made a long-only community strategy refuse every LONG.
    """
    v = getattr(direction, "value", direction)
    if not isinstance(v, str):
        return None
    v = v.strip().upper()
    return v if v in ("LONG", "SHORT") else None


def _side_refusal(label: str, rule: Any, direction: Any) -> Optional[str]:
    """The refusal sentence when ``direction`` breaks ``rule``, else None."""
    want = side_rule(rule)
    if want is None:
        return None
    if not want:
        return (f"{label}: this strategy's side rule ({rule!r}) could not be "
                "read — refused (unreadable is never assumed to pass).")
    got = idea_side(direction)
    if got is None:
        return (f"{label}: this idea's side could not be read — refused "
                "(unreadable is never assumed to pass).")
    if got != want:
        return f"{label}: this strategy is {want.lower()}-only — {got} refused."
    return None


def volume_ratio_clears(ratio: Any, minimum: Any) -> bool:
    """True only when the measured volume/average is at least ``minimum``.

    The 2× boolean spike flag is not this ratio. An unreadable ratio does
    not clear a 3× gate, and a missing minimum is not a pass.
    """
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
        return False
    if isinstance(minimum, bool) or not isinstance(minimum, (int, float)):
        return False
    return float(ratio) >= float(minimum)


def signal_clears_volume_min(signal: Any, minimum: Any) -> bool:
    """The scan filter and the backtest gate share this reading."""
    return volume_ratio_clears(getattr(signal, "volume_spike_ratio", None), minimum)


def resolve_key(raw, presets, aliases) -> Optional[str]:
    """slug ('dip-sniper') | alias ('dip') | key ('dip sniper') → canonical
    preset key, or None. The web and Telegram surfaces speak different
    spellings of the same catalogue; the store only ever holds the key. A
    renamed preset's old key or slug resolves to its current key
    (``user_strategy_store.RENAMED_KEYS``)."""
    from bot.core.user_strategy_store import RENAMED_KEYS
    r = str(raw or "").strip().lower()
    if not r:
        return None
    r = (aliases or {}).get(r, r)
    r = RENAMED_KEYS.get(r, r)
    if r in (presets or {}):
        return r
    r2 = r.replace("-", " ")
    r2 = RENAMED_KEYS.get(r2, r2)
    return r2 if r2 in (presets or {}) else None


def describe_gates(preset: dict) -> tuple[list[str], list[str]]:
    """(confirm_gates, scan_gates) — the SAME split check_confirm enforces,
    exported so every surface states it identically and none can overclaim.
    The RSI gates are in neither list: `backtest_gates` names them."""
    confirm: list[str] = []
    scan: list[str] = [g for g in SCAN_GATES if preset.get(g) is not None]
    syms = preset.get("symbols")
    if isinstance(syms, (list, tuple)) and syms:
        confirm.append("symbols")
    elif isinstance(syms, str) and syms:
        scan.append(f"symbols:{syms}")
    if side_rule(preset.get("direction")) is not None:
        confirm.append("direction")
    if preset.get("confidence_threshold") is not None:
        confirm.append(f"confidence>={float(preset['confidence_threshold']) * 100:.0f}%")
    return confirm, scan


def gate_words(preset: dict, gate: str) -> str:
    """A gate name from `describe_gates` or `backtest_gates`, in words, with
    the preset's own value: what `/mystrategy` prints for each one."""
    if gate == "symbols":
        return "its symbols (" + ", ".join(str(s) for s in preset.get("symbols") or ()) + ")"
    if gate == "direction":
        side = side_rule(preset.get("direction"))
        return f"{side.lower()} only" if side else "its side rule"
    if gate.startswith("confidence>="):
        return "confidence \u2265 " + gate.split(">=", 1)[1]
    if gate.startswith("symbols:"):
        return gate.split(":", 1)[1].replace("_", " ")
    if gate == "regime":
        return f"regime {preset.get('regime')}"
    if gate == "volume_spike_min":
        return f"volume spike \u2265 {float(preset['volume_spike_min']):g}\u00d7"
    if gate == "rsi_min":
        return f"RSI \u2265 {preset.get('rsi_min')}"
    if gate == "rsi_threshold":
        return f"RSI below {preset.get('rsi_threshold')}"
    return gate.replace("_", " ")


def backtest_gates(preset: dict) -> list[str]:
    """The gates only the backtest reads: no idea or `/run` scan holds an RSI."""
    return [g for g in BACKTEST_ONLY_GATES if preset.get(g) is not None]


def check_custom(entry: Optional[dict], asset: str, confidence: Any,
                 direction: Any = None) -> dict:
    """The same contract for a COMMUNITY snapshot: only signal-checkable
    gates enforce, refusals name their rule, an unreadable snapshot fails
    CLOSED. `regime_filter` is scan-only here — a TradeIdea carries no
    regime reading, so claiming it would be claiming more than we deliver.
    """
    if not isinstance(entry, dict) or not entry.get("slug"):
        return {"ok": False, "enforced": [], "scan_only": [],
                "reason": ("Your pinned strategy could not be read — confirms are "
                           "refused until it can be (fail closed). "
                           "/mystrategy off disarms it.")}
    g = entry.get("gates") or {}
    label = entry.get("label") or entry.get("slug")
    enforced: list[str] = []
    scan_only: list[str] = []
    if g.get("regime_filter"):
        scan_only.append("regime")

    base = _base(asset)
    syms = g.get("symbols")
    if isinstance(syms, (list, tuple)) and syms:
        enforced.append("symbols")
        allow = {_base(x) for x in syms}
        if base not in allow:
            return {"ok": False, "enforced": enforced, "scan_only": scan_only,
                    "reason": (f"{label}: {base} is outside this strategy's symbols "
                               f"({', '.join(sorted(allow))}).")}
    deny = g.get("blocked_symbols")
    if isinstance(deny, (list, tuple)) and deny:
        enforced.append("blocked")
        if base in {_base(x) for x in deny}:
            return {"ok": False, "enforced": enforced, "scan_only": scan_only,
                    "reason": f"{label}: {base} is on this strategy's blocked list."}
    if side_rule(g.get("direction")) is not None:
        enforced.append("direction")
        refusal = _side_refusal(str(label), g.get("direction"), direction)
        if refusal:
            return {"ok": False, "enforced": enforced, "scan_only": scan_only,
                    "reason": refusal}
    thr = g.get("confidence_threshold")
    if thr is not None:
        enforced.append("confidence")
        try:
            conf = float(confidence)
        except (TypeError, ValueError):
            return {"ok": False, "enforced": enforced, "scan_only": scan_only,
                    "reason": (f"{label}: this idea carries no readable confidence — "
                               "refused (unreadable is never assumed to pass).")}
        if conf < float(thr):
            return {"ok": False, "enforced": enforced, "scan_only": scan_only,
                    "reason": (f"{label}: confidence {conf * 100:.0f}% is below this "
                               f"strategy's {float(thr) * 100:.0f}% floor.")}
    return {"ok": True, "enforced": enforced, "scan_only": scan_only}


def not_run_live(preset: Any) -> bool:
    """True when the live bot does not run this preset's rule.

    `strategy_catalog.live_runs` is the one reading; this is its negation for
    the gate, the arming surfaces and the dashboard's button.
    """
    from bot.core.strategy_catalog import live_runs
    return isinstance(preset, dict) and not live_runs(preset)


def arm_refusal(preset_key: str, preset: Any) -> Optional[str]:
    """Why ``preset`` cannot be armed as a user's strategy, or None.

    A preset the live bot does not run cannot be anyone's strategy: arming
    it vetoed confirms against its symbol list and nothing else, while the
    reply said its rule applied when /run scans. /run places nothing for it.
    """
    if not not_run_live(preset):
        return None
    label = preset.get("label", preset_key)
    return (f"{label} cannot be your strategy: the live bot does not run its rule, "
            "so no idea it sees is that rule's trade. Its card and the frozen "
            "backtest describe it.")


def check_confirm(preset_key: str, preset: Optional[dict],
                  asset: str, confidence: Any, direction: Any = None) -> dict:
    """→ {ok, reason (when refused), enforced: [..], scan_only: [..],
    backtest_only: [..]}.

    ``direction`` is the idea's side. A preset with a side rule refuses an
    idea whose side breaks it, or whose side cannot be read.

    `preset is None` means the stored selection names a preset that no
    longer exists — that is an ARMED gate that cannot be evaluated, and it
    fails CLOSED: choosing a strategy must mean something even when the
    catalogue shifts underneath it. (/mystrategy off always works.)
    """
    if not preset_key:
        return {"ok": True, "enforced": [], "scan_only": []}
    if not isinstance(preset, dict):
        return {"ok": False, "enforced": [], "scan_only": [],
                "reason": (f"Your chosen strategy '{preset_key}' could not be read — "
                           "confirms are refused until it can be (fail closed). "
                           "/mystrategy off disarms it.")}

    enforced: list[str] = []
    scan_only: list[str] = [g for g in SCAN_GATES if preset.get(g) is not None]
    backtest_only = backtest_gates(preset)
    label = preset.get("label", preset_key)

    def verdict(reason: Optional[str] = None) -> dict:
        out = {"ok": reason is None, "enforced": enforced, "scan_only": scan_only,
               "backtest_only": backtest_only}
        if reason is not None:
            out["reason"] = reason
        return out

    # A preset the live bot does not run admits nothing under its name. It
    # used to veto by symbol list alone, so a house ETH idea was confirmed as
    # "ETH Moving-Average Trend" with no moving average read. Armed before
    # this refusal existed, it fails closed, and /mystrategy off disarms it.
    if not_run_live(preset):
        enforced.append("live_runs")
        return verdict(f"{label}: the live bot does not run this strategy's rule, "
                       "so this idea is not its trade — refused. /mystrategy off "
                       "disarms it.")

    syms = preset.get("symbols")
    if isinstance(syms, (list, tuple)) and syms:
        enforced.append("symbols")
        allow = {_base(s) for s in syms}
        if _base(asset) not in allow:
            return verdict(f"{label}: {_base(asset)} is outside "
                           f"this strategy's symbols ({', '.join(sorted(allow))}).")
    elif isinstance(syms, str) and syms:
        # e.g. "top3_volume" — a scan-time universe rule; confirm-time has no
        # volume ranking to evaluate, so it is stated, never silently claimed.
        scan_only.append(f"symbols:{syms}")

    if side_rule(preset.get("direction")) is not None:
        enforced.append("direction")
        refusal = _side_refusal(label, preset.get("direction"), direction)
        if refusal:
            return verdict(refusal)

    thr = preset.get("confidence_threshold")
    if thr is not None:
        enforced.append("confidence")
        try:
            conf = float(confidence)
        except (TypeError, ValueError):
            return verdict(f"{label}: this idea carries no readable "
                           "confidence — refused (unreadable is never assumed to pass).")
        if conf < float(thr):
            return verdict(f"{label}: confidence "
                           f"{conf * 100:.0f}% is below your strategy's "
                           f"{float(thr) * 100:.0f}% floor.")

    return verdict()
