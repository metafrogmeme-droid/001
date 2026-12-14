"""
RUNECLAW -- Website sync module.
Pushes portfolio state and trade events to the website API
so the dashboard shows real, live data.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time as _t
import uuid
import urllib.parse
import urllib.request
import urllib.error
from dataclasses import dataclass
from typing import Optional

from bot.core.signal_confidence import displayed_confidence
from bot.core.trade_costs import net_reward_risk, rr_fields
from bot.utils.models import REGIME_UNMEASURED, SOURCE_UNSTATED
from bot.utils.site_url import site_url

log = logging.getLogger(__name__)

WEBSITE_URL = site_url()
SYNC_SECRET = os.getenv("BOT_SYNC_SECRET", "")

if not SYNC_SECRET:
    log.warning("BOT_SYNC_SECRET not set — website sync will be rejected by the server.")


def _attr(obj, key, default=None):
    """Safely get attribute from Pydantic model or dict."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    val = getattr(obj, key, default)
    return val if val is not None else default


def _recorded_label(value: object, absent: str = "") -> Optional[str]:
    """A setup-cell word the idea stored, or None when it did not.

    A missing signal_type, timeframe or source is not a bucket. Stringifying
    a number, or writing ``unknown`` because the attribute was absent, would
    publish a group the row never named. ``absent`` is the field's own
    absence word, when it has one: ``TradeIdea.source`` defaults to
    ``SOURCE_UNSTATED``, which is what a forgotten argument writes, and it
    was published as a source for every engine signal. It is checked as
    written, so a different word is never folded into it.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or (absent and text == absent):
        return None
    return text


def _book_of(obj) -> Optional[str]:
    """Which book a trade row is on: ``"paper"``, ``"live"``, or None.

    Three values. ``TradeExecution.is_paper`` is a bool on every paper fill
    and the live executor's rows say ``False`` for themselves; a row that
    carries no bool (an older record, a stand-in that forgot the field) names
    no book, and the website stores NULL and the share card claims neither.
    A guess here would print PAPER on a real-money card or LIVE on a practice
    one, which is the one thing the chip exists to never do.
    """
    flag = _attr(obj, "is_paper", None)
    if flag is True:
        return "paper"
    if flag is False:
        return "live"
    return None


def _opt_num(obj, key):
    """The number, or ``None`` when nobody could read one.

    `float(_attr(t, "pnl", 0))` was the wire between an honest producer and an
    honest reader, and it broke both. `LivePosition.pnl_usd` is
    `Optional[float]` and live_executor writes `None` on purpose -- "unreadable"
    is a state that path goes out of its way to preserve -- while the website's
    `winStats` counts unpriced closes as a fourth outcome and reports
    `rate: null` rather than scoring them. Between the two, `_attr(..., 0)`
    turned every one of them into a measured $0.00 break-even, and the column
    it lands in (`trades.pnl DECIMAL(14,2)`) has always been nullable.

    `float("")` and `float(None)` both raise, so a non-numeric value answers
    None here rather than taking down the sync -- an unreadable field is not a
    reason to drop the other nine.
    """
    val = _attr(obj, key, None)
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


#: Status codes worth trying again. A 5xx and a dropped connection mean "this
#: server could not answer right now"; a 4xx means "this request will never be
#: accepted", and retrying it is noise that hides the real fault. The live 503
#: on 2026-07-31 was BOT_SYNC_SECRET being unset — a 401-shaped problem
#: wearing a 5xx code — so the log line below has to name the code either way.
_RETRY_STATUS = frozenset({500, 502, 503, 504, 408, 429})

#: Backoff between attempts, seconds. Short: this runs on the trading path and
#: a sync is never worth delaying an order.
_RETRY_BACKOFF = (0.5, 2.0, 5.0)

#: Backoff for the pushes that run on their OWN THREAD, where the reason for
#: the short profile above does not apply and its consequence is severe.
#:
#: The website is an ephemeral instance that is torn down after a short idle
#: and COLD-STARTS on the next request — `/api/version` reported `uptime_s` in
#: the low hundreds on a site nobody had restarted. A cold start answers the
#: request that triggered it with a 503, quickly, and serves normally about
#: half a minute later.
#:
#: Against that, `_RETRY_BACKOFF` with `retries=2` spends its whole budget in
#: 2.5 SECONDS — three fast 503s inside the first three seconds of a thirty
#: second warm-up — and gives up. The next scan cycle finds the instance cold
#: again, because the only traffic that would have kept it warm is the traffic
#: that just gave up. `Synced` sat at 0 for a day and a half with a correct
#: secret, a correct URL and a healthy site, and the retry did not read as the
#: cause because there WAS a retry: it was simply an order of magnitude
#: shorter than the failure it was retrying through.
#:
#: A retry budget has to be scaled to the outage it exists to survive, not to
#: the machine it runs on.
_COLD_START_BACKOFF = (5.0, 15.0, 30.0)

#: Per-attempt socket timeout for those same pushes. A cold start that HANGS
#: rather than 503-ing is the other half of the same failure, and 15s cuts off
#: a request that would have been answered at 25.
_COLD_START_TIMEOUT = 30


def _post(path: str, data: dict, *, retries: int = 0,
          backoff: tuple = _RETRY_BACKOFF,
          timeout: int = 15) -> Optional[dict]:
    """POST JSON to the website API. Returns response dict or None on error.

    ``retries`` DEFAULTS TO ZERO, and that default is a safety property rather
    than a conservative guess. Retrying a POST is only sound when the endpoint
    can recognise the second delivery of the same event. /api/bot/sync/trade-event
    appends with a bare INSERT: a retry of an `open` whose response was merely
    lost inserts a phantom second trade, and a retry of a `close` deletes
    another OPEN row and fabricates a closed trade with it. Losing an event is
    bad; inventing one is worse, and it is the failure this repo's §4 exists to
    prevent.

    So callers opt in, and only after making their payload replayable — either
    because the endpoint replaces state wholesale (portfolio, scan, signals,
    tiers: the next push heals the gap anyway, and a retry just heals it
    sooner) or because it carries an event_id the server dedupes on.
    """
    url = f"{WEBSITE_URL}{path}"
    payload = json.dumps(data, default=str).encode()
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "RUNECLAW-Bot/1.0",
            # Read the env per request (not only import time) so a vault
            # restore or admin repair takes effect without a restart.
            "X-Bot-Secret": os.getenv("BOT_SYNC_SECRET", "") or SYNC_SECRET,
        },
        method="POST",
    )
    attempts = max(0, int(retries)) + 1
    # Elapsed time is logged on give-up. Without it "gave up after 3 attempts"
    # is the same sentence whether the budget was 2.5 seconds or 90, and that
    # difference was the whole bug the cold-start profile exists to fix.
    _began = _t.monotonic()
    for attempt in range(attempts):
        _last = attempt == attempts - 1
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                parsed = json.loads(resp.read().decode())
                # isinstance narrows the json.loads Any for mypy (this module
                # is now transitively type-checked via live_executor ->
                # agent_feed) and guards against a non-object JSON body from a
                # proxy/CDN.
                return parsed if isinstance(parsed, dict) else None
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode()
            except Exception:
                pass
            retryable = e.code in _RETRY_STATUS
            if retryable and not _last:
                log.warning("Sync HTTP error %s (attempt %d/%d, retrying): %s",
                            e.code, attempt + 1, attempts, body)
            else:
                # Say WHY this is the end of the road: a 4xx that was never
                # going to succeed reads very differently from a 5xx that ran
                # out of attempts, and the old single line said neither.
                log.error("Sync HTTP error %s (%s): %s", e.code,
                          "gave up after %d attempts over %.1fs"
                          % (attempts, _t.monotonic() - _began) if retryable
                          else "not retryable", body)
                return None
        except Exception as exc:
            if _last:
                log.error("Sync error (%s): %s",
                          "gave up after %d attempts over %.1fs"
                          % (attempts, _t.monotonic() - _began) if retries
                          else "no retry configured", exc)
                return None
            log.warning("Sync error (attempt %d/%d, retrying): %s",
                        attempt + 1, attempts, exc)
        _t.sleep(backoff[min(attempt, len(backoff) - 1)])
    return None


@dataclass(frozen=True)
class SyncAnswer:
    """What one POST to the website came back with, in three shapes.

    * ``status`` 200 and ``body`` the JSON object it sent: an answer.
    * ``status`` another HTTP code: the website answered and said no.
    * ``status`` None: nothing readable came back, and ``fault`` names the
      class (``NotConfigured`` when this process has no secret or no URL).

    ``_post`` folds all three into ``None``, which is right for a push whose
    next run heals the gap and wrong for a caller that must say why
    something is missing.
    """

    status: Optional[int]
    body: Optional[dict] = None
    fault: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.status == 200 and self.body is not None


def post_answer(path: str, data: dict, *, timeout: float = 15, retries: int = 0,
                backoff: tuple = _RETRY_BACKOFF) -> SyncAnswer:
    """POST JSON to the website and say what came back (:class:`SyncAnswer`).

    Retries only what ``_post`` would (a 5xx, a 408 or 429, nothing
    answering), and only when the caller asks: a retry is sound only for an
    endpoint that recognises a second delivery of the same request. Logs the
    status or the class, never a body or a message.
    """
    secret = os.getenv("BOT_SYNC_SECRET", "") or SYNC_SECRET
    if not secret or not WEBSITE_URL:
        return SyncAnswer(None, fault="NotConfigured")
    req = urllib.request.Request(
        f"{WEBSITE_URL}{path}",
        data=json.dumps(data, default=str).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "RUNECLAW-Bot/1.0",
            "X-Bot-Secret": secret,
        },
        method="POST",
    )
    attempts = max(0, int(retries)) + 1
    answer = SyncAnswer(None, fault="NoAttempt")
    for attempt in range(attempts):
        last = attempt == attempts - 1
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                parsed = json.loads(resp.read().decode())
            if not isinstance(parsed, dict):
                return SyncAnswer(None, fault="UnreadableAnswer")
            return SyncAnswer(200, parsed)
        except urllib.error.HTTPError as e:
            answer = SyncAnswer(e.code)
            if e.code not in _RETRY_STATUS:
                return answer
        except Exception as exc:  # noqa: BLE001 - nothing answered; the class is the reading
            answer = SyncAnswer(None, fault=type(exc).__name__)
        if last:
            break
        _t.sleep(backoff[min(attempt, len(backoff) - 1)])
    log.warning("Sync to %s gave up after %d attempt(s): %s", path, attempts,
                answer.status if answer.status is not None else answer.fault)
    return answer


def post_answer_through_cold_start(path: str, data: dict) -> SyncAnswer:
    """:func:`post_answer` with the budget a cold website needs, for a push on
    its own thread to an endpoint that recognises a second delivery."""
    return post_answer(path, data, retries=3, backoff=_COLD_START_BACKOFF,
                       timeout=_COLD_START_TIMEOUT)


def unlink_telegram_on_website(user_id: int, chat_id: str) -> Optional[bool]:
    """Clear the website's telegram_linked flag. True / False / None.

    TRI-STATE ON PURPOSE, and the reason is the whole point of this function:

      True   the website confirmed it cleared the link
      False  the website answered, and refused (no such user, chat mismatch)
      None   the website could not be reached, so NOTHING IS KNOWN

    /unlink used to delete the bot's local row and report "Unlinked from
    {email}. Your data is preserved." — while the website still had
    telegram_linked = TRUE and kept routing exchange-credential submissions and
    live-trading controls to that chat. Collapsing an unreachable website to
    False (or to True) reinstates that: an unreadable result is not a result,
    and the person deserves to be told which half actually happened.
    """
    result = _post("/api/bot/sync/telegram-unlink",
                   {"user_id": int(user_id), "chat_id": str(chat_id)},
                   retries=2)   # idempotent: clearing a flag replays safely
    if result is None:
        return None
    return bool(result.get("ok") and result.get("unlinked"))


def sync_portfolio(equity: Optional[float],
                   positions: list, closed_trades: list) -> bool:
    """Replace the website's copy of the AGENT's record with the bot's.

    THE AGENT'S RECORD, AND NOBODY ELSE'S. `/api/bot/sync` writes the
    operator's rows -- the ones the public track record, the portfolio summary
    and the operator's dashboard read -- whatever the payload says, so this
    sends no user id: the website decides whose rows the agent's record is
    (`BOT_USER_ID`), and refuses a payload that names another account. The
    per-user callers that used to send one (/link and /sync) pushed a $10,000
    default from a table nothing writes, and each push replaced the agent's
    published history with an empty list.
    """
    open_list = []
    for p in positions:
        open_list.append({
            "symbol": _attr(p, "asset", ""),
            "direction": str(_attr(p, "direction", "")).split(".")[-1],
            "entry_price": float(_attr(p, "entry_price", 0)),
            "size_usd": float(_attr(p, "quantity", 0)) * float(_attr(p, "entry_price", 0)),
            "fees": float(_attr(p, "commission", 0)),
            "pattern": _attr(p, "pattern"),
            "stop_loss": float(_attr(p, "stop_loss", 0)),
            "take_profit": float(_attr(p, "take_profit", 0)),
            "opened_at": str(_attr(p, "opened_at", "")),
            "venue": str(_attr(p, "venue", "bitget") or "bitget"),
        })
        # Which book, when the row says. Absent otherwise: the website stores
        # NULL for "the bot did not say", and no surface guesses.
        book = _book_of(p)
        if book:
            open_list[-1]["book"] = book

    # Send only what counts as a trade. The website's schema stores neither
    # close_reason nor trade_id, so it CANNOT apply this rule itself — which
    # is exactly why it must be applied here. Filtering at the source makes
    # the website's plain SUM agree with Telegram by construction, instead of
    # the two reporting different numbers under the same label.
    from bot.utils.trade_filter import countable as _countable
    closed_list = []
    for t in _countable(closed_trades):
        closed_list.append({
            "symbol": _attr(t, "asset", ""),
            "direction": str(_attr(t, "direction", "")).split(".")[-1],
            "entry_price": float(_attr(t, "entry_price", 0)),
            # None, not 0.0, when the close could not be priced. Both columns
            # are nullable and the web reader counts unpriced closes; see
            # `_opt_num`. `fees` is NOT converted with them on purpose --
            # `trades.fees` defaults to 0 and `sync.js` writes `t.fees || 0`,
            # so a null there would be re-zeroed one layer down and the change
            # would read as done while changing nothing.
            "exit_price": _opt_num(t, "exit_price"),
            "size_usd": float(_attr(t, "quantity", 0)) * float(_attr(t, "entry_price", 0)),
            "pnl": _opt_num(t, "pnl"),
            "fees": float(_attr(t, "commission", 0)),
            "pattern": _attr(t, "pattern"),
            "opened_at": str(_attr(t, "opened_at", "")),
            "closed_at": str(_attr(t, "closed_at", "")),
            # Phase 0 taught the bot's records where a trade happened; without
            # this line that attribution died at the wire and the dashboard —
            # the surface anyone actually looks at — could never show it.
            # `_attr` defaults to the venue every existing trade IS.
            "venue": str(_attr(t, "venue", "bitget") or "bitget"),
        })
        book = _book_of(t)
        if book:
            closed_list[-1]["book"] = book

    # Replace-all: this endpoint overwrites the user's website state with the
    # snapshot in this payload, so a second delivery is a no-op rather than a
    # duplicate. Retrying only closes the gap sooner than the next scheduled
    # push would.
    result = _post("/api/bot/sync", {
        "equity": equity,
        "positions": open_list,
        "closed_trades": closed_list,
    }, retries=2)

    if result and result.get("ok"):
        log.info(f"Synced the agent's record to the website: equity={equity} "
                 f"open={len(open_list)} closed={len(closed_list)}")
        return True
    return False


def sync_trade_event(user_id: int, event: str, trade, equity: float) -> bool:
    """Push a single trade event (open/close) to the website."""
    trade_data = {
        "symbol": _attr(trade, "asset", ""),
        "direction": str(_attr(trade, "direction", "")).split(".")[-1],
        "entry_price": float(_attr(trade, "entry_price", 0)),
        "size_usd": float(_attr(trade, "quantity", 0)) * float(_attr(trade, "entry_price", 0)),
        "fees": float(_attr(trade, "commission", 0)),
        "pattern": _attr(trade, "pattern"),
        "stop_loss": float(_attr(trade, "stop_loss", 0)),
        "take_profit": float(_attr(trade, "take_profit", 0)),
    }
    # The same claim as the bulk wire, read the same way (see `_book_of`).
    book = _book_of(trade)
    if book:
        trade_data["book"] = book

    if event == "close":
        # The single-event wire makes the identical claim as the bulk one
        # above, so it reads the same way. Fixing one and not the other is how
        # a `theater.js` value flowed through three renderings and two got
        # fixed.
        trade_data["exit_price"] = _opt_num(trade, "exit_price")
        trade_data["pnl"] = _opt_num(trade, "pnl")
        trade_data["opened_at"] = str(_attr(trade, "opened_at", ""))
        trade_data["closed_at"] = str(_attr(trade, "closed_at", ""))

    # One id per LOGICAL event, minted here rather than derived from the
    # trade's fields. A hash of the fields would be stable across retries but
    # would also collide with a genuinely separate, identical event — two opens
    # of the same symbol at the same price would look like one. A uuid minted
    # once and reused by every retry of THIS call is stable where it must be
    # and unique where it must be. Without it a retry of a lost `open` inserts
    # a phantom trade, which is why this sync had no retry at all until now.
    event_id = uuid.uuid4().hex
    result = _post("/api/bot/sync/trade-event", {
        "user_id": user_id,
        "event": event,
        "event_id": event_id,
        "trade": trade_data,
        "equity": equity,
    }, retries=2)

    if result and result.get("ok"):
        log.info(f"Trade event synced: user={user_id} event={event} "
                 f"symbol={trade_data['symbol']}")
        return True
    return False


# The files already said to be unreadable, so the warning is said once per
# file rather than on every open and close that tries to sync.
_UNREADABLE_SAID: set = set()


def record_unreadable(executor) -> bool:
    """Is the executor's closed-trade record unreadable, whole or in part?

    `/api/bot/sync` REPLACES the agent's rows with what it is sent. A record
    the executor could not read in full (`closed_trades_read_failed`) holds an
    empty or partial list, and sending it would make the website delete every
    trade it holds and publish that list as the whole history. So the caller
    sends nothing until the file reads: the website keeps its last copy, and
    that copy's age says how old it is. Sending the positions and equity
    without the trades is not an option, because `sync.js` deletes the trades
    on every push whatever it is sent, and an older website does too.
    """
    if not executor.closed_trades_read_failed:
        return False
    key = str(getattr(executor, "_closed_trades_file", "") or "")
    if key not in _UNREADABLE_SAID:
        _UNREADABLE_SAID.add(key)
        log.warning("Website sync skipped: the closed-trade record could not "
                    "be read in full, so it is not published as the agent's "
                    "record. The website keeps its last copy until it reads.")
    return True


def sync_in_background(equity: Optional[float],
                       positions: list, closed_trades: list) -> None:
    """Non-blocking `sync_portfolio`: runs in a background thread."""
    t = threading.Thread(
        target=sync_portfolio,
        args=(equity, positions, closed_trades),
        daemon=True,
    )
    t.start()


def sync_event_in_background(user_id: int, event: str, trade, equity: float) -> None:
    """Non-blocking trade event sync."""
    t = threading.Thread(
        target=sync_trade_event,
        args=(user_id, event, trade, equity),
        daemon=True,
    )
    t.start()


def sync_scan_data(scan_payload: dict) -> bool:
    """Push scan results to the website dashboard.

    scan_payload should match the dashboard's expected schema:
    {
        regime: { label, score, gate, long_short, funding },
        circuit_breaker: { rules: [{ label, active }] },
        symbols: { 'ADAUSDT': { book_ratio, book_side, status, status_label } },
        entry_cards: [{ symbol, direction, score, entry, stop_loss, tp1, tp2,
                        margin, rr, book_ratio, trigger, thesis }],
        key_call: "HTML narrative string",
        timestamp: "2026-06-18 11:28 CST"
    }
    """
    result = _post("/api/bot/sync/scan", scan_payload, retries=3,
                   backoff=_COLD_START_BACKOFF, timeout=_COLD_START_TIMEOUT)
    if result and result.get("ok"):
        log.info("Scan data synced to website dashboard")
        return True
    log.warning("Scan data sync failed")
    return False


def sync_scan_in_background(scan_payload: dict) -> None:
    """Non-blocking scan data sync."""
    t = threading.Thread(
        target=sync_scan_data,
        args=(scan_payload,),
        daemon=True,
    )
    t.start()


_heartbeat_lock = threading.Lock()
_heartbeat_inflight = False


def sync_scan_heartbeat() -> None:
    """Tell the website the scan is still working, without a new scan body.

    The status page ages ``received_at`` on the stored scan. A batch that
    runs for many minutes used to leave that stamp at the previous push, so
    a scan that was still working read as stale. This posts ``heartbeat:
    true`` only — no cards, no balances — and the ingest updates
    ``heartbeat_at`` without replacing the scan. No secret, no post: a
    process that was never pointed at the website has nothing to tell.

    One in flight. A cadence faster than the website answers must not pile
    up threads, and a heartbeat is not worth the cold-start retry budget
    the full scan push uses.
    """
    global _heartbeat_inflight
    if not SYNC_SECRET or not WEBSITE_URL:
        return

    def _go() -> None:
        global _heartbeat_inflight
        try:
            _post("/api/bot/sync/scan", {"heartbeat": True}, retries=0, timeout=5)
        finally:
            with _heartbeat_lock:
                _heartbeat_inflight = False

    with _heartbeat_lock:
        if _heartbeat_inflight:
            return
        _heartbeat_inflight = True
    threading.Thread(target=_go, name="scan-heartbeat", daemon=True).start()


def sync_v21(snapshot: dict) -> bool:
    """Push one v2.1 reading to the website, beside the scan it holds.

    ``v21_only`` tells the ingest to keep its stored scan and replace only the
    v2.1 block: a reading lands after every 15m close, a scan when somebody
    runs one. The block is facts about public markets (sides, prices, a ratio,
    times) and carries no size and no order.

    Retried through a cold start like the scan push. That is sound here
    because the ingest keeps the newest reading: a retry that lands late
    replaces nothing newer.
    """
    result = _post("/api/bot/sync/scan", {"v21_only": True, "v21": snapshot}, retries=3,
                   backoff=_COLD_START_BACKOFF, timeout=_COLD_START_TIMEOUT)
    if result and result.get("ok"):
        return True
    log.warning("v2.1 reading sync failed")
    return False


def sync_v21_in_background(snapshot: dict) -> None:
    """Non-blocking :func:`sync_v21`. No secret, no post: a process that was
    never pointed at the website has nothing to tell it."""
    if not (os.getenv("BOT_SYNC_SECRET", "") or SYNC_SECRET) or not WEBSITE_URL:
        return
    threading.Thread(target=sync_v21, args=(snapshot,), name="v21-sync", daemon=True).start()


def sync_v21_90m(snapshot: dict) -> bool:
    """Push one 90m reading (``bot/core/v21_90m``) to the website.

    Its own route, so the 4h board and the stored scan are untouched. The
    block is the strategy's signal per pair, a chart in R units and the
    shadow record as the bot read it: no price, no size, no order. Retried
    through a cold start like the 4h push, which is sound for the same
    reason: the ingest keeps the newest reading.
    """
    result = _post("/api/bot/sync/v21-90m", {"v21_90m": snapshot}, retries=3,
                   backoff=_COLD_START_BACKOFF, timeout=_COLD_START_TIMEOUT)
    if result and result.get("ok"):
        return True
    log.warning("v2.1 90m reading sync failed")
    return False


def sync_v21_90m_in_background(snapshot: dict) -> None:
    """Non-blocking :func:`sync_v21_90m`. No secret or no website, no post."""
    if not (os.getenv("BOT_SYNC_SECRET", "") or SYNC_SECRET) or not WEBSITE_URL:
        return
    threading.Thread(target=sync_v21_90m, args=(snapshot,), name="v21-90m-sync",
                     daemon=True).start()


def signal_expires_at(created, ttl_s=None) -> str:
    """When a published signal stops being live, as ISO-8601 UTC, or "".

    A signal is live while the bot would still take it: its creation plus the
    bot's own ``PENDING_IDEA_TTL``, the time an idea stays confirmable before
    the tick's sweep drops it. The PRODUCER states the window because the
    website cannot read the bot's config, and a second copy of that number on
    the website would be a second answer about when a signal is stale.

    Nothing wrote an outcome back to a signal row, and the copy readers
    selected ``status = 'OPEN'``, a status no producer ever wrote, so the
    follow feature could never show or push a pick. They select on this
    instead. A creation time that cannot be read, or a TTL that is not a
    positive number, answers "" -- a row that states no window is never live,
    which is the closed direction.
    """
    from datetime import UTC, datetime, timedelta

    if not isinstance(created, datetime):
        return ""
    if ttl_s is None:
        from bot.config import CONFIG
        ttl_s = getattr(CONFIG, "pending_idea_ttl", None)
    if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)) or not ttl_s > 0:
        return ""
    when = created if created.tzinfo is not None else created.replace(tzinfo=UTC)
    return (when.astimezone(UTC) + timedelta(seconds=float(ttl_s))).isoformat()


def build_signal_payload(signal_key: str, idea, *, score: float = 0.0,
                         regime: str = "", status: str = "NEW",
                         pnl: Optional[float] = None,
                         created_at: str = "", resolved_at: str = "",
                         expires_at: str = "") -> dict:
    """Shape one signal-stream row from a TradeIdea-like object (dict or model).

    ``signal_key`` is a STABLE per-signal id so re-syncing the same signal updates
    its outcome (status/pnl) instead of duplicating. Every generated signal —
    taken or not — belongs in the stream; the dashboard joins a user's own trades
    to it. Pure shaping (no I/O); returns a JSON-ready dict.
    """
    direction = str(_attr(idea, "direction", "")).split(".")[-1]
    entry = float(_attr(idea, "entry_price", 0) or 0)
    sl = float(_attr(idea, "stop_loss", 0) or 0)
    tp = float(_attr(idea, "take_profit", 0) or 0)
    rr = _attr(idea, "risk_reward_ratio", None)
    if rr is None:
        risk = abs(entry - sl)
        rr = (abs(tp - entry) / risk) if risk > 0 else 0.0
    # ONE READING, AND NO FALLBACK TO THE FIELD IT REPLACES. The row this
    # builds is served on `GET /api/signals`, which has no auth and FILTERS on
    # this column (`min_confidence`), and `app/routes/sync.js` SEALS it:
    # `confidence: Number(s.confidence) || 0` goes into `sealCall`, so whatever
    # is sent here is hashed into the tamper-evident receipt.
    #
    # Two things follow, and both were driven rather than assumed.
    #
    # `displayed_confidence` NEVER RAISES -- its own docstring says so, and its
    # body catches for itself -- so the only thing a `try` here could catch is
    # the IMPORT, and swallowing that would publish the CALIBRATED figure (a
    # win-rate estimate on a different scale) on a public route with no trace.
    # It is a module-level import.
    #
    # And an unmeasured reading must not be SENT. `Number(null) || 0` is 0, so
    # an absence would be sealed as a MEASURED zero -- `csf.py`'s recorded
    # defect, "an unmeasured cost rendered as a measured zero, inside a
    # commitment hash". The producer cannot send one: `TradeIdea.confidence` is
    # `ge=0.0, le=1.0`, so pydantic refuses None, 2.5, -0.5, NaN and inf at
    # construction, a bool coerces to 1.0 and a numeric string to a float, and
    # `_register_engine_idea` never hands a person's STAMPED ticket to this
    # sync. Driven over all of those, the reading is `blend` or `own` every
    # time. That is a measured precondition, not a hope, so it is a test; the
    # wire carrying an honest absence needs a seal kind of its own, which is a
    # decision rather than a wiring line.
    reading = displayed_confidence(idea)
    _measured = reading.value if reading.measured else None
    if _measured is not None:
        confidence: float = float(_measured)
        score = float(_measured)
    else:
        confidence = _attr(idea, "confidence", 0)
    return {
        "signal_key": str(signal_key),
        "symbol": _attr(idea, "asset", "") or _attr(idea, "symbol", ""),
        "direction": direction,
        "confidence": float(confidence or 0),
        "score": float(score or 0),
        "pattern": _attr(idea, "pattern"),
        # The risk engine's regime before anything measured one is the word
        # REGIME_UNMEASURED, and a row tagged with it is a row with no regime.
        "regime": _recorded_label(regime, REGIME_UNMEASURED) or "",
        # Outside the seal (sync.js stores them beside it). Null when the
        # idea did not record the word — the scoreboard leaves that row out
        # of the setup cell rather than filing a filler.
        "signal_type": _recorded_label(_attr(idea, "signal_type", None)),
        "timeframe": _recorded_label(_attr(idea, "timeframe", None)),
        "source": _recorded_label(_attr(idea, "source", None), SOURCE_UNSTATED),
        "entry_price": entry,
        "stop_loss": sl,
        "take_profit": tp,
        "rr": float(rr or 0),
        # What the fees leave of it, at the idea's own order type: the one
        # reading every card prints (`trade_costs.rr_fields`). Outside the
        # seal, stored beside it, null-preserving on the way in.
        **rr_fields(net_reward_risk(
            _attr(idea, "entry_price", None), _attr(idea, "stop_loss", None),
            _attr(idea, "take_profit", None),
            order_type=_attr(idea, "order_type", None))),
        "thesis": _attr(idea, "reasoning", "") or _attr(idea, "thesis", ""),
        "status": status,
        "pnl": pnl,
        "created_at": created_at or "",
        "resolved_at": resolved_at or "",
        "expires_at": expires_at or "",
    }


def sync_signals(signals: list[dict]) -> bool:
    """Push a batch of signal-stream rows to the website (UPSERT by signal_key)."""
    if not signals:
        return True
    result = _post("/api/bot/sync/signals", {"signals": signals}, retries=3,
                   backoff=_COLD_START_BACKOFF, timeout=_COLD_START_TIMEOUT)
    if result and result.get("ok"):
        log.info(f"Synced {result.get('upserted', 0)} signal(s) to website")
        return True
    log.warning("Signal stream sync failed")
    return False


def fetch_pending_signals(after_id: int = 0, limit: int = 500, older_than_s: int = 3600,
                          *, timeout: int = _COLD_START_TIMEOUT) -> Optional[dict]:
    """GET one page of the sealed calls the website still holds as pending.

    The operator's backfill (``scripts/signal_outcomes_backfill.py``) reads
    these: calls the bot's outcome ledger evicted while pending were never
    re-sent, so the website kept them NEW. ``{"signals": [...],
    "next_after_id": id or None}``, or None when the website did not answer
    with that shape. None is never an empty page: "nothing pending" is a
    claim about the website, and a failed read is not one. A read, so it has
    no retry budget of its own; the caller decides whether to ask again.
    """
    query = urllib.parse.urlencode({"after_id": int(after_id), "limit": int(limit),
                                    "older_than_s": int(older_than_s)})
    req = urllib.request.Request(
        f"{WEBSITE_URL}/api/bot/sync/signals/pending?{query}",
        headers={
            "Accept": "application/json",
            "User-Agent": "RUNECLAW-Bot/1.0",
            "X-Bot-Secret": os.getenv("BOT_SYNC_SECRET", "") or SYNC_SECRET,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        log.error("Pending signals read: HTTP %s", e.code)
        return None
    except Exception as exc:
        log.error("Pending signals read failed (%s)", type(exc).__name__)
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("signals"), list):
        log.error("Pending signals read: the website answered in a shape it does not send")
        return None
    return parsed


class SignalPrefsUnreadable(RuntimeError):
    """The website gave no readable answer about signal preferences.

    ``reading`` is the HTTP status or the exception class, never a body: a
    caller says "could not be read" and never "nobody switched anything".
    """

    def __init__(self, reading: str) -> None:
        super().__init__(reading)
        self.reading = reading


def _get_signal_prefs(query: str, *, timeout: float) -> dict:
    """GET /api/bot/sync/signal-prefs[?query]; the JSON object, or SignalPrefsUnreadable."""
    secret = os.getenv("BOT_SYNC_SECRET", "") or SYNC_SECRET
    if not secret or not WEBSITE_URL:
        raise SignalPrefsUnreadable("NotConfigured")
    req = urllib.request.Request(
        f"{WEBSITE_URL}/api/bot/sync/signal-prefs{query}",
        headers={"Accept": "application/json", "User-Agent": "RUNECLAW-Bot/1.0",
                 "X-Bot-Secret": secret},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise SignalPrefsUnreadable(f"HTTP {e.code}") from None
    except Exception as exc:  # noqa: BLE001 - the class is the reading
        raise SignalPrefsUnreadable(type(exc).__name__) from None
    if not isinstance(parsed, dict):
        raise SignalPrefsUnreadable("UnreadableAnswer")
    return parsed


def fetch_signal_telegram_off(*, timeout: float = 10) -> dict:
    """Who switched each signal source off on Telegram (linked accounts only).

    ``{source: [telegram id, ...]}``, every source the website knows present,
    or :class:`SignalPrefsUnreadable`. Never an empty map for a failed read:
    an empty map says "nobody switched anything off".
    """
    off = _get_signal_prefs("", timeout=timeout).get("off")
    if not isinstance(off, dict):
        raise SignalPrefsUnreadable("UnreadableAnswer")
    return off


def fetch_member_signal_prefs(tg_id: str, *, timeout: float = 10) -> dict:
    """One Telegram user's switches: ``{"linked": False}`` for a chat with no
    linked account, else ``{"linked": True, "sources": [...], "email":
    {"state": ...}}``. :class:`SignalPrefsUnreadable` when not readable."""
    body = _get_signal_prefs("?" + urllib.parse.urlencode({"tg": str(tg_id)}), timeout=timeout)
    if body.get("linked") is False:
        return {"linked": False}
    if body.get("linked") is not True or not isinstance(body.get("sources"), list) \
            or not isinstance(body.get("email"), dict):
        raise SignalPrefsUnreadable("UnreadableAnswer")
    return body


def set_member_signal_pref(tg_id: str, source: str, telegram: bool) -> SyncAnswer:
    """Switch one source on or off on Telegram for a LINKED member. Never email:
    that needs the member's website session and the double opt-in. 404 is
    "no linked account"; replaying it sets the same value, so no retry is
    needed and none is made."""
    return post_answer("/api/bot/sync/signal-prefs",
                       {"tg": str(tg_id), "source": str(source), "telegram": bool(telegram)},
                       timeout=10)


def post_signal_event(source: str, key: str, title: str, at: str) -> SyncAnswer:
    """Hand one public signal to the website for signal email: its source, the
    alert's dedup key, its TITLE and when. Never the body. The website keeps
    one row per (source, key), so the cold-start retry cannot double it, and
    stores nothing while SIGNAL_EMAIL_ENABLED is off."""
    return post_answer_through_cold_start("/api/bot/sync/signal-event",
                                          {"source": source, "key": key, "title": title, "at": at})


def post_signal_event_in_background(source: str, key: str, title: str, at: str) -> None:
    """Non-blocking :func:`post_signal_event`: the alert never waits on it."""
    t = threading.Thread(target=post_signal_event, args=(source, key, title, at),
                         name="signal-event", daemon=True)
    t.start()


def sync_signals_in_background(signals: list[dict]) -> None:
    """Non-blocking signal-stream sync."""
    if not signals:
        return
    t = threading.Thread(target=sync_signals, args=(list(signals),), daemon=True)
    t.start()


def sync_flight_records(records: list[dict], chain: Optional[dict] = None,
                        policy: Optional[dict] = None,
                        guardian_status: Optional[dict] = None,
                        incidents: Optional[list[dict]] = None) -> bool:
    """Push Guardian Flight Recorder records + engine-verified chain status +
    the active Intent-policy summary + the whole-layer Guardian posture.

    Telemetry only (the decision ledger and the enforceable policy both live
    bot-side): a failed POST just returns False. ``chain`` carries the
    authoritative ``verify()`` result — {ok, length, tip_hash, problems} — so
    the website can show an engine-verified integrity badge without re-hashing
    the whole file. ``policy`` is a read-only summary of the compiled intent
    policy (id, mode, rules, hash) for display. ``guardian_status`` is the
    read-only Guardian console snapshot (chain health, per-module risk + armed
    flags, overall posture) so the web can mirror the Telegram /guardian view.
    """
    if not records and not chain and not policy and not guardian_status and not incidents:
        return True
    result = _post("/api/bot/sync/flight", {
        "records": list(records or []),
        "chain": chain or {},
        "policy": policy or None,
        "guardian_status": guardian_status or None,
        "incidents": list(incidents or []),
    })
    if result and result.get("ok"):
        log.info(f"Synced {result.get('stored', len(records or []))} flight record(s)")
        return True
    log.debug("Flight-record sync failed")
    return False


def sync_flight_records_in_background(records: list[dict], chain: Optional[dict] = None,
                                     policy: Optional[dict] = None,
                                     guardian_status: Optional[dict] = None,
                                     incidents: Optional[list[dict]] = None) -> None:
    """Non-blocking flight-record sync (fire-and-forget)."""
    t = threading.Thread(
        target=sync_flight_records,
        args=(list(records or []), chain, policy, guardian_status, list(incidents or [])),
        daemon=True)
    t.start()


def sync_reports(payload: dict) -> bool:
    """Push the web-reports payload (funding/arb/parity/yield sections built
    by bot.core.web_reports) to the website's reports cache."""
    if not payload:
        return True
    result = _post("/api/bot/sync/reports", payload)
    if result and result.get("ok"):
        log.info("Web reports synced")
        return True
    log.debug("Web reports sync failed")
    return False


