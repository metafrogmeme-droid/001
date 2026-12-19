"""Re-baseline a practice book: the way out of a paper drawdown lock.

The owner's report of 19 December 2026, from production: a practice book
with a $9,342.59 balance, a $10,777.40 ``peak_equity`` and no open position.
13.3% under the peak against a 10% cap, so every practice confirm tripped
the practice breaker (``risk_state_<uid>_practice.json``,
``circuit_trip_cause: "drawdown"``) before anything was opened, and nothing
the person could do would ever close it: the peak only rises, the role that
self-admits does not hold ``reset``, and ``reset_circuit_breaker`` re-seeds
the LIVE peak and the person-level peak but not the paper book's own, so an
operator's ``/reset`` re-tripped on the next confirm too.

``rebaseline`` is the one action, behind ``/paper_reset`` in Telegram and
the website's gateway route. What it does, and what it never does:

* **Flat only.** With no open position the equity is the balance, so moving
  the mark there is a measurement. With one open, nothing changes and the
  answer says how many are open.
* **The caller's own practice book only.** The book is
  ``engine.user_portfolios.get(user_id)`` and the breaker is
  ``engine.practice_risk_for(user_id)``: the practice engine, under its own
  key (``practice:<uid>``) and its own state file. The shared engine, a
  per-user LIVE engine, the live equity peak and every other person's book
  are never read or written here. ``""`` and ``"auto"`` name no person and
  have no book.
* **A drawdown trip only.** ``RiskEngine.clear_drawdown_trip`` closes a
  breaker open for ``drawdown`` and leaves every other cause standing: the
  operator's kill switch reaches every per-user engine, and a member's own
  reset must not lift it.
* **Balance and history kept.** It is a re-baseline of the high-water mark,
  not a refill: the losses stay on the record.

Three values, not two: a book or a breaker that could not be read is said as
that, never as flat, never as clear.
"""
from __future__ import annotations

import html
from dataclasses import asdict, dataclass
from typing import Any, Optional

from bot.utils.logger import audit, risk_log

COMMAND = "/paper_reset"

REBASELINED = "rebaselined"
NOT_FLAT = "not_flat"
UNREADABLE = "unreadable"
NO_BOOK = "no_book"

#: `RiskEngine.clear_drawdown_trip`'s answers, plus the one for an engine
#: that could not be reached or raised.
BREAKER_CLEARED = "cleared"
BREAKER_NOT_TRIPPED = "not_tripped"
BREAKER_UNREAD = "unread"


@dataclass(frozen=True)
class PaperBookRisk:
    """What the practice book's own drawdown gate reads now.

    ``readable`` False means nothing else here is a measurement. A figure
    that could not be read is None, never 0."""
    readable: bool
    open_positions: Optional[int] = None
    resting_limits: Optional[int] = None
    balance_usd: Optional[float] = None
    peak_equity_usd: Optional[float] = None
    drawdown_pct: Optional[float] = None
    limit_pct: Optional[float] = None
    breaker_active: Optional[bool] = None
    breaker_cause: str = ""
    error: str = ""

    @property
    def book_is_flat(self) -> Optional[bool]:
        return None if self.open_positions is None else self.open_positions == 0

    @property
    def drawdown_locked(self) -> Optional[bool]:
        """Whether the drawdown gate refuses, or would refuse, the next
        practice confirm: the breaker is open for drawdown, or the measured
        drawdown is at the cap. None when neither could be read."""
        if self.breaker_active is True and self.breaker_cause == "drawdown":
            return True
        if self.drawdown_pct is not None and self.limit_pct is not None:
            return self.drawdown_pct >= self.limit_pct
        return None if self.breaker_active is None else False

    def book_payload(self) -> dict:
        out = asdict(self)
        out["flat"] = self.book_is_flat
        out["drawdown_locked"] = self.drawdown_locked
        out["can_rebaseline"] = self.readable and self.book_is_flat is True
        return out


