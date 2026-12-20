"""
RUNECLAW — Counterfactual shadow book.

Every idea a gate REJECTS becomes a paper trade in this ledger, filled
and exited off the live ticker stream the scanner already fetches. Every
gate then carries a live, continuously-updated price tag: a gate whose
blocked trades NET POSITIVE R is eating edge; one whose blocked trades
net negative is saving money. This is the substrate for the equity-curve
throttle and the nightly self-audit — and it retro-answers "should this
gate be on?" questions without a backtest.

Recording-only: nothing here ever places, sizes, or influences a real
order. Zero extra API calls — update() rides the futures ticker map the
scanner fetches each cycle (same pattern as the catalog watch).

Accounting is in R-multiples (risk units), not dollars: a shadow trade
has no real size, so its outcome is (exit − entry) / (entry − stop),
signed by direction. Fill semantics mirror live limit entries: a shadow
trade FILLS only when price touches its entry within the limit-expiry
window; untouched entries become "never_filled" and are excluded — the
same non-fill hygiene the parity report applies to real records.

V1 simplifications (documented, conservative): exits use last-price
ticks (no intrabar wicks — misses some SL and some TP touches alike),
static SL/TP only (no trailing), 7-day hard expiry closed at mark.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
import uuid
from typing import Mapping, Optional, Sequence

from bot.core import scan_stats
from bot.utils.atomic_write import atomic_write_json

logger = logging.getLogger(__name__)

_STATE_DIR = os.environ.get("RUNECLAW_STATE_DIR", "data")
DEFAULT_STATE_FILE = os.path.join(_STATE_DIR, "shadow_book.json")

# The fill window of a row that carries no deadline of its own: the live
# limit-entry expiry (4h wall clock). A row recorded since 19 Dec 2026 carries
# `expires_ts`, the close of the first full 4h bar after it was made
# (bot/core/bar_expiry.py), and is held to that instead. Hard horizon: 7d.
FILL_WINDOW_SEC = 14400.0
TRADE_HORIZON_SEC = 7 * 86400.0

_MAX_LIVE = 300      # pending + open cap (newest kept)
_MAX_CLOSED = 2000   # closed-history cap


def _scan_cfg():
    from bot.config import CONFIG
    return CONFIG.scan


def fill_deadline(trade: dict) -> float:
    """The epoch second a PENDING row stops waiting for its fill.

    The row's own `expires_ts` when it carries a readable one, otherwise the
    4h wall-clock window it was recorded under. A row written before the
    bar-tied rule has no deadline and is not re-read under a rule it was not
    recorded with.
    """
    raw = trade.get("expires_ts")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        return float(raw)
    return float(trade["created_ts"]) + FILL_WINDOW_SEC


def _base(symbol: str) -> str:
    s = (symbol or "").upper()
    i = s.find("/")
    return s[:i] if i > 0 else s


def gate_category(gate: Optional[str]) -> str:
    """The stable bucket a gate string belongs to.

    A gate string carries the READING that tripped it -
    "CONFIDENCE: 0.55 < 0.6 minimum" - so grouping on the raw string splits
    one gate across as many buckets as there were distinct readings. The live
    ledger on 2026-08-31 held the confidence floor as EIGHT separate gates
    (11, 8, 8, 4, 3, 3, 2 and 1 trades).

    That matters because the nightly self-audit reads
    ``next(iter(gate_report()))`` - the single highest-net_r bucket - and
    prints it as "the costliest gate". It named a shard of 4 blocked trades
    and presented it as the whole gate: a partial printed as a total, in the
    scoreboard that decides which gate to loosen on a live trading bot.

    Applied at READ time, not at write. Storage keeps the full string in
    ``gate``, ``gates`` and ``reason``, so nothing is lost and the rows
    ALREADY ON DISK aggregate correctly with no migration - the fix reaches
    backwards, which a write-side change could not.

    Splitting on the first colon also collapses the doubled
    "LIQUIDITY: LIQUIDITY: spread ..." engine.py produced. That is fixed at
    its source as well: a canonicaliser that quietly absorbs a malformed
    input is how the malformed input survives.
    """
    head = str(gate or "").split(":", 1)[0].strip().upper()
    # An unlabelled rejection keeps its OWN bucket rather than joining a
    # neighbour's. Merging it would credit its R to a gate that did not earn
    # it, which is the same misattribution one level down.
    return head or "UNLABELLED"


#: What `record_rejection` writes when its caller named no gate at all. It is
#: a placeholder, NOT a gate, so a one-entry list holding it establishes
#: nothing about what blocked the trade.
UNSPECIFIED_GATE = "(unspecified)"

#: The writer ran the FULL risk check set, so `gates` names every check that
#: failed and a one-entry list is a measured SOLE cause.
SCOPE_ALL_CHECKS = "all_checks"
#: The writer rejected BEFORE the risk engine ran — check #17 (liquidity) in
#: `engine.py`, which returns above the risk-rejection branch. Its one-entry
#: list is the only check that HAD run, not the only check that would have
#: failed, so it establishes no sole cause.
SCOPE_PRE_RISK = "pre_risk"

#: This gate was the only failed check on record — loosening it would have
#: placed the trade.
CAUSE_SOLE = "sole"
#: The record names another failed check too. Loosening this gate alone would
#: have placed NOTHING: the other one still refuses.
CAUSE_CO_BLOCKED = "co_blocked"
#: The record cannot say. Never folded into either of the others.
CAUSE_UNKNOWN = "unknown"


def cause_state(trade: dict) -> str:
    """Whether the charged gate was the ONLY thing blocking this trade.

    `RiskEngine.evaluate` has no short-circuit — its verdict is
    ``APPROVED if len(failed) == 0``, so every failed check accumulates — and
    `record_rejection` charges the whole outcome to ``gates[0]``, saying so in
    its own docstring: *"the FIRST entry is the primary gate charged with the
    outcome"*. That is a documented simplification in the WRITER, and the
    scoreboard built on it makes an undocumented claim: the nightly card reads
    the top of `gate_report` and prints *"X is the costliest gate (net +86.2R
    over 73 blocked trades)"*, one line above an Apply instruction. A trade
    that also failed CONFIDENCE is not recovered by loosening X — CONFIDENCE
    still refuses it — so the R the card invites the operator to chase is only
    the part of that total the gate SOLELY blocked.

    The list that answers it has been on every row since `record_rejection`
    was written and was read by nothing.

    THREE VALUES, and the third is why `scope` exists. ``len(gates) > 1`` is
    sound with no help: the record names another failed check, so this is
    definitely co-blocked — and the ``[:5]`` truncation can only hide a
    co-blocker, never invent one. ``len(gates) == 1`` is sound only from the
    full risk evaluation; the liquidity call site returns BEFORE the risk
    engine runs, so its one-entry list means *nothing else had been checked
    yet*. A row that does not say which reads `unknown`.

    SOLE ONLY WHEN THE RECORD DEFINITELY SAYS SO, because the two mistakes are
    not the same size — `plan_cleanup` draws the same line for the same
    reason. Reading an ambiguous row as sole over-claims recoverable R on the
    card that asks an operator to loosen a risk gate on a live account;
    reading a genuinely-sole row as unknown costs a missed optimisation.
    """
    if not isinstance(trade, dict):
        return CAUSE_UNKNOWN
    gates = trade.get("gates")
    if not isinstance(gates, list) or not gates:
        return CAUSE_UNKNOWN
    if len(gates) > 1:
        return CAUSE_CO_BLOCKED
    if str(gates[0]).strip() == UNSPECIFIED_GATE:
        return CAUSE_UNKNOWN
    return (CAUSE_SOLE if trade.get("scope") == SCOPE_ALL_CHECKS
            else CAUSE_UNKNOWN)


#: Lower end of a 95% interval, the same bar `readiness.wilson_lower_bound`
#: applies to voter agreement — "the whole interval clear of the null, not its
#: top end". Same z, deliberately, so the two readings mean the same thing.
#:
#: The ledger's gate verdicts ask for Student's t instead (`student_t=True`,
#: two-sided at `_COVERAGE`): at ten rows this z is 13% too narrow (the
#: 20 Dec 2026 `/fullscan` review, M3). The DEFAULT stays this z because two
#: other surfaces read it: `app/lib/inference.js` is the website setup
#: scoreboard's cross-runtime twin of `mean_r_interval`, and
#: `poc_retest_record.shadow_verdict` asks it for a setup's verdict. Moving
#: those to t is a change to those surfaces, made with their twin, not here.
_Z = 1.96
_COVERAGE = 0.975

#: Below this the interval is not trusted whatever it says. An R-multiple is
#: bounded at -1 and unbounded above, so the normal approximation understates
#: the upper tail on a thin sample — and worse, a DEGENERATE one reads as
#: certainty: three blocked trades that all took profit at exactly +1.8R have
#: a sample sd of 0, hence a lower bound of +1.8R, from three trades. The sd
#: is zero because the sample is tiny, not because the effect is sure.
MIN_GATE_TRADES = 10


def _mean_and_var(n: int, sum_r: float, sum_r2: float) -> tuple[float, float]:
    mean = sum_r / n
    # Sample variance from the raw accumulators. The subtraction can go
    # very slightly negative on a near-constant sample (catastrophic
    # cancellation), which is a float artefact and not a negative
    # variance, so it is clamped rather than propagated into sqrt.
    return mean, max(0.0, (sum_r2 - n * mean * mean) / (n - 1))


def _effective_n(n: int, n_eff: Optional[float]) -> Optional[float]:
    """``n_eff`` when given and readable, else ``n``; None below two."""
    if n_eff is None:
        eff = float(n)
    elif isinstance(n_eff, bool) or not isinstance(n_eff, (int, float)) \
            or not math.isfinite(n_eff):
        return None
    else:
        eff = float(n_eff)
    return eff if eff >= 2.0 else None


def mean_r_interval(n: int, sum_r: float, sum_r2: float,
                    z: float = _Z, *, n_eff: Optional[float] = None,
                    student_t: bool = False) -> Optional[tuple[float, float]]:
    """The 95% interval for a gate's MEAN R per blocked trade.

    The quantile is ``z`` unless the caller asks for ``student_t``: then it
    is Student's t at ``n_eff - 1`` degrees of freedom (`scan_stats.t_ppf`),
    which is what `gate_verdict` asks for (see `_Z` for why the default
    stays normal). The standard error is the sample sd over ``sqrt(n_eff)``.
    ``n_eff`` is the sample's effective size (`scan_stats.design_effect`:
    rows that share a 4h decision bar ride one market move) and defaults to
    ``n``, which with the default ``z`` is the interval this always drew.
    Under two effective observations there is no interval: one decision bar
    is one look at the market, however many rows it wrote.

    NOT Wilson, and the difference is the point. Wilson is the interval for a
    PROPORTION; R is a continuous, signed magnitude, and the question here is
    "how much per trade", not "how often". Scoring it as a win rate would
    answer a question nobody asked — the report's own `_identical_run` note
    calls that out in as many words: *a null from the wrong instrument is not
    evidence of no effect*. What is shared with `wilson_lower_bound` is the
    DISCIPLINE — the whole interval must clear the null, not its near end —
    and the z, so the two readings mean the same thing.

    BOTH ENDS, because both verdicts are claims. "This gate is eating edge"
    needs the lower end above zero; "this gate is saving money" needs the
    upper end below it, and the `/shadow` scoreboard was painting the second
    one green off a bare total.

    Returns ``None`` when it cannot be computed — fewer than two samples, or a
    variance that will not resolve. ``None`` is *unknown*, and callers must not
    read it as zero: a gate with no interval is a gate with no claim behind it,
    which is a different thing from one measured at break-even.
    """
    if n < 2:
        return None
    eff = _effective_n(n, n_eff)
    if eff is None:
        return None
    try:
        mean, var = _mean_and_var(n, sum_r, sum_r2)
        q = scan_stats.t_ppf(_COVERAGE, eff - 1.0) if student_t else z
        if q is None:
            return None
        margin = q * math.sqrt(var / eff)
        return round(mean - margin, 4), round(mean + margin, 4)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def mean_r_p_value(n: int, sum_r: float, sum_r2: float, *,
                   n_eff: Optional[float] = None) -> Optional[float]:
    """Two-sided p for "mean R per trade is zero": the t test that
    ``mean_r_interval(..., student_t=True)`` inverts, on the same ``n_eff``.
    None where that interval is None. A
    sample with no spread and a non-zero mean is p 0, and the trade floor in
    `gate_verdict` is what keeps three identical rows from being a finding.
    """
    if n < 2:
        return None
    eff = _effective_n(n, n_eff)
    if eff is None:
        return None
    try:
        mean, var = _mean_and_var(n, sum_r, sum_r2)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    if var <= 0.0:
        return 1.0 if mean == 0.0 else 0.0
    return scan_stats.t_two_sided_p(mean / math.sqrt(var / eff), eff - 1.0)


def gate_verdict(n: int, sum_r: float, sum_r2: float, *,
                 n_eff: Optional[float] = None,
                 fdr_pass: bool = True) -> tuple[Optional[float], Optional[float],
                                                 Optional[str]]:
    """``(lower, upper, verdict)`` for one sample of blocked-trade R.

    The interval is Student's t on ``n_eff``, the sample's effective size
    (`mean_r_interval` with ``student_t``), not the normal default. ``fdr_pass``
    is False when Benjamini-Hochberg across the caller's family of cells
    (`scan_stats.bh_reject`, at `scan_stats.FDR_Q`) did not keep this one: an
    interval that clears zero on its own is then one of many looks, and the
    verdict is ``undistinguished``.

    The branch `gate_report` scores each gate with, written once because the
    guards need to build a row that agrees with it and a hand-written copy in
    a fixture agrees with every fixture and diverges on the first edit to
    either — the second-copy shape this repo records for maps, gates and
    thresholds throughout.

    THREE VALUES FOR THE VERDICT, and `None` is not "neither": it is *no
    interval, or too thin to trust one*, and a gate carrying it has not been
    shown to eat edge OR to save money. `MIN_GATE_TRADES` is applied here
    rather than by the caller for the same reason the branch is — a floor
    remembered at each call site is a floor.
    """
    iv = mean_r_interval(n, sum_r, sum_r2, n_eff=n_eff, student_t=True)
    if iv is None:
        return None, None, None
    lo, hi = iv
    if n < MIN_GATE_TRADES:
        return lo, hi, None
    if not fdr_pass:
        return lo, hi, "undistinguished"
    if lo > 0:
        return lo, hi, "eating_edge"
    if hi < 0:
        return lo, hi, "saving"
    return lo, hi, "undistinguished"


#: A row tag: the card's first target sat past the extreme of the bars its
#: structure target reads (`ScanLevels.tp1_past_extreme`). Measured apart by
#: `ShadowBook.tag_report`; it refuses and hides nothing.
TP1_PAST_EXTREME = "tp1_past_extreme"


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def r_after_fees(trade: Mapping) -> Optional[float]:
    """A closed row's R after the fees its three legs would pay, or None.

    `trade_costs.net_r_multiple` on the row's own entry and stop: maker in
    for a limit that rested and filled later, taker in for one filled the
    moment it was recorded (it was marketable), `EXIT_LIQUIDITY` out at the
    target, `STOP_LIQUIDITY` at the stop, taker at the seven-day mark.
    Funding is not in it: the ledger reads no funding prints, and every
    report built on this says ``funding: "unpriced"`` rather than pricing it
    at zero. None when the R, the levels, the fill time or the time the row
    was made cannot be read: without both times the entry leg is unknown,
    and pricing it at the cheaper maker rate would flatter the row.
    """
    from bot.core import trade_costs as tc
    r, entry, sl = _num(trade.get("r")), _num(trade.get("entry")), _num(trade.get("sl"))
    fill, made = _num(trade.get("fill_ts")), _num(trade.get("created_ts"))
    if r is None or entry is None or sl is None or entry <= 0 or fill is None \
            or made is None:
        return None
    outcome = trade.get("outcome")
    exit_leg = (tc.EXIT_LIQUIDITY if outcome == "tp"
                else tc.STOP_LIQUIDITY if outcome == "sl" else tc.TAKER)
    return tc.net_r_multiple(r, abs(entry - sl) / entry,
                             entry_liquidity=tc.TAKER if fill == made else tc.MAKER,
                             exit_liquidity=exit_leg)


def _decision_bar_key(trade: Mapping):
    """The 4h decision bar a row was refused on. Rows whose time cannot be
    read share ONE key: an unread time is no evidence of independence."""
    bar = scan_stats.decision_bar(trade.get("created_ts"))
    return "unread" if bar is None else bar


def _judge(cells: Sequence[dict], n_eff_key: str) -> None:
    """Score a FAMILY of cells in place, each carrying ``_af``: its sample of
    ``(after-fees R, decision bar)``.

    Each cell gets its effective n (under ``n_eff_key``), a two-sided
    ``p_value``, and the verdict `gate_verdict` makes on that n with the
    Benjamini-Hochberg pass across the family. The family is the cells a
    verdict can be made for (`MIN_GATE_TRADES` and a p-value); a cell below
    the floor is not a test, so it is not counted against the others.
    """
    stats = []
    for c in cells:
        sample = c.pop("_af")
        vals = [v for v, _ in sample]
        n = len(vals)
        s1 = sum(vals)
        s2 = sum(v * v for v in vals)
        eff = scan_stats.design_effect(vals, [b for _, b in sample])["n_eff"]
        pv = mean_r_p_value(n, s1, s2, n_eff=eff)
        stats.append((n, s1, s2, eff, pv))
        c[n_eff_key] = round(eff, 2)
        c["p_value"] = None if pv is None else round(pv, 6)
        c["fdr_q"] = scan_stats.FDR_Q
    tested = [pv if n >= MIN_GATE_TRADES else None for n, _, _, _, pv in stats]
    kept = scan_stats.bh_reject(tested, q=scan_stats.FDR_Q)
    for c, (n, s1, s2, eff, _), t, k in zip(cells, stats, tested, kept):
        c["lower_r"], c["upper_r"], c["verdict"] = gate_verdict(
            n, s1, s2, n_eff=eff, fdr_pass=k or t is None)


class ShadowBook:
    """Persistent counterfactual ledger of gate-rejected trades."""

    def __init__(self, state_file: Optional[str] = None) -> None:
        self.state_file = state_file or DEFAULT_STATE_FILE
        self._trades: list[dict] = []
        self._loaded = False

    # ── persistence ───────────────────────────────────────────────
    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            with open(self.state_file, encoding="utf-8") as f:
                self._trades = list(json.load(f).get("trades", []))
        except FileNotFoundError:
            pass
        except Exception as exc:  # corrupt state must never break anything
            logger.warning("shadow_book.json unreadable (%s) — starting fresh", exc)

    def _save(self) -> None:
        try:
            live = [t for t in self._trades if t["status"] in ("pending", "open")]
            done = [t for t in self._trades if t["status"] not in ("pending", "open")]
            self._trades = done[-_MAX_CLOSED:] + live[-_MAX_LIVE:]
            atomic_write_json(self.state_file, {"trades": self._trades},
                              indent=None)
        except Exception as exc:
            logger.debug("shadow book save failed: %s", exc)

    # ── recording ─────────────────────────────────────────────────
    def record_rejection(self, idea, gates, reason: str,
                         ref_price: float = 0.0,
                         now_ts: Optional[float] = None,
                         regime: str = "",
                         scope: str = "",
                         source: str = "",
                         tags: Sequence[str] = ()) -> Optional[dict]:
        """Enter a rejected idea into the ledger. Never raises.

        ``gates`` is the risk check's failed-gate list; the FIRST entry is
        the primary gate charged with the outcome, and the WHOLE list decides
        whether that charge is recoverable — see `cause_state`. ``regime``
        tags the market regime at rejection time so the scoreboard can answer
        "does this gate earn in THIS regime?" — the raw material for
        regime-conditional gating. Degenerate ideas (missing/inverted
        levels) are skipped — nothing to simulate.

        ``scope`` is the caller saying WHICH CHECK SET it ran, and it has no
        default that means "all of them": a caller that does not say leaves
        every row it writes unclassifiable, which is the honest answer and
        never the flattering one.

        ``source`` names who wrote a row that is NOT a gate's rejection
        (Deep Scan's own ledger writes ``"deepscan"``). A gate-rejected row
        carries no ``source`` key, as it never did.

        ``tags`` mark a row to be measured apart (`tag_report`), such as
        `TP1_PAST_EXTREME`. An untagged row carries no ``tags`` key.
        """
        try:
            self._load()
            entry = float(getattr(idea, "entry_price", 0) or 0)
            sl = float(getattr(idea, "stop_loss", 0) or 0)
            tp = float(getattr(idea, "take_profit", 0) or 0)
            direction = getattr(getattr(idea, "direction", None), "value",
                                str(getattr(idea, "direction", "")))
            if entry <= 0 or sl <= 0 or tp <= 0:
                return None
            is_long = direction == "LONG"
            if is_long and not (sl < entry < tp):
                return None
            if (not is_long) and not (tp < entry < sl):
                return None
            gate_list = ([str(g) for g in (gates or [])][:5]
                         or [UNSPECIFIED_GATE])
            now = float(now_ts if now_ts is not None else time.time())
            trade = {
                "id": f"SB-{uuid.uuid4().hex[:8]}",
                "idea_id": str(getattr(idea, "id", "")),
                "symbol": str(getattr(idea, "asset", "")),
                "direction": direction,
                "entry": entry, "sl": sl, "tp": tp,
                "gate": gate_list[0], "gates": gate_list,
                "scope": str(scope or ""),
                "reason": str(reason or "")[:160],
                "regime": str(regime or "").strip().upper()[:24],
                "strategy_type": str(getattr(idea, "strategy_type", "") or ""),
                "created_ts": now,
                "status": "pending",   # fills only if price touches entry
                "fill_ts": None, "exit_ts": None,
                "exit_price": None, "outcome": None, "r": None,
            }
            if source:
                trade["source"] = str(source)[:24]
            if tags:
                trade["tags"] = [str(t)[:32] for t in tags][:4]
            if _scan_cfg().limit_expiry_bar_tied is True:
                from bot.core.bar_expiry import BAR_TIED, bar_tied_expiry_ts
                trade["expires_ts"] = bar_tied_expiry_ts(now)
                trade["expiry_basis"] = BAR_TIED
            # Marketable at record time (entry at/through the current price)
            # fills immediately — mirrors a market/instantly-fillable limit.
            if ref_price > 0:
                if (is_long and ref_price <= entry) or \
                        ((not is_long) and ref_price >= entry):
                    trade["status"] = "open"
                    trade["fill_ts"] = now
            self._trades.append(trade)
            self._save()
            return trade
        except Exception as exc:  # noqa: BLE001
            logger.debug("shadow book record failed: %s", exc)
            return None

    def has_live_row(self, symbol: str, direction: str) -> bool:
        """Is a row for this symbol and side still pending or open? What a
        recorder asks so one standing signal is one row, not one a sweep."""
        self._load()
        return any(t.get("status") in ("pending", "open")
                   and t.get("symbol") == symbol and t.get("direction") == direction
                   for t in self._trades)

    # ── tick update ───────────────────────────────────────────────
    def update(self, tickers: dict, now_ts: Optional[float] = None) -> int:
        """Advance the ledger one tick using a {symbol: ticker} map (the
        scanner's futures map — keys in ccxt form). Returns the number of
        state changes. Never raises."""
        try:
            self._load()
            now = float(now_ts if now_ts is not None else time.time())
            # Index last prices by base for tolerant symbol matching.
            last_by_base: dict[str, float] = {}
            for sym, t in (tickers or {}).items():
                try:
                    px = float((t or {}).get("last") or 0)
                    if px > 0:
                        last_by_base[_base(sym)] = px
                except Exception:
                    continue
            changed = 0
            for tr in self._trades:
                if tr["status"] not in ("pending", "open"):
                    continue
                last = last_by_base.get(_base(tr["symbol"]))
                is_long = tr["direction"] == "LONG"
                if tr["status"] == "pending":
                    if now > fill_deadline(tr):
                        tr["status"] = "never_filled"
                        tr["exit_ts"] = now
                        changed += 1
                        continue
                    if last is None:
                        continue
                    if (is_long and last <= tr["entry"]) or \
                            ((not is_long) and last >= tr["entry"]):
                        tr["status"] = "open"
                        tr["fill_ts"] = now
                        changed += 1
                    continue
                # open
                risk = abs(tr["entry"] - tr["sl"])
                if risk <= 0:
                    tr["status"] = "closed"
                    tr["outcome"] = "void"
                    tr["r"] = 0.0
                    tr["exit_ts"] = now
                    changed += 1
                    continue
                if last is not None:
                    hit_sl = last <= tr["sl"] if is_long else last >= tr["sl"]
                    hit_tp = last >= tr["tp"] if is_long else last <= tr["tp"]
                    if hit_sl:      # pessimistic: stop checked first
                        tr.update(status="closed", outcome="sl",
                                  exit_price=tr["sl"], exit_ts=now, r=-1.0)
                        changed += 1
                        continue
                    if hit_tp:
                        r = abs(tr["tp"] - tr["entry"]) / risk
                        tr.update(status="closed", outcome="tp",
                                  exit_price=tr["tp"], exit_ts=now,
                                  r=round(r, 3))
                        changed += 1
                        continue
                if now - (tr["fill_ts"] or tr["created_ts"]) > TRADE_HORIZON_SEC:
                    px = last if last is not None else tr["entry"]
                    signed = (px - tr["entry"]) if is_long else (tr["entry"] - px)
                    tr.update(status="closed", outcome="expired",
                              exit_price=px, exit_ts=now,
                              r=round(signed / risk, 3))
                    changed += 1
            if changed:
                self._save()
            return changed
        except Exception as exc:  # noqa: BLE001
            logger.debug("shadow book update failed: %s", exc)
            return 0

    # ── reporting ─────────────────────────────────────────────────
    def gate_report(self) -> dict:
        """Per-gate scoreboard over CLOSED shadow trades.

        net_r POSITIVE = the gate blocked profitable trades (it is eating
        edge); NEGATIVE = the gate saved money. never_filled excluded.

        `net_r` IS A TOTAL, AND A TOTAL IS NOT AN EFFECT. The nightly card
        read the top of this sort and printed it as "the costliest gate" off
        `net_r > 0.5`, so a live card said `MTF_ALIGNMENT … net +4.1R over 97
        blocked trades` — which is **+0.042R per trade**, a bar cleared by
        noise, on the scoreboard that decides which risk gate to loosen. Same
        defect `voter_weights` had ("62% of 34" is 21 of 34, a coin flip) in a
        second module. `sum_r2` rides along so `mean_r_interval` can put an
        interval on the per-trade figure.

        AND A TOTAL OVER AN ATTRIBUTION IS NOT A MEASUREMENT OF THE GATE.
        Every row is charged to ``gates[0]`` and the risk engine fails no
        check early, so a trade that tripped three gates pays all of its R to
        whichever of them `evaluate` happens to reach first — source-line
        order, which is no judgement about which gate mattered. Two readings
        come off that, and only one of them can be acted on:

        * ``n`` / ``net_r`` / ``avg_r`` / ``wins`` / ``losses`` are the
          CHARGED partition. They sum across gates to the book's own total,
          which is why they are kept, and they answer "what was booked to
          this gate", not "what did this gate block".
        * ``sole_n`` / ``sole_net_r`` / ``sole_avg_r`` are the subset the
          record shows this gate blocked ALONE — the only trades loosening it
          would have placed. ``co_n`` / ``co_net_r`` are the ones another
          gate refused as well, and ``unknown_n`` / ``unknown_net_r`` the ones
          the record cannot classify. The three counts partition ``n``.

        THE VERDICT IS MADE AFTER FEES, on an effective n, under FDR (the
        20 Dec 2026 `/fullscan` math review, M2 and M3). The sample judged is
        the sole subset's `r_after_fees` (``sole_net_r_after_fees`` /
        ``sole_avg_r_after_fees``, ``r_basis: "after_fees"``; funding is
        ``"unpriced"``): a refused trade that won before fees and lost after
        them cost the gate nothing. Its interval is t on ``sole_n_eff``, the
        rows' effective number once rows refused on one 4h decision bar are
        counted as the correlated looks they are, and a gate is flagged only
        where Benjamini-Hochberg at ``fdr_q`` keeps its ``p_value`` across
        every gate with enough rows to be tested. The gross ``sole_*`` and
        charged figures are unchanged.

        THERE IS ONE VERDICT AND IT IS THE SOLE SUBSET'S, under the names
        every reader already uses (``verdict``, ``lower_r``, ``upper_r``), so
        the card, `/shadow` and the dashboard panel inherit the reading at the
        boundary rather than each remembering to ask for it. A verdict is a
        claim that invites action, and no action follows from "trades where
        this gate happened to be evaluated first" — so the charged set gets
        figures and no verdict, and the interval describes ``sole_*``.

        The sole subset needs no re-ranking to be fair: a sole-cause row has
        exactly one gate on it, so that gate IS the charged one. Evaluation
        order cannot move a trade into or out of any gate's sole subset, and
        a gate that solely blocked nothing has no recoverable R to claim.
        """
        self._load()
        out: dict[str, dict] = {}
        for tr in self._trades:
            if tr.get("status") != "closed" or tr.get("r") is None:
                continue
            g = out.setdefault(gate_category(tr.get("gate")), {
                "n": 0, "wins": 0, "losses": 0, "net_r": 0.0, "sum_r2": 0.0,
                "sole_n": 0, "sole_net_r": 0.0, "_af": [],
                "co_n": 0, "co_net_r": 0.0,
                "unknown_n": 0, "unknown_net_r": 0.0})
            r = float(tr["r"])
            g["n"] += 1
            g["net_r"] = round(g["net_r"] + r, 3)
            g["sum_r2"] = round(g["sum_r2"] + r * r, 6)
            if r > 0:
                g["wins"] += 1
            elif r < 0:
                g["losses"] += 1
            cause = cause_state(tr)
            if cause == CAUSE_SOLE:
                g["sole_n"] += 1
                g["sole_net_r"] = round(g["sole_net_r"] + r, 3)
                net = r_after_fees(tr)
                if net is not None:
                    g["_af"].append((net, _decision_bar_key(tr)))
            elif cause == CAUSE_CO_BLOCKED:
                g["co_n"] += 1
                g["co_net_r"] = round(g["co_net_r"] + r, 3)
            else:
                g["unknown_n"] += 1
                g["unknown_net_r"] = round(g["unknown_net_r"] + r, 3)
        for g in out.values():
            g["avg_r"] = round(g["net_r"] / g["n"], 3) if g["n"] else 0.0
            # `None`, not 0.0, and the asymmetry with `avg_r` above is
            # deliberate: a bucket only exists because a row landed in it, so
            # `n` is never 0 there, while `sole_n` is 0 for every gate whose
            # rows were all co-blocked or all unclassifiable. A mean over no
            # samples is not a break-even.
            g["sole_avg_r"] = (round(g["sole_net_r"] / g["sole_n"], 3)
                               if g["sole_n"] else None)
            af = [v for v, _ in g["_af"]]
            # Fewer after-fees rows than sole rows is a partial sample, said.
            g["sole_n_after_fees"] = len(af)
            g["sole_net_r_after_fees"] = round(sum(af), 4) if af else None
            g["sole_avg_r_after_fees"] = round(sum(af) / len(af), 4) if af else None
            g["r_basis"] = "after_fees"
            g["funding"] = "unpriced"
        # The one thing a reader has to be able to check without doing the
        # arithmetic: is this gate's verdict established, or is it the top of
        # a sort? Carried on the row so the nightly card, the /shadow
        # scoreboard and the LLM's evidence blob cannot answer it differently.
        # Three values, not two — `None` is "no interval", and a gate with no
        # interval has not been shown to do either thing.
        _judge(list(out.values()), "sole_n_eff")
        # Ranked by the RECOVERABLE total, because "costliest" is a claim
        # about what loosening a gate would buy back. A gate with no
        # sole-cause rows scores 0 there and falls to its charged total, which
        # is the order this sort has always had — so a ledger that predates
        # the scope field degrades to the old ranking rather than to nothing.
        return dict(sorted(out.items(),
                           key=lambda kv: (kv[1]["sole_net_r"],
                                           kv[1]["net_r"]),
                           reverse=True))

    def gate_regime_report(self) -> dict:
        """Per-(gate, regime) scoreboard over CLOSED shadow trades — the raw
        material for regime-conditional gating. Same sign convention as
        gate_report(): net_r > 0 means the gate blocked winners IN THAT
        REGIME. Trades recorded before regime tagging land in UNKNOWN.

        ``n`` / ``net_r`` are the charged figures they always were. Each cell
        also carries the verdict `gate_report` makes, on the cell's sole
        subset after fees (``sole_n``, ``sole_n_eff``, ``p_value``,
        ``lower_r``, ``upper_r``, ``verdict``), with Benjamini-Hochberg at
        ``fdr_q`` across EVERY gate x regime cell: splitting a gate by regime
        multiplies the looks, and the flags are held to the family."""
        self._load()
        out: dict[str, dict[str, dict]] = {}
        for tr in self._trades:
            if tr["status"] != "closed" or tr.get("r") is None:
                continue
            reg = str(tr.get("regime") or "") or "UNKNOWN"
            g = out.setdefault(gate_category(tr["gate"]), {}).setdefault(
                reg, {"n": 0, "net_r": 0.0, "sole_n": 0, "_af": []})
            g["n"] += 1
            g["net_r"] = round(g["net_r"] + float(tr["r"]), 3)
            if cause_state(tr) == CAUSE_SOLE:
                g["sole_n"] += 1
                net = r_after_fees(tr)
                if net is not None:
                    g["_af"].append((net, _decision_bar_key(tr)))
        _judge([c for cells in out.values() for c in cells.values()], "sole_n_eff")
        return out

    def gate_fill_report(self) -> dict:
        """How often each gate's refused limits filled, in the live ledger.

        ``{gate: {filled, never_filled, pending, fill_rate, fill_model}}``,
        counting a row under EVERY gate it names (a fill is the order's, not
        an attribution's), as the scan replay's ``by_gate`` does. ``filled``
        is open or closed rows. ``fill_rate`` is filled over decided rows and
        None while none is decided: a pending limit is not an unfilled one.
        ``fill_model`` says the ledger fills on a ticker TOUCH; the scan
        replay is where `limit_shadow.REALISTIC` fills are measured.
        """
        self._load()
        out: dict[str, dict] = {}
        for tr in self._trades:
            status = tr.get("status")
            for g in dict.fromkeys(gate_category(x) for x in (tr.get("gates") or [tr.get("gate")])):
                cell = out.setdefault(g, {"filled": 0, "never_filled": 0, "pending": 0})
                if status in ("open", "closed"):
                    cell["filled"] += 1
                elif status == "never_filled":
                    cell["never_filled"] += 1
                elif status == "pending":
                    cell["pending"] += 1
        for cell in out.values():
            decided = cell["filled"] + cell["never_filled"]
            cell["fill_rate"] = (cell["filled"] / decided) if decided else None
            cell["fill_model"] = "touch"
        return dict(sorted(out.items()))

    def tag_report(self) -> dict:
        """Closed rows measured by tag: ``{TP1_PAST_EXTREME: {...}, "untagged": {...}}``.

        Each is ``{closed, avg_r, avg_r_after_fees}``; an average over no
        closed row is None, not 0. A row with several tags is in each.
        """
        self._load()
        groups: dict[str, list[dict]] = {TP1_PAST_EXTREME: [], "untagged": []}
        for tr in self._trades:
            if tr.get("status") != "closed" or _num(tr.get("r")) is None:
                continue
            for t in (tr.get("tags") or ["untagged"]):
                groups.setdefault(str(t), []).append(tr)
        out: dict[str, dict] = {}
        for tag, rows in groups.items():
            rs = [float(t["r"]) for t in rows]
            nets = [v for v in (r_after_fees(t) for t in rows) if v is not None]
            out[tag] = {
                "closed": len(rows),
                "avg_r": round(sum(rs) / len(rs), 4) if rs else None,
                # Over every closed row, or not printed: a partial mean is not the mean.
                "avg_r_after_fees": (round(sum(nets) / len(nets), 4)
                                     if nets and len(nets) == len(rows) else None),
                "funding": "unpriced",
            }
        return out

    def counts(self) -> dict:
        self._load()
        c: dict[str, int] = {}
        for tr in self._trades:
            c[tr["status"]] = c.get(tr["status"], 0) + 1
        return c

    def render_report(self) -> str:
        """Telegram-ready gate scoreboard."""
        rep = self.gate_report()
        c = self.counts()
        lines = ["<b>Shadow book — what the gates cost</b>",
                 "─" * 16,
                 f"Tracked: {c.get('pending', 0)} pending · "
                 f"{c.get('open', 0)} open · {c.get('closed', 0)} closed · "
                 f"{c.get('never_filled', 0)} never filled", ""]
        if not rep:
            lines.append("No closed shadow trades yet — the ledger fills "
                         "as gates reject ideas.")
            return "\n".join(lines)
        lines.append("net R > 0 = the gate is BLOCKING winners. Figures are "
                     "the trades each gate blocked ALONE — the only ones "
                     "loosening it would have placed. A colour is judged "
                     "after fees (funding unpriced), counting rows refused "
                     "on one 4h bar as one look, and held to a "
                     f"{scan_stats.FDR_Q:.0%} false discovery rate across the "
                     "gates (⬜ = not distinguishable from noise):")
        by_regime = self.gate_regime_report()
        for gate, g in list(rep.items())[:12]:
            # COLOUR IS A CLAIM, and this one used to be made off a bare total:
            # `net_r > 0.5` painted a gate red on +0.6R over 200 blocked trades
            # (+0.003R each) exactly as it did on +0.6R over 2. The verdict is
            # the interval's now, and a gate with no interval gets the muted
            # icon rather than borrowing either colour.
            icon = {"eating_edge": "\U0001f7e5",
                    "saving": "\U0001f7e9"}.get(g.get("verdict") or "", "⬜")
            # THE FIGURES BESIDE THE ICON ARE THE SET THE ICON JUDGED. The
            # verdict is the sole-cause subset's, and printing the CHARGED
            # total next to it would put a colour earned on 41 trades against
            # a number covering 73 — the mismatch this card was already once
            # cured of one quantity over.
            sole_n = g.get("sole_n") or 0
            if sole_n:
                row = (f"{icon} <code>{gate[:32]}</code> — blocked alone "
                       f"{sole_n}tr · net {g['sole_net_r']:+.1f}R · "
                       f"avg {g['sole_avg_r']:+.2f}R")
                # The icon judged this figure: R after fees, on effective n.
                af = g.get("sole_avg_r_after_fees")
                if af is not None:
                    row += f" · after fees {af:+.2f}R"
                if g.get("verdict") is None:
                    if sole_n < MIN_GATE_TRADES:
                        row += (f" · <i>too few to bound "
                                f"(&lt;{MIN_GATE_TRADES}tr)</i>")
                    else:
                        row += (" · <i>too few separate 4h decision bars "
                                "to bound</i>")
            else:
                # Not "0R". No trade on record was blocked by this gate
                # alone, so there is no per-trade figure to print and no
                # recoverable total to claim.
                row = (f"{icon} <code>{gate[:32]}</code> — "
                       f"<i>no trade on record was blocked by this gate "
                       f"alone</i>")
            lines.append(row)
            # The charged total, kept and NAMED rather than dropped: it is a
            # real partition of the book and it is what every earlier version
            # of this card printed. The second line appears only when it says
            # something the first does not.
            co_n, unk_n = g.get("co_n") or 0, g.get("unknown_n") or 0
            if co_n or unk_n:
                why = []
                if co_n:
                    why.append(f"{co_n} also failed another gate")
                if unk_n:
                    why.append(f"{unk_n} the record cannot classify")
                lines.append(f"   └ charged {g['n']}tr net "
                             f"{g['net_r']:+.1f}R — " + ", ".join(why))
            # Regime split: shown only when the gate's verdict actually
            # DIFFERS by regime — the case regime-conditional gating exists
            # for. A gate that's uniformly good/bad stays a single line.
            regs = by_regime.get(gate) or {}
            known = {k: v for k, v in regs.items() if k != "UNKNOWN"}
            if len(known) >= 2:
                nets = [v["net_r"] for v in known.values()]
                if max(nets) > 0 > min(nets):
                    split = " · ".join(
                        f"{reg[:10]} {v['net_r']:+.1f}R({v['n']})"
                        for reg, v in sorted(known.items(),
                                             key=lambda kv: -kv[1]["net_r"]))
                    lines.append(f"   └ by regime: {split}")
        # How often each listed gate's refused limits filled (M1): the ledger
        # fills on a ticker touch, and says so. A gate with no decided limit
        # yet prints no rate rather than 0%.
        fills = self.gate_fill_report()
        rates = []
        for gate in list(rep)[:12]:
            f = fills.get(gate) or {}
            decided = (f.get("filled") or 0) + (f.get("never_filled") or 0)
            if f.get("fill_rate") is not None:
                rates.append(f"{gate[:16]} {f['fill_rate']:.0%} of {decided}")
        if rates:
            lines.append("")
            lines.append("<i>Filled (ticker touch), of the limits decided: "
                         + " · ".join(rates) + "</i>")
        return "\n".join(lines)


# Shared singleton (same pattern as CROSS_VENUE): the engine records into
# it, the scanner ticks it with the cycle's ticker map.
SHADOW_BOOK = ShadowBook()
