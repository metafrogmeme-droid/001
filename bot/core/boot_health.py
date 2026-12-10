"""
Boot-health helpers — make an env-wipe LOUD and keep the Telegram poller ALIVE.

Two failure modes bit the platform and both were silent:

  1. A redeploy that wiped .env brought the process up MISSING its secrets. The
     bot exited on the first missing var it happened to check, hiding the rest —
     so recovery was a guessing game. ``env_preflight`` names EVERY missing
     critical/important var at once, in one loud line.

  2. The engine has a supervise-and-restart loop, but the Telegram updater did
     not: if polling stalled (a 409 getUpdates conflict from two instances
     overlapping on a redeploy, a network blip, a transient Telegram error) the
     bot went silent and never recovered until a full restart.
     ``poller_should_restart`` is the pure predicate the watchdog ticks on.

  3. ``main.py`` has a complete graceful shutdown — stop the monitor, clean up
     the dashboard runner, stop the updater and the application, then
     ``engine.stop()`` — in a ``finally`` that NOTHING COULD REACH under
     systemd. No SIGTERM handler was installed anywhere in the tree, and
     Python's default action for SIGTERM terminates the process outright: no
     exception, so no ``finally``. ``systemctl restart`` sends SIGTERM (the
     unit sets no ``KillSignal``), so on every production restart the whole
     path was skipped.

     That is also where failure mode 2 comes from. An old process that never
     calls ``updater.stop()`` leaves its long poll open at Telegram, so the
     next instance collides — the 409 the watchdog was built to recover from
     is a symptom of this, not an independent fault.

     ``install_stop_handlers`` arms the signals and REPORTS which it armed;
     ``engine_should_restart`` keeps the supervise loop from fighting an
     intentional stop, exactly as ``poller_should_restart`` does for polling.

Everything here is a PURE function of its inputs (no os.environ, no telegram
imports) so the boot path stays unit-testable and the wiring in main.py is a
thin shell.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Optional

if TYPE_CHECKING:  # a type only: nothing here imports telegram at run time
    from telegram.ext import Application

# Without this the bot cannot start at all — Telegram never connects.
CRITICAL_ENV: tuple[str, ...] = ("TELEGRAM_BOT_TOKEN",)

# The bot still trades without these, but a whole surface silently breaks.
# The effect is stated per variable and PRINTED beside the name, because a
# bare name invites the wrong conclusion. WEB_CREDS_KEY was listed here until
# 2026-09-06, and its line was read as "the exchange keys users linked are
# sitting unencrypted". They never were: every key linked with /connect or
# the website is Fernet-encrypted under the MASTER key (RUNECLAW_SECRETS_KEY /
# data/.exchange_secret.key). And since then the website seals each submission
# to the bot's OWN key (bot/utils/creds_sealing.py), published to the site over
# the sync channel, so the shared key is not needed for the connect form at
# all. It is no longer listed: an unset legacy variable is not a broken
# surface, and a warning that names one teaches the operator to ignore the
# next warning.
IMPORTANT_ENV_EFFECT: dict[str, str] = {
    "BOT_SYNC_SECRET": ("the website's dashboard sync is rejected, and its exchange-key "
                        "connect form never receives the bot's sealing key"),
    "WEB_GATEWAY_SECRET": "web chat and web trade answer 503",
    "DASHBOARD_TOKEN": "the aggregate /api/* dashboard gate is fail-closed (403)",
}
IMPORTANT_ENV: tuple[str, ...] = tuple(IMPORTANT_ENV_EFFECT)


def missing_env(names: Iterable[str], env: Mapping[str, str]) -> list[str]:
    """Names from ``names`` that are absent or blank in ``env`` (order-preserving)."""
    return [n for n in names if not str(env.get(n, "")).strip()]


def env_preflight(env: Mapping[str, str],
                  unread: Iterable[tuple[str, str, Optional[float]]] = ()) -> dict[str, list[str]]:
    """Classify the environment once, loudly. Returns
    ``{"critical": [...], "important": [...], "unread": [...]}`` — the missing
    names in each tier, and every numeric value that did not parse
    (``config.ENV_UNREAD``: key, reason, the default in force), rendered as
    one sentence each so the report says which default the bot is running.

    Pure: the caller decides whether a missing critical var is fatal (telegram
    mode) or merely logged (other modes), and does the logging. ``unread`` is
    handed in rather than imported, so this module stays a leaf."""
    return {
        "critical": missing_env(CRITICAL_ENV, env),
        "important": missing_env(IMPORTANT_ENV, env),
        # A None default is an optional knob read as unset: no default to name.
        "unread": [(f"{key} is {reason}; it is treated as unset" if default is None
                    else f"{key} is {reason}; the default {default!r} is in force")
                   for key, reason, default in unread],
    }


def format_preflight(report: Mapping[str, list[str]]) -> str:
    """One human line summarizing a preflight report, for a boot log."""
    crit = report.get("critical") or []
    imp = report.get("important") or []
    unread = report.get("unread") or []
    if not crit and not imp and not unread:
        return "env preflight: all critical and important secrets present."
    parts = []
    if crit:
        parts.append("MISSING CRITICAL (bot cannot run): " + ", ".join(crit))
    if imp:
        # Name AND effect: the name alone was misread once (see IMPORTANT_ENV).
        parts.append("missing important (a web surface will be degraded): "
                     + "; ".join(f"{n} — {IMPORTANT_ENV_EFFECT.get(n, 'a web surface breaks')}"
                                 for n in imp))
    if unread:
        # Said on every boot, not once at import: a value that did not parse
        # is the default until somebody fixes the .env, and the operator who
        # needs to know is the one reading this boot's log.
        parts.append("values that could not be read: " + "; ".join(unread))
    return "env preflight — " + " | ".join(parts)


def poller_should_restart(running: bool, stopping: bool) -> bool:
    """True when the Telegram updater is NOT running yet we are not shutting
    down — i.e. polling stalled and the watchdog must revive it. Never restart
    during an intentional shutdown (that would fight ``updater.stop()``)."""
    return (not running) and (not stopping)


#: Signals a supervisor uses to ask for a graceful stop. SIGTERM is what
#: systemd, Docker and a bare ``kill`` send; SIGINT is Ctrl-C. Both are armed,
#: and SIGINT deliberately so: relying on KeyboardInterrupt propagating out of
#: ``loop.run_until_complete`` leaves the main task pending and unfinalised, so
#: the ``finally`` does not reliably run there either.
STOP_SIGNAL_NAMES: tuple[str, ...] = ("SIGTERM", "SIGINT")


def install_stop_handlers(loop, on_stop, *, signal_module=None,
                          names: Iterable[str] = STOP_SIGNAL_NAMES) -> list[str]:
    """Arm ``on_stop(name)`` for each stop signal. Returns the names ARMED.

    The return value is the point. A shutdown path that is silently not armed
    is the same defect one level up from the one this fixes — the caller must
    be able to say "graceful stop is armed for SIGTERM, SIGINT" or, just as
    loudly, that it is armed for nothing. An empty list is a real answer and
    never an error.

    ``loop.add_signal_handler`` is Unix-only and raises ``NotImplementedError``
    on Windows and ``RuntimeError`` off the main thread; each signal is armed
    independently so one refusal cannot cost the others.
    """
    import signal as _signal
    sig_mod = signal_module or _signal
    armed: list[str] = []
    for name in names:
        signum = getattr(sig_mod, name, None)
        if signum is None:
            continue  # not a signal on this platform — nothing to arm
        try:
            loop.add_signal_handler(signum, on_stop, name)
        except (NotImplementedError, RuntimeError, ValueError, OSError):
            continue
        armed.append(name)
    return armed


def format_stop_handlers(armed: Iterable[str]) -> str:
    """One line an operator can read. Never claims a stop that is not armed."""
    armed = list(armed)
    if not armed:
        return ("graceful stop: NOT ARMED for any signal — a supervisor stop "
                "will kill this process without running shutdown")
    return "graceful stop armed for: " + ", ".join(armed)


def engine_should_restart(stopping: bool) -> bool:
    """True when the engine task ended and we are NOT shutting down.

    The supervise loop treats a clean engine exit as "shouldn't happen,
    restart". During an intentional stop that is exactly wrong: it would spawn
    a fresh engine while the shutdown path is tearing the old one down. Same
    shape, and same reason, as ``poller_should_restart``.
    """
    return not stopping


#: How long the boot waits for the application's ``post_init`` (the "/" menus
#: and the About text, all best-effort) before going on without the rest of
#: it. The credential preflights that follow it in main.py are not optional.
POST_INIT_TIMEOUT_SEC = 120.0


async def start_telegram(
    app: Application[Any, Any, Any, Any, Any, Any], *,
    post_init_timeout: float = POST_INIT_TIMEOUT_SEC,
) -> str:
    """Start the Telegram application, poll, then run its ``post_init``.

    ``post_init`` is the builder's hook for work after initialisation, and
    PTB runs it only from ``run_polling()``/``run_webhook()``: its own
    ``Application.initialize()`` says it "does *not* call post_init". main.py
    drives ``initialize()``, ``start()`` and ``updater.start_polling()`` by
    hand (it arms its own stop signals, which ``run_polling`` would arm a
    second time), so the hook ``build_app`` set, ``_register_command_menu``,
    never ran in production: the "/" menu and the About text stayed whatever
    BotFather last held. This runs it, once, after polling has started so the
    bot answers while it registers.

    Returns one line for the boot log: the hook ran, there was none, it did
    not finish in time, or it raised (by class, never message). A hook that
    fails does not stop the boot; one that is cancelled does.

    An application built with ``.updater(None)`` cannot poll, and is refused
    before anything is started rather than failing half-way up.
    """
    updater = app.updater
    if updater is None:
        raise RuntimeError("the Telegram application has no updater, so it cannot poll")
    await app.initialize()
    await app.start()
    await updater.start_polling(drop_pending_updates=True)
    hook = app.post_init
    if hook is None:
        return "post_init: none set"
    try:
        await asyncio.wait_for(hook(app), timeout=post_init_timeout)
    except asyncio.TimeoutError:
        return f"post_init: did not finish within {post_init_timeout:g}s"
    except Exception as exc:  # noqa: BLE001 -- best-effort: the bot runs without a menu
        return f"post_init: failed ({type(exc).__name__})"
    return "post_init: ran"


async def stop_telegram(app) -> None:
    """Stop the Telegram updater and application, each only if it is running.

    A boot that failed before polling started reached main.py's `finally` with
    neither running: a token Telegram rejects is the commonest case, and the
    first thing a new self-hosted install (scripts/solohost/) can get wrong.
    PTB's `updater.stop()` then raises "This Updater is not running!", and that
    second exception, not the rejected token, became the process's exit reason
    at the bottom of the log, the line an operator reads first.

    `shutdown()` is safe either way: PTB returns early from an application that
    was never initialised.
    """
    updater = getattr(app, "updater", None)
    if updater is not None and updater.running:
        await updater.stop()
    if app.running:
        await app.stop()
    await app.shutdown()


#: What a rejected token prints. PTB's own InvalidToken message carries the
#: token itself ("The token `...` was rejected by the server."), and an
#: uncaught one printed it into the log on every restart: the exception CLASS
#: is named, never its message (CLAUDE.md, public-surface rules).
REJECTED_TOKEN_LINE = ("Telegram rejected TELEGRAM_BOT_TOKEN (InvalidToken). "
                       "Check the token @BotFather gave you; the bot cannot start without it.")


def run_boot(loop, coro, *, out=print) -> int:
    """Run the bot's main coroutine; the exit code for a boot that cannot go on.

    0 for a clean run or a Ctrl+C, 2 for a token Telegram rejects. Anything
    else propagates as it always did.
    """
    from telegram.error import InvalidToken
    try:
        loop.run_until_complete(coro)
    except KeyboardInterrupt:
        out("\nShutting down...")
    except InvalidToken:
        out("  ERROR: " + REJECTED_TOKEN_LINE)
        return 2
    return 0