@dataclass(frozen=True)
class PracticeReset:
    """What one ``rebaseline`` did. ``status`` is REBASELINED only when the
    book's mark moved; every other status changed nothing on the book."""
    status: str
    open_positions: Optional[int] = None
    balance_usd: Optional[float] = None
    peak_before_usd: Optional[float] = None
    peak_after_usd: Optional[float] = None
    breaker: str = BREAKER_UNREAD
    person_peak: str = ""
    error: str = ""

    @property
    def rebaselined(self) -> bool:
        return self.status == REBASELINED

    def reset_payload(self) -> dict:
        out = asdict(self)
        out["ok"] = self.rebaselined
        return out


def _is_person(user_id: Any) -> bool:
    return isinstance(user_id, str) and user_id not in ("", "auto")


def _practice_engine(engine: Any, user_id: str) -> Any:
    """The caller's PRACTICE risk engine, or None when what came back is the
    shared engine or nothing: a re-baseline must never reach a breaker that
    is not this person's practice one."""
    risk = engine.practice_risk_for(user_id)
    if risk is None or risk is getattr(engine, "risk", None):
        return None
    return risk


def read(engine: Any, user_id: Any) -> PaperBookRisk:
    """The caller's practice book as its drawdown gate reads it. Reads only."""
    if not _is_person(user_id):
        return PaperBookRisk(readable=False, error=NO_BOOK)
    try:
        book = engine.user_portfolios.get(user_id)
        state = book.snapshot()
        open_count = len(book.open_positions)
        resting = len(book.pending_limits)
        peak = float(book._peak_equity)
    except Exception as exc:
        return PaperBookRisk(readable=False, error=type(exc).__name__)
    active: Optional[bool] = None
    cause = ""
    drawdown: Optional[float] = None
    limit: Optional[float] = None
    try:
        risk = _practice_engine(engine, user_id)
        if risk is not None:
            active = risk.circuit_breaker_active is True
            cause = str(risk.circuit_trip_cause or "") if active else ""
            status = risk.drawdown_status()
            if isinstance(status, dict):
                # The figure the gate enforces: the book's own drawdown, or
                # the person-level one when that is deeper.
                drawdown = _number(status.get("drawdown_pct"))
                limit = _number(status.get("effective_limit_pct"))
    except Exception as exc:
        return PaperBookRisk(
            readable=True, open_positions=open_count, resting_limits=resting,
            balance_usd=float(state.balance_usd), peak_equity_usd=peak,
            error=type(exc).__name__)
    return PaperBookRisk(
        readable=True, open_positions=open_count, resting_limits=resting,
        balance_usd=float(state.balance_usd), peak_equity_usd=peak,
        drawdown_pct=drawdown, limit_pct=limit,
        breaker_active=active, breaker_cause=cause)


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value == value else None


def rebaseline(engine: Any, user_id: Any) -> PracticeReset:
    """Re-baseline ``user_id``'s own practice book if it is flat.

    The book's mark moves first, under the book's own lock, and refuses
    there when a position is open (a fill that landed since the caller
    looked is seen). Only after the mark moved is the practice breaker asked
    to close a drawdown trip.
    """
    if not _is_person(user_id):
        return PracticeReset(status=NO_BOOK)
    try:
        book = engine.user_portfolios.get(user_id)
        open_count = len(book.open_positions)
        moved = book.rebaseline_peak_when_flat()
        balance = float(book.balance)
    except Exception as exc:
        _audit(user_id, UNREADABLE, {"error": type(exc).__name__})
        return PracticeReset(status=UNREADABLE, error=type(exc).__name__)
    if moved is None:
        open_now = max(open_count, 1)
        _audit(user_id, NOT_FLAT, {"open_positions": open_now})
        return PracticeReset(status=NOT_FLAT, open_positions=open_now, balance_usd=balance)
    before, after = moved
    breaker, person_peak, error = BREAKER_UNREAD, "", ""
    try:
        risk = _practice_engine(engine, user_id)
        if risk is not None:
            breaker = str(risk.clear_drawdown_trip())
            clear = getattr(risk, "_person_peak_reseed", "")
            person_peak = clear if isinstance(clear, str) else ""
    except Exception as exc:
        error = type(exc).__name__
    result = PracticeReset(
        status=REBASELINED, open_positions=0, balance_usd=balance,
        peak_before_usd=float(before), peak_after_usd=float(after),
        breaker=breaker, person_peak=person_peak, error=error)
    _audit(user_id, REBASELINED, {
        "peak_before": result.peak_before_usd, "peak_after": result.peak_after_usd,
        "breaker": breaker, "person_peak": person_peak, "error": error})
    return result