def sync_agent_events(events: list[dict]) -> bool:
    """Push a batch of public agent-feed (mind-stream) events to the website.

    Events are shaped by bot.core.agent_feed (type-whitelisted, truncated).
    Best-effort telemetry: a failed POST just returns False — the caller
    (AgentFeed.flush_once) drops the batch rather than retrying.
    """
    if not events:
        return True
    result = _post("/api/bot/sync/events", {"events": list(events)})
    if result and result.get("ok"):
        return True
    log.debug("Agent feed sync failed")
    return False


# ── Membership tier sync (bot is the tier authority) ─────────────────

_last_tiers_sent: str = ""   # hash of the last successfully-pushed map


#: Rows per POST. The website's route takes at most this many per request
#: (app/routes/sync.js `TIER_ROWS_PER_REQUEST`), so the map goes in pages.
#: It used to go in one body that the route cut at 500 rows, silently: the
#: 501st member's tier never reached the site, and the push reported success.
TIER_ROWS_PER_POST = 500


def sync_tiers(tier_map: dict, *, remember: bool = True) -> bool:
    """Mirror {telegram_id: tier} to the website so users.plan matches the
    bot's tier authority. Website-only members go as their store key,
    ``web:<site user id>``, which the route maps to the site's own row.

    Skips the POST when nothing changed since the last successful push (tiers
    change rarely; no need to spam). ``remember=False`` sends a partial map
    (one member, at link time) without touching that record: a partial map
    is not the state of every member, and remembering it would let the next
    full push be skipped or stand for less than it does.
    """
    global _last_tiers_sent
    if not tier_map:
        return True
    import hashlib
    import json as _json
    digest = hashlib.sha256(
        _json.dumps(tier_map, sort_keys=True).encode()).hexdigest()
    if remember and digest == _last_tiers_sent:
        return True
    rows = [{"telegram_id": k, "tier": v} for k, v in tier_map.items()]
    updated = 0
    counted = True   # every page said how many rows it changed
    for start in range(0, len(rows), TIER_ROWS_PER_POST):
        # UPDATE-by-key, so replaying a page lands the same rows on the
        # same users; a failed page fails the push, so the next one resends.
        result = _post("/api/bot/sync/tiers",
                       {"tiers": rows[start:start + TIER_ROWS_PER_POST]},
                       retries=3, backoff=_COLD_START_BACKOFF,
                       timeout=_COLD_START_TIMEOUT)
        if not (result and result.get("ok")):
            log.warning("Tier sync failed at row %d of %d", start, len(rows))
            return False
        n = result.get("updated")
        if isinstance(n, int):
            updated += n
        else:
            counted = False
    if remember:
        _last_tiers_sent = digest
    # A page that did not say how many rows it changed is not zero rows.
    log.info("Synced %s user tier(s) to website",
             updated if counted else f"at least {updated}")
    return True


def sync_tiers_in_background(tier_map: dict, *, remember: bool = True) -> None:
    """Non-blocking tier sync."""
    if not tier_map:
        return
    t = threading.Thread(target=sync_tiers, args=(dict(tier_map),),
                         kwargs={"remember": remember}, daemon=True)
    t.start()


def notify_tier_change(member_key: str, tier: str,
                       previous: Optional[str] = None) -> Optional[dict]:
    """Ask the website to email a website-only member that /set_tier changed
    their tier. A Telegram member is told in Telegram; a ``web:<id>`` member
    has no chat, and without this the first they heard of a new tier was
    their plan card, if they opened it.

    A separate, explicit request rather than something the website infers
    from the tier mirror: the mirror is a whole-book reconciliation, and
    "this row's plan differs" is also true of every row the first push after
    a deploy corrects. An email per corrected row would be a mailing to the
    whole membership that nobody decided to send.

    ``previous`` is the plan the member held before the change. It is sent
    as ``from`` so the website can word a move down as one, and only when it
    is known: with no ``from`` the website uses wording that never says
    "upgraded", which is true either way.

    No retries (the ``_post`` default): an email is an event, not state, and
    a retried POST whose answer was lost sends the member the same email
    twice. Returns the website's answer, or None if it could not be reached.
    """
    body = {"member": member_key, "tier": tier}
    if isinstance(previous, str) and previous.strip():
        body["from"] = previous.strip()
    result = _post("/api/bot/sync/tier-notice", body)
    if result is None:
        log.warning("Tier notice for a website member could not be delivered "
                    "to the website")
    elif not result.get("sent"):
        log.info("Tier notice not emailed: %s", result.get("reason"))
    return result


def notify_tier_change_in_background(member_key: str, tier: str,
                                     previous: Optional[str] = None) -> None:
    """Non-blocking tier notice."""
    threading.Thread(target=notify_tier_change, args=(member_key, tier, previous),
                     daemon=True).start()