def _audit(user_id: Any, outcome: str, data: dict) -> None:
    audit(risk_log, f"Practice book re-baseline for {user_id}: {outcome}",
          action="practice_rebaseline", result=outcome.upper(),
          data={"user": str(user_id), **data})


# ── the words ───────────────────────────────────────────────────────────────

def _usd(value: Optional[float]) -> str:
    return "not read" if value is None else f"${value:,.2f}"


def _breaker_line(breaker: str) -> str:
    if breaker == BREAKER_CLEARED:
        return "The paper drawdown lock is cleared."
    if breaker == BREAKER_NOT_TRIPPED:
        return "No paper breaker was open."
    if breaker.startswith("kept:"):
        cause = html.escape(breaker.split(":", 1)[1] or "circuit")
        return (f"Your paper breaker is still on for <code>{cause}</code>, which this "
                "reset does not clear.")
    return ("Your paper breaker could not be read, so whether it is clear is not "
            "known. Try a paper trade; if it is refused, run this again.")


def card_text(result: PracticeReset) -> str:
    """The Telegram card for one ``rebaseline``, as HTML."""
    if result.status == NO_BOOK:
        return "⚠️ There is no paper book to reset for this caller."
    if result.status == UNREADABLE:
        return ("⚠️ <b>Your paper book could not be read</b> "
                f"({html.escape(result.error or 'unknown')}), so nothing was changed.")
    if result.status == NOT_FLAT:
        n = result.open_positions
        return ("⏸ <b>Paper book not re-baselined.</b> It has "
                f"{n} open position{'s' if n != 1 else ''}, and this works only on a "
                "flat book. Close them on <code>/positions</code>, then run "
                f"<code>{COMMAND}</code> again. Nothing was changed.")
    lines = [
        "🟢 <b>Paper book re-baselined.</b>",
        f"Drawdown mark: <code>{_usd(result.peak_before_usd)}</code> → "
        f"<code>{_usd(result.peak_after_usd)}</code> (your paper balance; the book is flat).",
        _breaker_line(result.breaker),
    ]
    if result.person_peak.startswith("unreadable"):
        lines.append("⚠️ Your account-wide paper peak could not be re-measured, so the "
                     "lock can come back on the next trade. Run this again if it does.")
    lines.append("<i>Your paper book only: the balance and trade history are kept, and "
                 "nothing live and nobody else's book is touched.</i>")
    return "\n".join(lines)


def lock_hint(engine: Any, user_id: Any) -> str:
    """A line for a refused PRACTICE confirm, or ``""``.

    Only when the practice book's drawdown gate is what refuses and the book
    is flat: that is the one state ``/paper_reset`` gets a person out of.
    Anything unread says nothing, so the hint is never a guess.
    """
    try:
        seen = read(engine, user_id)
    except Exception:
        return ""
    if not seen.readable or seen.book_is_flat is not True or seen.drawdown_locked is not True:
        return ""
    return (f"\n\n💡 Your paper book is flat and locked on drawdown from an old "
            f"high. {COMMAND} re-baselines it to your current paper balance "
            "(your paper book only).")
