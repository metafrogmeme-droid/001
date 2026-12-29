"""Pytest fixtures for RUNECLAW test suite."""
import glob
import os
import pathlib
import shutil
import threading
import typing

import pytest

# Runtime state files written under data/ during a test run. Several tests
# construct a LiveExecutor / RuneClawEngine / PortfolioTracker that persists
# positions, closed trades, risk-breaker state, and learning records to these
# paths. Without per-test cleanup they leak across tests — e.g. a leftover
# data/live_positions.json makes a later test see an "already open" position and
# fail (the root cause of the historical test-isolation failures). The data/
# files are all gitignored runtime artifacts (never committed fixtures), so it is
# safe to remove them between tests.
_STATE_FILES = (
    "data/combined_state.json",
    "data/combined_state.json.bak",
    "data/combined_state.json.tmp",
    "data/live_positions.json",
    "data/live_positions.json.bak",
    "data/live_positions.json.tmp",
    "data/closed_trades.json",
    # Entry submissions the venue never confirmed either way, reconciled by
    # client id on every positions pass (bot/core/live_executor.py). Listed in
    # the same commit as the feature, per the glob block's rule: a standing
    # submission left behind would refuse the next test's entry on its symbol.
    "data/unverified_submissions.json",
    "data/unverified_submissions.json.tmp",
    "data/risk_state.json",
    "data/risk_state.json.bak",
    "data/risk_state.json.tmp",
    # The quality ladder's record (bot/risk/ladder_shadow.py): the risk gate
    # writes a row on EVERY sized evaluation, so every test that runs the gate
    # writes this file. Listed in the same commit as the feature, per the
    # rule the glob block below records.
    "data/ladder_ledger.json",
    "data/ladder_ledger.json.bak",
    "data/ladder_ledger.json.tmp",
    # The balance-relative bounds' record (bot/core/bounds_shadow.py): the
    # executor's preflight writes a row on EVERY live order it is asked
    # about, so every test that drives the preflight writes this file.
    "data/bounds_ledger.json",
    "data/bounds_ledger.json.bak",
    "data/bounds_ledger.json.tmp",
    # Roadmap P0: the persisted user store leaked across tests. A stale
    # last_seen on a seeded admin tripped the 24h sensitive-command staleness
    # check (user_store.has_permission), so /pause, /resume, emergency-stop and
    # /llmreset tests passed only in suite order (an earlier test refreshed
    # last_seen) and failed in isolation. Cleaning it makes the user store
    # fresh and order-independent.
    "data/users.json",
    "data/users.json.bak",
    "data/users.json.tmp",
    # Per-user agent profile (risk_pref + watchlist), added 2026-08-21 with
    # bot/core/user_profile_store.py. Listed IN THE SAME COMMIT as the feature
    # rather than the first time a test mysteriously depends on suite order —
    # which is the whole lesson of the glob block below. A durable per-user file
    # that nothing cleans accumulates across RUNS, not just across tests.
    "data/user_profile.json",
    "data/user_profile.json.bak",
    "data/user_profile.json.tmp",
    # The once-a-period stamps (bot/utils/day_stamp.py): the monitor's
    # digests and the agent's public daily report. A digest test that left
    # one behind would read "already sent" in every later test. Listed in
    # the same commit as the feature, per the rule the glob block records.
    "data/digest_sent.json",
    "data/public_daily_report.json",
    # The v2.1 flip record (bot/core/v21/flips.py): the side each market last
    # showed, so a change of side is announced once. One left behind would
    # turn the next test's first sight of a market into a flip. Listed in the
    # pull request that adds the feature, for the reason the glob block records.
    "data/v21_flip_state.json",
    # The v2.1 receipts tally (bot/core/v21_receipts.py): per day, the closes
    # read in full, the sides after each and the flips announced, from which a
    # day without a call is claimed. One left behind would hand the next test
    # a day it never read. Listed in the commit that adds it.
    "data/v21_receipts.json",
    # The admin v2.1 trading path's book (journal, positions, the day's
    # ledger) and its kill file (bot/core/v21_trade). A kill file left behind
    # would refuse every later test's ticket, and a record left behind would
    # spend the next test's daily cap. Listed in the commit that adds them.
    "data/admin_v21_trade_book.json",
    "data/admin_v21_trade_book.json.bak",
    "data/admin_v21_trade_book.json.tmp",
    "data/admin_v21_trade.KILL",
    # The "Why this trade" card (bot/why_this_trade): the day's model spend
    # and the card kept per signal. A spend left behind would put the next
    # test over its daily cap, and a kept card would answer the next test's
    # signal without a call. Listed in the commit that adds them.
    "data/why_this_trade_spend.json",
    "data/why_this_trade_cards.json",
)
_STATE_GLOBS = (
    "data/portfolio_*.json",
    # AN ENUMERATED LIST THAT A FEATURE OUTGREW. `data/risk_state.json` is on
    # the list above — the SHARED operator engine's file, correct when it was
    # the only one. Per-user risk engines came later and persist to
    # `data/risk_state_{user}.json`, which matches nothing here, so their state
    # survived every test and accumulated across RUNS.
    #
    # `test_win_does_not_trip_other_user` is the test that noticed: alice's
    # consecutive_losses reached 38, `_bust(a, 4)` stopped leaving 4, and the
    # gate's flake filter re-ran it against a data/ that had moved again and
    # filed it "passes alone". Green build, real failure.
    #
    # Note `portfolio_*.json` directly above: per-user PORTFOLIOS were added
    # and somebody remembered the glob. Per-user RISK ENGINES were added and
    # nobody did. That is the failure mode of an allowlist, not an oversight
    # by anyone in particular.
    "data/risk_state_*.json",
    "data/risk_state_*.json.bak",
    "data/risk_state_*.json.tmp",
    # The paper book's backup, which is written on EVERY save now (the first
    # one included), and a damaged book copied aside before a recovery
    # replaces it (bot/risk/portfolio.py). Listed in the same commit as that
    # change, for the reason the paragraph above gives.
    "data/portfolio_*.json.bak",
    "data/portfolio_*.json.unreadable-*",
)
_STATE_DIRS = (
    "data/learning",
)


# ── Refuse to run against a LIVE store ────────────────────────────────────
#
# _clean_runtime_state() below deletes live_positions.json, closed_trades.json,
# combined_state.json, risk_state.json, users.json, portfolio_*.json and the
# whole learning/ tree — before AND after every test, ~6000 times a run. Its
# comment says that is safe because "the data/ files are all gitignored runtime
# artifacts". True where data/ is scratch. On a deployed box data/ is a SYMLINK
# into ~/runeclaw-persist/, and those same paths resolve to the production
# store: the assumption is correct and the environment invalidates it.
#
# That is not hypothetical. On 2026-08-07 the operator's box was found with
# exactly this fixture's delete-list missing — closed_trades.json,
# live_positions.json, risk_state.json, users.json, the lot — every file NOT on
# the list intact, and data/learning/ present but emptied, which is the
# signature of rmtree followed by the store recreating it. No backup existed.
#
# So the guard is the same question state_guard.py asks at startup, asked here:
# am I somewhere it is safe to write? A vault or a symlink means no.
_LIVE_MARKERS = ("data/secrets_vault.enc", "data/runeclaw.db",
                 "data/exchange_creds.json", "data/attestation_key.bin")
_OVERRIDE_ENV = "RUNECLAW_ALLOW_LIVE_STATE_TESTS"


def _live_store_reasons() -> list:
    """Evidence that data/ points at a store OUTSIDE this working tree.

    The discriminator is deliberately the PATH, not the presence of a vault.
    The first version of this guard refused whenever data/secrets_vault.enc or
    data/runeclaw.db existed — and then refused to run in a plain CI checkout,
    because the suite itself creates those files: ~6000 tests construct
    LiveExecutor / SecretsVault at their default paths. A guard that fires on
    its own side effects gets overridden as a matter of routine, and an
    override everyone sets is not a guard.

    `data/` resolving outside the repo is exactly the deployed shape
    (deploy.sh symlinks it into ~/runeclaw-persist/) and is never the scratch
    shape. No false positives, and it is the precise condition under which
    _clean_runtime_state() reaches state it does not own.
    """
    reasons = []
    try:
        # Anchored to the repo root via __file__, never to the CWD: the guard
        # has to give the same answer wherever pytest was invoked from.
        here = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
        expect = os.path.join(here, "data")
        if not os.path.exists(expect):
            return []
        # realpath on ONE side only. Resolving both collapses the symlink at
        # both ends and the comparison can never differ — the first version did
        # exactly that and could not detect the case it exists for.
        real = os.path.realpath(expect)
        if real != expect:
            reasons.append(f"data/ resolves outside the working tree -> {real}")
            if os.path.islink(expect):
                reasons.append(f"  (data/ is a symlink -> {os.readlink(expect)})")
            for marker in _LIVE_MARKERS:
                if os.path.exists(os.path.join(here, marker)):
                    reasons.append(f"  and {marker} exists there")
    except OSError:
        pass
    return reasons


def _refuse_a_live_store() -> None:
    """Abort the whole run before a single test can delete anything.

    Checked once at configure time, not per-test: by the time an autouse
    fixture runs, the deletion it guards has already been scheduled, and a
    per-test skip would still leave the run half-destructive.
    """
    reasons = _live_store_reasons()
    if not reasons:
        return
    if os.environ.get(_OVERRIDE_ENV) == "1":
        print(f"\n[conftest] {_OVERRIDE_ENV}=1 — running against what looks "
              f"like a LIVE store anyway:\n  " + "\n  ".join(reasons) +
              "\n  runtime state under data/ WILL be deleted.\n")
        return
    raise pytest.UsageError(
        "refusing to run: data/ looks like a live store, and this suite "
        "deletes runtime state under it before and after every test.\n  "
        + "\n  ".join(reasons)
        + "\n\nRun the suite from a clean checkout instead. If you are certain "
          f"this data/ is disposable, set {_OVERRIDE_ENV}=1."
    )


# ── An undo that hands back a different object ────────────────────────────
#
# `monkeypatch.setattr(obj, "m", stub)` records the old value as
# `getattr(obj, name, notset)` — which, for a plain instance, SUCCEEDS through
# the class and hands back a bound method. `undo()` then does
# `setattr(obj, name, that_bound_method)`, so the object it gives back is not
# the object it was given: `m` now sits in the INSTANCE's `__dict__` and
# shadows the class from there on, permanently, for the rest of the session.
#
# PYTEST ASKS EXACTLY THE RIGHT QUESTION ONE LINE ABOVE, FOR CLASSES:
#
#     # avoid class descriptors like staticmethod/classmethod
#     if inspect.isclass(target):
#         oldval = target.__dict__.get(name, notset)
#
# `__dict__.get` rather than `getattr`, because "the type provides it" is not
# "the target had it". An instance needs the same reading for the inheritance
# reason rather than the descriptor one, and never got it.
#
# WHAT IT COST, DRIVEN. `tests/test_cross_venue_funding.py::
# test_funding_command_renders_all_venues` patches `cross_venue.CROSS_VENUE`
# — the module singleton — on `states_for`. Correct code; its undo left a
# bound method in `CROSS_VENUE.__dict__`. From then on every CLASS-level plant
# of that name was silently ignored FOR THE SINGLETON, and
# `test_the_funding_card_says_which_venues_it_read.py::TestTheHandlerIsWired`
# plants exactly that way while `_cmd_funding` reads `CROSS_VENUE` — so the
# plant never ran, the real reader fetched, and two tests spent the rest of
# their life asserting against whatever bybit and hyperliquid answered over
# the network. `ci_test_gate`'s flake filter re-ran each one alone, watched it
# pass, and filed it "passes alone (flaky/order-dependent)" on every run.
#
# Containment in the harness rather than a rule each test remembers — the
# reason the three fixtures below give, and the reason this one is DERIVED
# rather than a list of singletons to scrub after each test. A list is what
# `_STATE_GLOBS` above calls "the failure mode of an allowlist", and the
# singleton somebody patches tomorrow is always the one missing from it.
#
# The correction is narrow on purpose: it fires only when the patch CREATED an
# entry that was not in the target's own `__dict__` before, so a real instance
# attribute is still restored to its old value and a property (whose setter
# writes no instance attribute) is left alone. It carries no `isclass` or
# `ismodule` branch, and the mutation round is why: a class's `__dict__` is a
# mappingproxy, so the reading already declines it; and for a module the
# correction is a no-op — a name absent from `vars(mod)` is absent from
# `getattr` too, so pytest already recorded `notset` — except on a PEP-562
# `__getattr__` module, where deleting is the correct restore and re-setting
# would materialise a lazy attribute for good. Both branches survived every
# mutation, which is the round saying they claimed checks they did not make.
_MONKEYPATCH_SHAPE_HINT = (
    "tests/conftest.py corrects pytest's monkeypatch undo so it cannot leave a "
    "shadowing instance attribute behind (see the comment above "
    "_install_an_honest_monkeypatch_undo). That correction reads _pytest."
    "monkeypatch internals — MonkeyPatch.setattr, MonkeyPatch._setattr, "
    "notset, derive_importpath — and this pytest does not have the shape it "
    "expects.\n\nThis is NOT a pass: without it, a test that patches a module "
    "singleton silently shadows the class for the rest of the session, and the "
    "gate's flake filter files the result as order-dependent and ignores it. "
    "Re-read the correction against this pytest before running the suite."
)


def _own_dict_has(obj, attr):
    """True / False / None. `None` is 'this object has no instance __dict__ to
    read' — `__slots__`, a C type, and (the case that matters here) a CLASS,
    whose `__dict__` is a mappingproxy rather than a dict. Nothing measured,
    so nothing corrected: that is why the correction below carries no
    `inspect.isclass` branch. Driven both ways in the guard, because a branch
    no input can reach is a claim that there is a check."""
    d = getattr(obj, "__dict__", None)
    if not isinstance(d, dict):
        return None
    return attr in d


def _install_an_honest_monkeypatch_undo() -> None:
    import functools

    from _pytest.monkeypatch import MonkeyPatch, derive_importpath, notset

    if getattr(MonkeyPatch.setattr, "_runeclaw_honest_undo", False):
        return                                  # already installed this session

    real_setattr = MonkeyPatch.setattr

    def _target_of(target, name, value, raising):
        """(object, attr) this patch will write to, or (None, None) — which
        covers every argument shape pytest is about to reject itself."""
        try:
            if value is notset:
                if not isinstance(target, str):
                    return None, None           # pytest raises; not ours to pre-empt
                attr, obj = derive_importpath(target, raising)
            else:
                obj, attr = target, name
            return (obj, attr) if isinstance(attr, str) else (None, None)
        except Exception:
            return None, None

    @functools.wraps(real_setattr)
    def setattr_(self, target, name, value=notset, raising=True):
        obj, attr = _target_of(target, name, value, raising)
        had = _own_dict_has(obj, attr) if obj is not None else None
        real_setattr(self, target, name, value, raising)
        # `real_setattr` either raised (we are not here) or appended exactly
        # one entry, for this target — so `[-1]` is ours. The SELF-TEST below
        # proves that against the installed pytest rather than asserting it.
        if had is False and _own_dict_has(obj, attr) is True:
            # It was not on the instance and it is now: this patch created the
            # shadow, so undo must DELETE it rather than write the class's
            # value onto the instance.
            recorded_obj, recorded_attr, _old = self._setattr[-1]
            self._setattr[-1] = (recorded_obj, recorded_attr, notset)

    setattr_._runeclaw_honest_undo = True
    MonkeyPatch.setattr = setattr_
    _prove_the_undo_is_honest(MonkeyPatch)


class _Inherits:
    """A throwaway with its only method on the class — the shape the defect
    needs, and the shape of every module-level singleton in this tree."""

    def m(self):
        return "class"


def _prove_the_undo_is_honest(MonkeyPatch) -> None:
    """DRIVE the correction once, at configure time, against the pytest that
    is actually installed — in BOTH directions.

    The wrapper reads `MonkeyPatch._setattr` and rewrites its last entry, and
    nothing else in this file checks that pytest still keeps its undo stack
    that way. A version that did not would leave the wrapper installed and
    correcting nothing — a containment reporting success over the leak it
    exists to prevent, which is the shape `ruff_gate.check_version` separates
    CANNOT CHECK from PASSED for. So it is measured, not assumed.

    BOTH directions, because one is not a measurement of the other and the
    second is the more expensive to get wrong. An undo that DELETED
    unconditionally would pass the shadow check and quietly destroy every
    real instance attribute a test patches, suite-wide.
    """
    # 1. A name that lives on the CLASS must not be left on the instance.
    probe = _Inherits()
    mp = MonkeyPatch()
    mp.setattr(probe, "m", lambda: "stub")
    if probe.m() != "stub":
        raise RuntimeError("monkeypatch.setattr did not take on a plain object")
    mp.undo()
    if "m" in vars(probe):
        raise RuntimeError(
            "undo left a shadowing instance attribute behind: the correction "
            "is installed and did nothing")
    if probe.m() != "class":
        raise RuntimeError("undo did not restore the class's own attribute")

    # 2. A name that really WAS on the instance must be handed back, not
    #    deleted. The correction is narrow or it is a second defect.
    own = _Inherits()
    own.m = lambda: "the instance's own"
    mp = MonkeyPatch()
    mp.setattr(own, "m", lambda: "stub")
    mp.undo()
    if "m" not in vars(own) or own.m() != "the instance's own":
        raise RuntimeError(
            "undo deleted an instance attribute that was there before it: the "
            "correction is wider than the shadow it exists to remove")


# ── NO TEST REACHES A VENUE ──────────────────────────────────────────
#
# A TEST THAT LOSES ITS STUB BECOMES A VENUE READ, AND THE GATE IS BUILT TO
# FORGIVE THAT EXACT SIGNATURE. `tests/test_scan_reads_the_executors_record.py`
# stubs `ss._closed_trades_file` and asserts about the closed-trade record;
# further into the same `_fetch_live_exchange_data` a real
# `ccxt_sync.bitget({...})` is built and `fetch_balance` is called against
# api.bitget.com, three times with its retries. All eight of that file's tests
# passed, because the one field that read feeds — `equity` — is asserted by
# none of them and the read sits inside a broad `except`. Driven over the whole
# suite, twelve tests in four files reached six hosts: api.bitget.com,
# api.bybit.com and the three news feeds `_refresh_news_radar` pulls.
#
# NOT ONE OF THE TWELVE ASSERTS AGAINST A VENUE — every one is a stub that was
# never made, which is the quiet half. A test that asserts against a live venue
# goes red the first time the venue disagrees; a test that merely reaches one is
# slow, nondeterministic and GREEN. And when it does go red, `ci_test_gate`'s
# flake filter re-runs it alone, the venue answers that time, and the result is
# filed `~ passes alone (flaky/order-dependent)` — the same forgiveness that hid
# the monkeypatch leak above, arriving through the network instead of through
# module state.
#
# SO THE CONNECT IS REFUSED AND THE REFUSAL IS ORDINARY. The code under test
# sees ECONNREFUSED, which is the state every venue reader here is written to
# handle, so the test goes on exercising the path it meant to — deterministically
# and in microseconds rather than a network round trip. The harness records the
# attempt and the TEARDOWN is where it is said, because the broad `except` in
# the code under test would otherwise swallow the only evidence there is. A
# `BaseException` would escape those handlers, and it would also change the
# control flow of the code being tested, which is a different test.
#
# THE READING IS FOUR WORDS AND `not-ip` IS A MEASUREMENT, NOT A PASS. A socket
# whose family is neither AF_INET nor AF_INET6 is not an IP connect at all —
# AF_UNIX, AF_NETLINK — so nothing about a venue can be claimed of it and
# nothing is refused. `unreadable` is an IP connect whose address this reading
# cannot place, and it is REFUSED with a sentence of its own: reading it as
# loopback would be the failed-read-as-allowed shape, on the one gate whose
# whole job is to refuse.
#
# WHAT IT DOES NOT COVER, stated because a gate whose coverage is overstated is
# the failure this repo spends most of its guard tests preventing. DNS is
# untouched — `getaddrinfo` crosses no socket, so a name still resolves and only
# the connect is refused, which is the right chokepoint because a resolution
# that never connects reads nothing. A SUBPROCESS has its own interpreter and
# its own unpatched `socket.socket`, so a test that shells out reaches whatever
# it likes. Connectionless UDP (`sendto` with no connect) is not covered either;
# the tree has no `SOCK_DGRAM` at all today, driven rather than assumed.
#
# THE DOOR IS A WHOLE-RUN DECISION, the shape `_OVERRIDE_ENV` above already
# takes: `RUNECLAW_ALLOW_TEST_NETWORK=1` runs the suite against the network on
# purpose. It SAYS SO at configure, because a containment that is present and
# refusing nothing is a containment reporting success over the leak it exists to
# prevent. There is deliberately no per-test marker: no test in this tree needs
# the network, and a marker nothing uses is a door painted on a wall.
_NETWORK_OVERRIDE_ENV = "RUNECLAW_ALLOW_TEST_NETWORK"

#: Names that mean loopback without a resolver. Resolving inside the guard
#: would be the network read the guard exists to refuse, so the vocabulary is
#: closed and an unknown NAME is refused — which is the loud direction: a false
#: accusation names the host it refused, where a false allow is a venue read.
_LOOPBACK_NAMES = frozenset({
    "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback",
})

#: THE PROXY IS THE NETWORK, AND `local` WAS A MEASUREMENT OF THE ADDRESS.
#:
#: This containment shipped reading `127.0.0.1` as loopback and allowing it,
#: which is right for a test's own bound socket and WRONG for a box whose
#: `HTTPS_PROXY` is `http://127.0.0.1:33283` — every venue read there connects
#: to loopback, is allowed, and leaves the machine through the proxy. So the
#: measurement that scoped the slice which introduced this file was taken
#: through a hole in it: driven here it found twelve tests and eighty-five
#: connects (the ones that go by raw IP, bypassing the proxy), and the same
#: commit in CI — no proxy, direct connects — found SEVENTY-FOUR tests.
#:
#: A gate whose coverage depends on the host's proxy configuration is a gate
#: whose coverage is overstated, which is the failure this repo spends its
#: guard tests preventing. The proxy endpoint is read ONCE, from the
#: environment, and a connect to it is `proxy` — refused, with a word of its
#: own, because "you reached the network through 127.0.0.1" and "you talked to
#: your own test server" are different facts and only one of them is allowed.
_PROXY_ENV = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
              "ALL_PROXY", "all_proxy")


def _proxy_endpoints() -> frozenset:
    """Every (host, port) this box's proxy variables name. Read once.

    Malformed values are SKIPPED rather than raising: a proxy variable nobody
    can parse is not a reason to refuse the whole suite, and the connect it
    would have covered is still judged by the address rules below.
    """
    import os
    import urllib.parse

    out = set()
    for name in _PROXY_ENV:
        raw = (os.environ.get(name) or "").strip()
        if not raw:
            continue
        if "://" not in raw:
            raw = "http://" + raw
        try:
            u = urllib.parse.urlparse(raw)
            host, port = u.hostname, u.port
        except ValueError:
            continue
        if not host:
            continue
        out.add((host.lower(), port if port else (443 if u.scheme == "https" else 80)))
    return frozenset(out)


_PROXIES = _proxy_endpoints()

#: Test FILES that reach the network today. A RATCHET, not a permission slip:
#: a file NOT listed here that makes an outbound connect is a hard failure.
#:
#: WHY A BACKLOG AND NOT A SWEEP. This containment shipped enforcing hard on a
#: measurement of twelve tests, taken on a box whose `HTTPS_PROXY` is loopback
#: — so it had been reading every proxied venue read as "your own test server"
#: and allowing it. With the proxy read correctly, the true number is what CI
#: had been saying all along, and stubbing that many seams across that many
#: files in one commit is the wholesale conversion CLAUDE.md refuses.
#:
#: WHY BY FILE AND NOT BY NODEID, and this is a stated limit rather than a
#: convenience: driven in CI, 60 of the 74 tests that reached the network
#: PASSED when re-run alone. The set is order-dependent, so a nodeid baseline
#: would churn run to run and its stale half would be a flake generator. A
#: file is the stable unit.
#:
#: WHAT IS ENFORCED, AND WHAT IS NOT. GROWTH is enforced and is the direction
#: that matters: a new file reaching a venue fails, loudly, by name. The STALE
#: direction — a listed file that no longer reaches anything — is NOT enforced
#: here, for the order-dependence above, and `scripts/network_reach_gate.py`
#: is where a human re-measures it deliberately -- one full run with
#: RUNECLAW_REACH_REPORT set, then `--write` to re-record. A gate whose
#: coverage is overstated is the failure this repo is organised around, so the
#: limit is written down rather than left to be discovered.
#:
#: FOR ONE COMMIT THAT SENTENCE NAMED A SCRIPT THAT DID NOT EXIST, which is
#: the `/vault` hint shape pointed at a code comment: a claim about a remedy
#: nobody built, which the next reader trusts because the comment is right
#: about everything else. `tests/test_the_reach_baseline_can_be_re_measured.py`
#: pins it both ways -- the comment names the script, the script is there, and
#: it RUNS, because a file that exists and raises on import is the same thing
#: one layer down.
_REACH_BASELINE_FILE = pathlib.Path(__file__).with_name(
    "network_reach_baseline.txt")


def _reach_baseline() -> frozenset:
    """The baselined files, or an EMPTY set the caller is told about.

    An unreadable baseline is not an empty one: the caller below treats the
    empty set as "everything is new", which fails closed and loudly rather
    than acquitting the whole suite from a file nobody could read.
    """
    try:
        text = _REACH_BASELINE_FILE.read_text(encoding="utf-8")
    except OSError:
        return frozenset()
    return frozenset(
        line.strip() for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#"))


_REACH_BASELINED = _reach_baseline()


def _reach_file(nodeid) -> str:
    """The file half of a nodeid, which is what the baseline is keyed on."""
    return (nodeid or "").split("::", 1)[0]

#: The three words that mean "this connect leaves the machine". `local` and
#: `not-ip` are allowed; `unreadable` is refused because reading an address
#: nobody could place as loopback is the failed-read-as-allowed shape on the
#: one gate whose whole job is to refuse.
_REFUSED_WORDS = frozenset({"remote", "unreadable", "proxy"})

_NO_VENUE_SHAPE_HINT = (
    "tests/conftest.py refuses every non-loopback connect the suite makes (see "
    "the comment above _refuse_outbound_connections), and the install DRIVES "
    "that refusal in both directions before the first test runs. One of those "
    "two drives did not answer what it must.\n\n"
    "This is NOT a pass: without the refusal, a test that loses a stub reaches "
    "a live venue, asserts against whatever it answered, and the gate's flake "
    "filter files the result as order-dependent."
)


def _outbound_verdict(family, address):
    """One connect, in one of four words, plus what to print.

    ``("not-ip"|"local", host, port)`` is allowed; ``("remote"|"unreadable",
    …)`` is refused. ``port`` is ``-1`` where no port could be read — an
    absence, printed as an absence, never as port zero.
    """
    import ipaddress
    import socket as _socket

    if family not in (_socket.AF_INET, _socket.AF_INET6):
        return "not-ip", "", -1

    seq = address if isinstance(address, (tuple, list)) else ()
    host = seq[0] if len(seq) > 0 else None
    port = -1
    if len(seq) > 1:
        try:
            port = int(seq[1])
        except (TypeError, ValueError):
            port = -1
    if isinstance(host, (bytes, bytearray)):
        try:
            host = bytes(host).decode("ascii")
        except UnicodeDecodeError:
            host = None
    if not isinstance(host, str) or not host:
        return "unreadable", f"<{type(address).__name__}>", port

    # A SCOPE ID IS READ BY `ipaddress` ITSELF, and the line that used to strip
    # it here was a claim that there is a check: driven, `ip_address("::1%lo")`
    # parses and answers `is_loopback` True, so a mutation that removed the
    # strip changed no verdict on any input a socket can produce. It is gone,
    # and the property is driven in the guard instead — so the day that
    # changes, a test fails rather than this quietly starting to refuse `::1`
    # on a machine that spells its loopback with an interface.
    # THE PROXY IS ASKED BEFORE LOOPBACK IS, because on this box the proxy IS
    # loopback and the loopback answer would win. A connect to the endpoint
    # `HTTPS_PROXY` names leaves the machine by construction, whatever its
    # address looks like.
    if (host.lower(), port) in _PROXIES:
        return "proxy", host, port
    if host.lower() in _LOOPBACK_NAMES:
        return "local", host, port
    try:
        if ipaddress.ip_address(host).is_loopback:
            return "local", host, port
    except ValueError:
        pass
    return "remote", host, port


class _OutboundLedger:
    """Every refused connect, stamped with the test that was running.

    The stamp is taken at CONNECT time from `pytest_runtest_logstart` /
    `logfinish`, never at report time. `pytest_runtest_teardown` runs ALONGSIDE
    the hook that invokes the fixture finalizers, so a snapshot taken there is
    taken before them and attributes every artefact to the NEXT test — the
    mis-attribution the monkeypatch probe above hit, and the reason this does
    not ask "what is running now?" when it comes to report.
    """

    def __init__(self):
        self.rows = []
        self.nodeid = None
        self.baselined = {}
        #: Every test FILE that made a refused connect this run, baselined or
        #: not. The verdicts above do not read it -- it exists so a deliberate
        #: re-measure can see the STALE half of the baseline, which the
        #: per-run summary refuses to name on purpose.
        self.reached = set()

    def note(self, word, host, port, call):
        nodeid, how, thread = _connect_origin(self.nodeid)
        self.rows.append(_Reach(nodeid, how, thread, word, host, port, call))

    def drain(self, nodeid):
        mine = [r for r in self.rows if r.nodeid == nodeid]
        if mine:
            self.rows = [r for r in self.rows if r.nodeid != nodeid]
        return mine

    def drain_all(self):
        rows, self.rows = self.rows, []
        return rows

    def note_baselined(self, nodeid, n):
        """Count a refused connect from a file the baseline already holds."""
        self.baselined[nodeid] = self.baselined.get(nodeid, 0) + n

    def note_reached(self, nodeid):
        """Record the FILE, for the re-measure report and nothing else."""
        self.reached.add(_reach_file(nodeid))

    def baselined_summary(self):
        """(tests, connects, files), or None when the backlog was untouched."""
        if not self.baselined:
            return None
        return (len(self.baselined), sum(self.baselined.values()),
                len({_reach_file(n) for n in self.baselined}))


_OUTBOUND = _OutboundLedger()


#: WHO is connecting, which the ledger above was never careful about.
#:
#: Its docstring is careful about WHEN the stamp is taken and says why. The
#: stamp itself is `_OUTBOUND.nodeid` read at connect time -- right for the
#: test's own code, which runs on the main thread, and WRONG for a thread that
#: outlives it. `bot/utils/website_sync.py` alone has six
#: `sync_*_in_background` spawners, each a `threading.Thread(daemon=True)`, so
#: a sync started by test A does its HTTP while pytest is already on test C and
#: the ledger named C.
#:
#: Driven on 2026-09-18 that named FOURTEEN tests across fourteen unrelated
#: files -- four of them pure SOURCE SCANS, which cannot reach a socket at all
#: -- and the run before it named a near-disjoint THIRTEEN, differing even in
#: which parametrization of one test was accused. A checker with a blind spot
#: manufactures exactly the accusation it exists to prevent, and the gate's
#: flake filter forgave every one of them, because re-running a test alone
#: starts no thread. `scripts/ci_test_gate.py` records this same module hiding
#: behind this same filter a month earlier, through a different door.
#:
#: So a thread carries the nodeid that was current when it was STARTED, and the
#: connect is attributed THERE -- which is also the seam a reader has to stub.
#: What this cannot see is stated rather than guessed at: a thread started by C
#: code or by `_thread.start_new_thread` never passes `Thread.start`, and a
#: `Thread` subclass whose `start` does not call `super().start()` does not
#: either. Both come out `unattributed`, which names the THREAD and no test,
#: because an unattributable reach is a measurement and a wrong test name is
#: not.
_THREAD_ORIGIN = "_runeclaw_reach_origin"


class _Reach(typing.NamedTuple):
    """One refused connect. NAMED, because positions are how readers drift.

    This row grew `how` and `thread` when the attribution above was fixed, and
    the six readers that indexed it positionally all broke at once -- each of
    them asserting a POSITION where it meant a field. A tuple subclass keeps
    every existing unpack working and gives the next field somewhere to go
    without moving anything a reader already reads.
    """

    nodeid: object          # the test this is attributed to, or None
    how: str                # "test" | "thread" | "unattributed"
    thread: str             # the thread that made the connect, by name
    word: str               # the verdict: remote | proxy | unreadable
    host: str
    port: int
    call: str               # "connect" | "connect_ex"


def _stamp_thread_origins() -> None:
    """Make every `Thread.start` remember which test started it."""
    if getattr(threading.Thread.start, "_runeclaw_stamps_origin", False):
        return                                  # already installed this session
    real_start = threading.Thread.start

    def start(self):
        setattr(self, _THREAD_ORIGIN, _OUTBOUND.nodeid)
        return real_start(self)

    start._runeclaw_stamps_origin = True
    threading.Thread.start = start


def _connect_origin(nodeid):
    """(nodeid, how, thread-name) for the connect happening right now.

    `nodeid` is the asking LEDGER's own stamp, not the module singleton's. The
    first draft read `_OUTBOUND.nodeid` here and the two `TestTheLedger` cases
    -- which build a ledger of their own -- failed immediately: a second
    instance could never be stamped, because the instance method was reading a
    global. The thread stamp below is still the singleton's, and that is not
    the same coupling: `Thread.start` is patched once for the session, so there
    is exactly one ledger a running thread could have been started under.
    """
    cur = threading.current_thread()
    if cur is threading.main_thread():
        return nodeid, "test", cur.name
    if hasattr(cur, _THREAD_ORIGIN):
        return getattr(cur, _THREAD_ORIGIN), "thread", cur.name
    return None, "unattributed", cur.name


class _RefusedOutbound(ConnectionRefusedError):
    """What the code under test sees.

    An ORDINARY refused connection, deliberately: every venue reader in this
    tree already handles one, so the test keeps exercising its own path and the
    harness — not the exception — is what reports the reach.
    """


def _outbound_row_line(word, host, port, call):
    where = f"{host}:{port}" if port >= 0 else host
    if call != "connect":
        where = f"{where}  ({call})"
    if word == "unreadable":
        return (f"    {where}  — an address this reading could not place, so it "
                f"was refused rather than read as loopback")
    return f"    {where}"


def _origin_note(rows):
    """What to say about WHO connected, or "" when it was the test itself.

    Pure, and separate from the sentence below, because the two answer
    different questions and only one of them has ever been wrong: the rows are
    a reading of what was refused, and this is a reading of whose code did it.
    """
    # THREE cases, not two, and the third was found by planning this slice's
    # mutation round rather than by running it. A thread started during
    # COLLECTION or in a session fixture DOES pass `Thread.start`, so it
    # carries a stamp -- and the stamp is None, because no test was running.
    # The first draft said "that this test started" under a header reading
    # `<outside any test>`: two contradictory claims in one message, which is
    # this slice's own subject rebuilt inside the cure for it.
    #
    # It is also NOT `unattributed`. There the harness never saw the thread
    # start, which is a gap in the stamp's coverage; here the stamp worked and
    # there is simply no test to name. Different facts, different sentences.
    named = sorted({r.thread for r in rows if r.how == "thread" and r.nodeid})
    anon = sorted({r.thread for r in rows if r.how == "thread" and not r.nodeid})
    unattributed = sorted({r.thread for r in rows if r.how == "unattributed"})
    note = ""
    if named:
        which = ", ".join(named)
        note += (
            f"\n  Made on a BACKGROUND THREAD ({which}) that this test started.\n"
            "  A daemon thread outlives the test, so the connect can land while a\n"
            "  LATER test is running — it is recorded against the test that\n"
            "  STARTED it, because that is the seam to stub, and naming whichever\n"
            "  test happened to be running is how fourteen innocent tests were\n"
            "  accused on 2026-09-18.\n"
        )
    if anon:
        which = ", ".join(anon)
        note += (
            f"\n  Made on a BACKGROUND THREAD ({which}) started while NO test was\n"
            "  running — during collection, or from a session-scoped fixture. The\n"
            "  harness saw it start; there is simply no test to name for it.\n"
        )
    if unattributed:
        which = ", ".join(unattributed)
        note += (
            f"\n  Made on a thread ({which}) this harness did not see start, so\n"
            "  NO test is named for it: an unattributable reach is a measurement\n"
            "  and a wrong test name is not.\n"
        )
    return note


def _reached_the_network_text(nodeid, rows):
    """The whole sentence, pure, so it can be driven without a suite."""
    where = "\n".join(_outbound_row_line(r.word, r.host, r.port, r.call)
                      for r in rows)
    plural = "" if len(rows) == 1 else "s"
    return (
        f"{nodeid} reached the network.\n\n"
        f"  {len(rows)} refused connect{plural}:\n{where}\n"
        f"{_origin_note(rows)}\n"
        "A test that reaches a venue is a test asserting against whatever that\n"
        "venue answered — and when its stub is the thing that went missing, the\n"
        "assertion still passes, so this line is the only evidence there is. The\n"
        "connect was refused: the code under test saw an ordinary ECONNREFUSED,\n"
        "which is the state it is written to handle.\n\n"
        "Stub the seam the test reaches through. To run the suite against the\n"
        f"real network on purpose, set {_NETWORK_OVERRIDE_ENV}=1."
    )


def _refuse_outbound_connections() -> None:
    import errno
    import socket as _socket

    if getattr(_socket.socket.connect, "_runeclaw_no_venue", False):
        return                                  # already installed this session

    real_connect = _socket.socket.connect
    real_connect_ex = _socket.socket.connect_ex

    def _refused(sock, address, call):
        """The errno to answer with, or None to call through."""
        word, host, port = _outbound_verdict(sock.family, address)
        if word not in _REFUSED_WORDS:
            return None, host, port
        _OUTBOUND.note(word, host, port, call)
        return errno.ECONNREFUSED, host, port

    def connect(self, address):
        rc, host, port = _refused(self, address, "connect")
        if rc is not None:
            raise _RefusedOutbound(
                rc, f"refused by tests/conftest.py: no test may reach "
                    f"{host}:{port}")
        return real_connect(self, address)

    def connect_ex(self, address):
        # `connect_ex` ANSWERS an errno where `connect` raises one, and the
        # emulation has to match or a caller that reads the return value gets a
        # traceback from a call that documents itself as never raising.
        rc, _host, _port = _refused(self, address, "connect_ex")
        if rc is not None:
            return rc
        return real_connect_ex(self, address)

    connect._runeclaw_no_venue = True
    connect_ex._runeclaw_no_venue = True
    _socket.socket.connect = connect
    _socket.socket.connect_ex = connect_ex
    _stamp_thread_origins()
    _attribute_scan_lane_jobs()
    _prove_the_refusal_is_honest(_socket)


def _attribute_scan_lane_jobs() -> None:
    """Charge a scan-lane connect to the test that submitted the job.

    ``runeclaw-scan-lane`` is one daemon for the whole process. The stamp
    taken at ``Thread.start`` names whichever test submitted the first job,
    and every later job's connect is then reported against that file — a
    file that mocked its scan and opened nothing. The seam to stub is the
    test that submitted the job.

    The worker's origin is replaced when the job starts and left in place,
    so a connect that lands after the job returns is still that job's. A
    one-shot thread (``sync_*_in_background``) keeps the stamp it took at
    ``Thread.start``. This is only the shared lane.
    """
    from bot.core.scan_lane import ScanLane

    if getattr(ScanLane.run, "_runeclaw_attributes_jobs", False):
        return
    real_run = ScanLane.run

    async def run(self, factory):
        origin = _OUTBOUND.nodeid

        async def _stamped():
            setattr(threading.current_thread(), _THREAD_ORIGIN, origin)
            return await factory()

        return await real_run(self, _stamped)

    run._runeclaw_attributes_jobs = True
    ScanLane.run = run


def _prove_the_refusal_is_honest(_socket) -> None:
    """DRIVE the refusal once, against the socket module that is really there.

    BOTH DIRECTIONS, and the second is the expensive one. A rule that refused
    everything passes the first check and takes down every test that runs a
    local server — including the aiohttp test server `test_networth_gateway`
    stands up — so the loopback connect is made for real and required to land.
    """
    probe = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    try:
        # RFC 5737 documentation space. It is never reached: the refusal
        # answers before the real connect is called.
        probe.connect(("198.51.100.1", 9))
    except _RefusedOutbound:
        pass
    except Exception as exc:                      # noqa: BLE001 - reported below
        raise RuntimeError(
            f"a non-loopback connect raised {type(exc).__name__} rather than "
            f"the refusal: {exc}") from exc
    else:
        raise RuntimeError(
            "the refusal is installed and let a non-loopback connect through")
    finally:
        probe.close()
    if not _OUTBOUND.drain_all():
        raise RuntimeError("the refusal raised and recorded nothing")

    server = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    client = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    try:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        client.settimeout(5)
        client.connect(server.getsockname())
    except _RefusedOutbound as exc:
        raise RuntimeError(f"the refusal refused loopback: {exc}") from exc
    finally:
        client.close()
        server.close()
    if _OUTBOUND.drain_all():
        raise RuntimeError("a loopback connect was recorded as reaching a venue")


def pytest_runtest_logstart(nodeid, location):
    _OUTBOUND.nodeid = nodeid


def pytest_runtest_logfinish(nodeid, location):
    _OUTBOUND.nodeid = None


def pytest_sessionfinish(session, exitstatus):
    """The backstop, and it names the test the way the fixture does.

    Two kinds of row reach here rather than a teardown: one recorded outside any
    test (collection, a session fixture) whose stamp is None, and one recorded
    after `_no_test_reaches_a_venue` has already drained — which happens only if
    a later autouse fixture is declared ABOVE it, since finalizers run in
    reverse declaration order. Neither is a false acquittal: the connect was
    refused either way, and the stamp still says which test was running.
    """
    rows = _OUTBOUND.drain_all()
    for r in rows:
        if r.nodeid:
            _OUTBOUND.note_reached(r.nodeid)
    fresh = [r for r in rows if _reach_file(r.nodeid) not in _REACH_BASELINED]
    for nodeid in sorted({r.nodeid for r in fresh}, key=lambda n: (n is None, n)):
        mine = [r for r in fresh if r.nodeid == nodeid]
        print("\n" + _reached_the_network_text(
            nodeid or "<outside any test>", mine))
    if fresh:
        session.exitstatus = 1

    # THE BACKLOG IS PRINTED EVERY RUN, because a backlog nobody sees is a
    # backlog nobody clears. Counted, never named one by one: the list is in
    # the baseline file and repeating it here would train the reader to skip
    # the line.
    seen = _OUTBOUND.baselined_summary()
    if seen:
        tests, connects, files = seen
        print(f"\n[no-venue] {tests} baselined test(s) in {files} file(s) made "
              f"{connects} refused connect(s) — see "
              f"tests/network_reach_baseline.txt. Each is a stub that was "
              f"never made; none of them reached a venue.")

    _write_reach_report(session)


#: Where a deliberate re-measure asks for the file list. A REPORT path, never a
#: bypass: setting it changes no verdict, refuses nothing extra and allows
#: nothing extra, so it cannot weaken the containment the way a disable switch
#: could. `scripts/network_reach_gate.py` is what sets it.
_REACH_REPORT_ENV = "RUNECLAW_REACH_REPORT"


def _whole_suite_asked_for(session, root) -> bool:
    """Whether pytest was told to collect the whole tests tree.

    `config.args` is what the invocation asked for -- `['tests']` for a bare
    `pytest` (the ini's testpaths), `['tests/']` for the explicit form, and a
    file or a nodeid for anything narrower. A nodeid needs no splitting on
    `::`: it resolves to something that is not the tests directory whether the
    `::test_x` half is trimmed or not, and a split written for it would be a
    line no input can reach. A `-k`/`-m` selection is NOT visible here and
    deliberately so: it narrows what RUNS, not what was asked for, and the
    collected count beside this line is what shows it.
    """
    try:
        args = list(getattr(session.config, "args", []) or [])
    except Exception:  # noqa: BLE001 -- an unreadable config is not "whole"
        return False
    if not args:
        return False
    tests_dir = (root / "tests").resolve()
    for a in args:
        raw = str(a)
        try:
            resolved = pathlib.Path(raw)
            if not resolved.is_absolute():
                resolved = (root / raw)
            resolved = resolved.resolve()
        except OSError:
            return False
        if resolved not in (tests_dir, root.resolve()):
            return False
    return True


def _write_reach_report(session):
    """Write the files that reached, and how much of the suite was measured.

    The count travels WITH the list because a partial run measures less than
    the whole suite, so every unreached baseline row would read as stale --
    and stale is the direction that deletes real rows. The reader refuses to
    call anything stale without it.

    A report that cannot be written is said and never raised: this runs at the
    very end of a session whose verdicts are already decided, and taking the
    suite down over a file nobody can open would turn a measurement into a
    failure.
    """
    path = (os.environ.get(_REACH_REPORT_ENV) or "").strip()
    if not path:
        return
    collected = getattr(session, "testscollected", None)

    # ONLY FILES THAT EXIST, and the reading is the filesystem rather than a
    # name list. `test_no_test_reaches_a_venue.py` drives the containment
    # directly with SYNTHETIC nodeids (`tests/planted.py::test_planted`) --
    # which is the right way to measure a rule the real tree cannot reach --
    # and from the ledger's side those are indistinguishable from a real
    # file. Writing one into the baseline would record a file that does not
    # exist as reaching a venue. A list of the synthetic names would be the
    # ten-of-eleven shape; whether the path is a file is a measurement.
    root = pathlib.Path(__file__).resolve().parent.parent
    real = sorted(f for f in _OUTBOUND.reached if f and (root / f).is_file())
    dropped = sorted(f for f in _OUTBOUND.reached if f and f not in set(real))

    lines = [
        "# Written by tests/conftest.py. One test FILE per line: every file "
        "that made",
        "# a refused outbound connect this run, baselined or not. Read by "
        "scripts/network_reach_gate.py.",
        f"# collected={collected if collected is not None else 'unknown'}",
        f"# exitstatus={session.exitstatus}",
        # WAS THE WHOLE SUITE ASKED FOR? A run over one file measures one
        # file, so every other baselined file would read as stale -- and
        # stale is the direction that DELETES rows. The judgement is made
        # HERE, where the rootdir and the tests directory are known, rather
        # than leaving the reader to re-derive path semantics.
        f"# whole={'true' if _whole_suite_asked_for(session, root) else 'false'}",
    ]
    # NAMED, never silently dropped: a report that quietly discarded rows
    # would be a partial measurement printed as a whole one.
    for f in dropped:
        lines.append(f"# not-a-file (synthetic nodeid, not recorded): {f}")
    lines += real
    try:
        pathlib.Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"\n[no-venue] could not write {_REACH_REPORT_ENV}={path}: "
              f"{type(exc).__name__}: {exc}")


_AGENT_FEED_SHAPE_HINT = (
    "tests/conftest.py refuses the agent feed's BACKGROUND FLUSHER for the "
    "session. Only the thread is refused: `emit` still queues and `flush_once` "
    "still runs, which is what every test of that module drives.\n\n"
    "This is NOT a pass: a session-lived daemon that POSTs on a timer sends "
    "from whichever test happens to be running, and a reach reported against "
    "the wrong test is the defect the attribution above exists to remove."
)


def _refuse_a_background_flusher() -> None:
    """The agent feed's flusher outlives the test that queued the event.

    `AgentFeed.emit` lazily starts `agent-feed-flush`, which loops
    `sleep(FLUSH_INTERVAL_S)` then `flush_once()` FOREVER and re-queues a
    failed batch up to `MAX_RETRIES`. So one emit, in one test, POSTs
    repeatedly across the REST of the session.

    Driven on 2026-09-19 that is exactly what happened: ONE case in
    `tests/test_alert_audience.py` -- the only one in the file whose alert is
    not admin-scoped, so the only one `_dispatch` publishes to the mind-stream
    -- made 19 refused connects, and before the attribution above was fixed
    they were charged to fourteen innocent tests in fourteen unrelated files.

    ONLY THE THREAD IS REFUSED, and that is what makes it narrow rather than a
    wholesale stub. `emit` still queues, so `pending()` reads what it read;
    `flush_once` still runs, and every test of this module already drives it
    directly on an `AgentFeed()` of its own -- the module split it out "for
    tests" and says so. Nothing about the feed becomes untestable. What stops
    is a background sender no test controls and no test asked for.
    """
    from bot.core import agent_feed

    if getattr(agent_feed.AgentFeed._ensure_flusher,
               "_runeclaw_no_flusher", False):
        return                                  # already installed this session

    def _ensure_flusher(self) -> None:
        return

    _ensure_flusher._runeclaw_no_flusher = True
    agent_feed.AgentFeed._ensure_flusher = _ensure_flusher

    # DRIVEN, not asserted: a containment that is installed and containing
    # nothing reports success over the leak it exists to prevent, which is
    # `ruff_gate.check_version`'s CANNOT-CHECK distinction one harness over.
    probe = agent_feed.AgentFeed()
    probe.emit("info", "conftest self-test")
    if probe.pending() != 1:
        raise RuntimeError("emit stopped queueing: the refusal is too wide")
    if probe._flusher is not None:
        raise RuntimeError("a flusher thread started anyway")


def _register_module_timings(config) -> None:
    """Record per-file durations only when the gate asked for the file.

    An ordinary pytest does not set the variable, and this function then
    does nothing. The gate's shadow run and its serial run both set it.

    Several tests call ``pytest_configure(None)`` to drive the refusals
    that follow this call. Those callers have no plugin manager. Timings
    are the gate's bookkeeping, not part of a refusal, so a missing
    manager skips only this registration. A real pytest always passes a
    Config, and this still runs first.
    """
    path = os.environ.get("RUNECLAW_MODULE_TIMINGS", "").strip()
    manager = getattr(config, "pluginmanager", None)
    if not path or manager is None:
        return
    from tests.module_timings import ModuleTimings
    manager.register(ModuleTimings(path), "runeclaw_module_timings")


def _point_a_worker_at_its_own_state() -> None:
    """One state root per xdist worker, before any test module is imported.

    ``bot/db/models.py`` calls ``init_db()`` at import, and every worker
    collects the whole suite, so every worker opens the same sqlite file at
    the same moment. The second one raises ``database is locked``, collection
    differs between workers, and the run ends before a test executes. A
    duration of that run is not a measurement of the suite.

    The root stays inside the checkout (``data/`` is gitignored) so a path
    the suite requires to live under the repo still does. ``DB_PATH`` is set
    here, at import, because ``models`` reads it once while the module loads
    and a later assignment does not move it. A process that is not a worker
    leaves both variables alone: the serial gate is the required check, and
    its paths stay the ones the rest of the suite pins.
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER", "").strip()
    if not worker or os.environ.get("RUNECLAW_TEST_STATE_ROOT", "").strip():
        return
    root = pathlib.Path(__file__).resolve().parent.parent / "data" / "xdist" / worker
    (root / "data").mkdir(parents=True, exist_ok=True)
    os.environ["RUNECLAW_TEST_STATE_ROOT"] = str(root)
    os.environ["DB_PATH"] = str(root / "data" / "runeclaw.db")


_point_a_worker_at_its_own_state()


def _install_xdist_worker_state_root() -> None:
    """Redirect ``state_path`` at the worker root set above.

    Import-time bindings (``PATH = state_path("data/…")``) happen when the
    test module is collected, which is after ``pytest_configure``. Replacing
    the function here is early enough for those bindings and late enough that
    a serial run, which never sets the variable, still calls the original.
    ``repo_path`` is not touched: a seed is a file the repository ships.
    """
    root = os.environ.get("RUNECLAW_TEST_STATE_ROOT", "").strip()
    worker = os.environ.get("PYTEST_XDIST_WORKER", "").strip()
    if not root or not worker:
        return
    import bot.utils.paths as paths

    base = pathlib.Path(root)

    def state_path(relative: str) -> pathlib.Path:
        p = pathlib.Path(relative).expanduser()
        return p if p.is_absolute() else (base / p)

    def env_state_path(env_var: str, default_relative: str) -> pathlib.Path:
        raw = (os.environ.get(env_var) or "").strip()
        return state_path(raw or default_relative)

    paths.state_path = state_path
    paths.env_state_path = env_state_path


def _runtime_state_path(rel: str) -> str:
    """Where ``_clean_runtime_state`` deletes ``rel``.

    A worker's files live under its own root. Cleaning the checkout's
    ``data/`` from every worker at once is the shared-file race the root
    exists to avoid. A serial run has no root, and the path stays the
    relative one the fixture has always used.
    """
    root = os.environ.get("RUNECLAW_TEST_STATE_ROOT", "").strip()
    if not root:
        return rel
    return str(pathlib.Path(root) / rel)


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config, log):
    """Replace xdist's loadfile scheduler with one that prefetches a file.

    xdist's own hook is ``trylast`` and the spec is ``firstresult``, so a
    scheduler returned here is the one the controller uses. Any other
    ``--dist`` is xdist's. ``optionalhook`` is what keeps a serial run — which
    does not install pytest-xdist and so has no such spec — from warning.
    The hook runs only when xdist asks for a scheduler.
    """
    try:
        dist = config.getoption("dist")
    except (AttributeError, ValueError):
        return None
    if dist != "loadfile":
        return None
    from tests.xdist_loadfile import prefetching_loadfile_scheduler
    return prefetching_loadfile_scheduler()(config, log)


def pytest_configure(config):
    _register_module_timings(config)
    _refuse_a_live_store()
    _install_xdist_worker_state_root()
    try:
        _refuse_a_background_flusher()
    except Exception as exc:
        raise pytest.UsageError(
            f"{_AGENT_FEED_SHAPE_HINT}\n\n  {type(exc).__name__}: {exc}") from exc
    try:
        _install_an_honest_monkeypatch_undo()
    except Exception as exc:
        raise pytest.UsageError(
            f"{_MONKEYPATCH_SHAPE_HINT}\n\n  {type(exc).__name__}: {exc}") from exc
    if os.environ.get(_NETWORK_OVERRIDE_ENV):
        # SAID, not assumed. A containment switched off in silence is a
        # containment reporting success over the leak it exists to prevent.
        print(f"\n[conftest] {_NETWORK_OVERRIDE_ENV} is set: outbound connects "
              f"are NOT refused, and a test that reaches a venue will not be "
              f"reported.")
        return
    try:
        _refuse_outbound_connections()
    except Exception as exc:
        raise pytest.UsageError(
            f"{_NO_VENUE_SHAPE_HINT}\n\n  {type(exc).__name__}: {exc}") from exc


def _clean_runtime_state() -> None:
    for f in _STATE_FILES:
        try:
            os.remove(_runtime_state_path(f))
        except FileNotFoundError:
            pass
    for pattern in _STATE_GLOBS:
        for f in glob.glob(_runtime_state_path(pattern)):
            try:
                os.remove(f)
            except FileNotFoundError:
                pass
    for d in _STATE_DIRS:
        shutil.rmtree(_runtime_state_path(d), ignore_errors=True)


@pytest.fixture(autouse=True)
def _no_test_reaches_a_venue(request):
    """Say, at teardown, that this test reached the network.

    DECLARED FIRST AMONG THE AUTOUSE FIXTURES ON PURPOSE. Same-scope autouse
    fixtures set up in declaration order and finalize in reverse, so this one
    tears down LAST and sees a connect made in any other fixture's teardown.
    The teardown is also where the report has to be: the venue readers in this
    tree catch broadly, so by the time the test body's assertions run the
    exception is gone and the ledger is the only witness left.
    """
    yield
    rows = _OUTBOUND.drain(request.node.nodeid)
    if not rows:
        return
    # Recorded BEFORE the verdict, and in both branches: a report that only
    # saw the failing half would report every baselined file as stale, which
    # is the direction that DELETES real rows.
    _OUTBOUND.note_reached(request.node.nodeid)
    if _reach_file(request.node.nodeid) in _REACH_BASELINED:
        # Recorded, counted at session end, and NOT failed: a baselined file is
        # a backlog entry, not a pass. The connect was still refused, so the
        # test drove its own path against ECONNREFUSED rather than a venue.
        _OUTBOUND.note_baselined(request.node.nodeid, len(rows))
        return
    pytest.fail(_reached_the_network_text(request.node.nodeid, rows),
                pytrace=False)


@pytest.fixture(autouse=True)
def _clean_combined_state():
    """Remove runtime state files before and after each test, preventing
    cross-test state contamination (originally C2-34 for combined_state.json;
    extended to live_positions / closed_trades / risk_state / portfolio_* /
    learning to fix the broader test-isolation failures)."""
    _clean_runtime_state()
    yield
    _clean_runtime_state()


#: BacktestEngine.__init__ forces these OFF process-wide — deliberately, and
#: asserted by tests/test_backtest_flag_restore.py: they are fitted on the
#: bot's whole closed-trade history and are lookahead against a replayed bar.
#: The override is handed back by run(), cleanup(), or __del__.
_LOOKAHEAD_FLAGS = (
    "confidence_calibration_enabled",
    "setup_expectancy_enabled",
    "external_sentiment_enabled",
)


@pytest.fixture(autouse=True)
def _restore_lookahead_flags():
    """Hand the analyzer's learning flags back after every test.

    WHY THIS EXISTS. Around twenty tests construct a BacktestEngine and never
    run(), cleanup() or `with` it — so the ctor's process-wide override is
    released only when the engine is garbage collected. pytest keeps engines
    alive through fixtures and assertion tracebacks, so the release lands
    somewhere unpredictable, or not before the end of the session.

    The visible cost was test_flag_status.py::test_default_on_guards_report_on
    reading CONFIDENCE_CALIBRATION_ENABLED as False in a full run while
    passing on its own. It reproduced on a clean checkout, so the suite has
    been failing its own gate (known_failures.txt is an empty baseline) for a
    reason unrelated to whatever change was being tested.

    This restores the flags rather than asserting they were left alone,
    because a test that leaks one has still tested what it meant to test —
    the leak is a cleanup defect, not a behaviour claim. The behaviour claim
    (that the engine forces them off and gives them back) has its own file,
    tests/test_backtest_flag_restore.py, which this cannot make vacuous: it
    sets and reads the flags WITHIN a single test.
    """
    from bot.config import CONFIG

    saved = {f: getattr(CONFIG.analyzer, f, None) for f in _LOOKAHEAD_FLAGS}
    yield
    for name, val in saved.items():
        if val is not None and getattr(CONFIG.analyzer, name, None) != val:
            object.__setattr__(CONFIG.analyzer, name, val)


@pytest.fixture(autouse=True)
def _contain_vault_writes_to_the_environment():
    """Hand the vault-managed environment variables back after every test.

    THE SAME SHAPE AS THE FIXTURE ABOVE, AND IT COST MORE. `store_secrets`
    writes each secret straight into `os.environ` — deliberately, and its own
    comment says why: "Always update the live environment first — recovery of
    the running process". `seed_and_restore` does the same at boot. Both are
    correct; neither goes through monkeypatch, so monkeypatch's teardown has
    no record of the write and cannot undo it.

    ONE test did it — `test_vault_keeps_what_it_cannot_read.py::
    test_the_recovery_command_does_not_erase_the_rest` calls
    `store_secrets({"WEB_GATEWAY_SECRET": "g" * 48})` — and `WEB_GATEWAY_SECRET`
    then stayed set for the rest of the session. `user_gateway._secret()` reads
    the environment on every request and falls back to the module attribute
    only when it is unset, so every later test that plants a secret by
    monkeypatching `ug._GATEWAY_SECRET` was silently overridden: **40 of
    tests/test_web_gateway.py's 48 failed 403 in a full run and all 48 passed
    alone.** They cover confirm, the live-mode gate, portfolio and authority
    apply/revoke — and `ci_test_gate`'s flake filter re-ran each one alone, saw
    it pass, and counted none of them. The money-facing HTTP surface was in CI
    and gating nothing, for as long as that leak existed.

    Restore rather than assert, for the reason the fixture above gives: the
    leaking test tested exactly what it meant to, and the production write it
    exercises is the behaviour under test. Containment belongs in the harness,
    not in a rule each test has to remember. The behaviour claim that
    `store_secrets` reaches the environment is not made vacuous by this — it is
    asserted WITHIN a single test, before this teardown runs.
    """
    import os as _os
    try:
        from bot.core.secrets_vault import _managed_keys
        keys = tuple(_managed_keys()) + ("RUNECLAW_SECRETS_KEY", "RUNECLAW_VAULT_KEYS")
    except Exception:  # vault unavailable — nothing writes these, nothing to hold
        yield
        return

    saved = {k: _os.environ.get(k) for k in keys}
    yield
    for name, val in saved.items():
        if val is None:
            _os.environ.pop(name, None)
        elif _os.environ.get(name) != val:
            _os.environ[name] = val


@pytest.fixture(autouse=True)
def _contain_the_honest_backtest_switches():
    """Hand the three `--honest` backtest switches back after every test.

    THE SAME SHAPE AS THE VAULT FIXTURE ABOVE. `runner._apply_honest_fidelity`
    writes `BACKTEST_PARTIAL_TP`, `BACKTEST_TIME_STOP` and
    `BACKTEST_SYMBOL_LOSS_STREAK` into `os.environ` with `setdefault`, on
    purpose: the engine reads them at construction, and `--honest` is meant to
    turn them on for the run. `test_honest_fidelity.py` drives that write
    without monkeypatch, so the switches stayed on for the rest of the
    session, and every `BacktestEngine` a later test built had the partial-TP
    ladder on when its own assertion said the plain trail path. The 17 October
    full run: `test_the_first_trailing_step_is_breakeven_after_fees` and the
    as-live scalp test failed in the suite, passed alone, and the flake filter
    forgave both; a test forgiven every run is a leak to find. Restore rather
    than assert, for the reason the fixture above gives.
    """
    import os as _os
    keys = ("BACKTEST_PARTIAL_TP", "BACKTEST_TIME_STOP", "BACKTEST_SYMBOL_LOSS_STREAK")
    saved = {k: _os.environ.get(k) for k in keys}
    yield
    for name, val in saved.items():
        if val is None:
            _os.environ.pop(name, None)
        elif _os.environ.get(name) != val:
            _os.environ[name] = val


@pytest.fixture(autouse=True)
def _contain_logging_disable():
    """Hand `logging.disable` back after every test.

    THE SAME SHAPE AGAIN, ONE PROCESS-WIDE SETTING OVER. `logging.disable(N)`
    sets `logging.root.manager.disable`, which every logger consults before its
    own level, and nothing undoes it. `test_backtest_validity._run_once` calls
    `logging.disable(logging.WARNING)` to keep a synthetic backtest quiet and
    never restores it. Every test collected after that file ran with WARNING
    and below switched off, until `test_engineering_standard_accuracy` drives
    `scripts/red_team.run()` in-process and its `finally` happens to reset it.

    A test that asserts a warning WAS logged fails there, which is loud: two
    suites failed in grouped runs only, and one grew its own fixture to get
    past it. A test that asserts a warning was NOT logged passes whatever the
    code does, which is the quiet direction. `caplog.set_level` lifts a
    disabled level for its own block since pytest 7.4, which is why the
    log-reading tests inside the window never noticed.

    Restore rather than assert, for the reason the fixtures above give.
    """
    import logging as _logging
    saved = _logging.root.manager.disable
    yield
    if _logging.root.manager.disable != saved:
        _logging.disable(saved)


@pytest.fixture(autouse=True)
def _contain_tracemalloc():
    """Stop an allocation trace a test started and left running.

    `bot/utils/mem_trace.py` starts tracemalloc for the whole process, which
    is the point in the bot and a hazard here: one test that turns it on and
    fails before its own cleanup would leave every later test in the run
    recording every allocation, slower and larger, with nothing in any single
    test's verdict to say why. A trace that was already on before the test
    (PYTHONTRACEMALLOC, a profiler) is left alone. Restored, not asserted, for
    the reason the fixtures above give.
    """
    import tracemalloc as _tm
    was_tracing = _tm.is_tracing()
    yield
    if not was_tracing and _tm.is_tracing():
        _tm.stop()


@pytest.fixture(autouse=True)
def _contain_the_strategy_hash_start():
    """Hand the eligibility module's start-time verdict back after every test.

    `RuneClawEngine.__init__` takes the strategy hash, and a take that fails
    is KEPT in a module global so every later reading refuses (the lazy read
    of the disk it exists to stop). One bot process builds one engine; a test
    process builds hundreds, and one test that plants a raising hash would
    otherwise leave every later test's eligibility reading "not identified
    when the bot started". Restored, not asserted, for the reason the halt
    check below gives.
    """
    import sys as _sys
    le = _sys.modules.get("bot.core.live_eligibility")
    saved = le._START_FAILURE if le is not None else None
    yield
    le = _sys.modules.get("bot.core.live_eligibility")
    if le is not None:
        le._START_FAILURE = saved


@pytest.fixture(autouse=True)
def _contain_the_public_preview_counts():
    """Hand the public preview's per-visitor day counts back after every test.

    The count is a module global on purpose (one bot process, one count per
    visitor, in memory). A test process drives many public turns, and a test
    that spends a visitor's questions would otherwise refuse that visitor in
    every later test. Restored, not asserted, for the reason the fixtures
    above give.
    """
    import sys as _sys
    pq = _sys.modules.get("bot.web.public_chat_quota")
    saved = pq._snapshot() if pq is not None else None
    yield
    pq = _sys.modules.get("bot.web.public_chat_quota")
    if pq is not None:
        pq._restore(saved)


@pytest.fixture(autouse=True)
def _contain_the_llm_endpoint_breakers():
    """Forget every LLM endpoint's failures before and after each test.

    `bot/llm/endpoint_health.py` keeps one registry per process, so that an
    endpoint that failed for one caller is paused for the next. Inside a test
    process that is a leak: a test that fails an endpoint twice would pause it
    for every later test that builds the same config, and those would read a
    skipped provider as their own defect.
    """
    import sys as _sys
    eh = _sys.modules.get("bot.llm.endpoint_health")
    if eh is not None:
        eh.LLM_HEALTH._reset()
    yield
    eh = _sys.modules.get("bot.llm.endpoint_health")
    if eh is not None:
        eh.LLM_HEALTH._reset()


@pytest.fixture(autouse=True)
def _contain_the_shared_balance_reads():
    """Hold no venue balance across tests.

    `bot/core/venue_balance_read.py` keeps a reading the venue answered for a
    few seconds, keyed by caller, venue and keys. Tests reuse a handful of
    callers and stand-in keys with a different stand-in venue each time, so a
    reading one test's venue returned would answer the next test's ask. Emptied
    before and after, not asserted, for the reason the fixtures above give.
    """
    import sys as _sys
    vb = _sys.modules.get("bot.core.venue_balance_read")
    if vb is not None:
        vb._reset()
    yield
    vb = _sys.modules.get("bot.core.venue_balance_read")
    if vb is not None:
        vb._reset()


@pytest.fixture(autouse=True)
def _contain_the_bitget_account_modes():
    """Remember no Bitget account's mode across tests.

    `bot/core/bitget_account_mode.py` records, per API key and for the life
    of the process, that the venue said an account is in Classic mode, and
    every Bitget client built afterwards for that key is a classic one. Tests
    share a handful of stand-in keys ("k"), so one test's Classic account
    would build the next test's unified client classic. Emptied before and
    after, not asserted, for the reason the fixtures above give.
    """
    import sys as _sys
    am = _sys.modules.get("bot.core.bitget_account_mode")
    if am is not None:
        am._reset()
    yield
    am = _sys.modules.get("bot.core.bitget_account_mode")
    if am is not None:
        am._reset()


@pytest.fixture(autouse=True)
def _contain_the_shared_market_sweep():
    """Hold no market sweep across tests.

    `bot/core/scan_flight.py::FLIGHTS` serves a finished sweep for a while,
    keyed by universe and ``id(engine)``. Tests build stand-in engines, and a
    freed one's id is handed to the next test's, so that test was served the
    previous test's signals: test_the_scanner_measures_the_ratio_the_presets_
    gate_on.py read two unmeasured signals where its engine had one, depending
    only on which file ran before it. Emptied before and after, not asserted.
    """
    import sys as _sys
    sf = _sys.modules.get("bot.core.scan_flight")
    if sf is not None:
        sf.FLIGHTS._reset()
    yield
    sf = _sys.modules.get("bot.core.scan_flight")
    if sf is not None:
        sf.FLIGHTS._reset()


@pytest.fixture
def members_may_trade_live():
    """LIVE_ADMIN_ONLY off for one test: the per-user live policies decide.

    LIVE_ADMIN_ONLY (default on) makes a confirm by anyone who is not an
    operator a paper fill while the engine is live. The tests configure no
    TELEGRAM_CHAT_ID, so every caller they drive through a live confirm is
    "not an operator"; a file that tests the live path itself (the executor,
    the envelope, the mint, the per-member gates) opts in here rather than
    each spelling its own setter. Who reaches the live path at all is pinned
    in tests/test_live_off_is_paper_and_live_is_the_operators.py.
    """
    import sys as _sys
    cfg = _sys.modules["bot.config"].CONFIG
    old = cfg.live_admin_only
    object.__setattr__(cfg, "live_admin_only", False)
    yield
    object.__setattr__(cfg, "live_admin_only", old)


@pytest.fixture(autouse=True)
def _contain_the_operator_settings():
    """Hand `RUNTIME`'s settings back after every test.

    `RUNTIME` is one object per process, and every door that changes an
    operator setting writes it (`settings_registry.apply`, which /leverage,
    /autoconfirm, /drawdownlimit, /mode, the stance buttons and the admin page
    all call). One bot process has one operator; a test process drives those
    doors hundreds of times, and a test that set leverage, the threshold or
    the universe would otherwise leave it in force for every later test.
    Restored, not asserted, for the reason the fixtures above give. A test
    that imports `bot.config` for the first time is handed the fresh values.
    """
    import sys as _sys
    cfg = _sys.modules.get("bot.config")
    rt = getattr(cfg, "RUNTIME", None)
    saved = ({k: v for k, v in vars(rt).items() if k != "_lock"}
             if rt is not None else None)
    yield
    cfg = _sys.modules.get("bot.config")
    rt = getattr(cfg, "RUNTIME", None)
    if rt is None:
        return
    if saved is None:
        saved = {k: v for k, v in vars(cfg.RuntimeState()).items() if k != "_lock"}
    for k, v in saved.items():
        setattr(rt, k, v)


@pytest.fixture(autouse=True)
def _contain_executor_halt_check():
    """Hand the executor's halt check back after every test.

    `RuneClawEngine.__init__` wires `live_executor.set_halt_check` to a closure
    over ITSELF, and the check is a MODULE global (the last-mile kill switch
    every `LiveExecutor` reads before its first irreversible step). One bot
    process builds one engine, so in production that is the right shape. A test
    process builds hundreds, and the last one built answers for every executor
    after it: `test_the_bridge_is_a_reader_of_the_bots_state` builds an engine
    whose restored breaker is tripped, and every later test that drives
    `LiveExecutor.execute` was refused as "the engine was halted or a circuit
    breaker opened while the order was being prepared". Eight
    `test_the_placed_order_is_the_checked_order` cases failed that way in a
    grouped run and passed alone, which the flake filter forgives.

    Restore rather than assert, for the reason the fixtures above give: the
    test that leaks tested what it meant to. The module is read out of
    `sys.modules` so a test that never imports the executor does not pay for
    it, and a module first imported during the test is handed back its own
    default, None.
    """
    import sys as _sys
    le = _sys.modules.get("bot.core.live_executor")
    saved = le._HALT_CHECK if le is not None else None
    yield
    le = _sys.modules.get("bot.core.live_executor")
    if le is not None and le._HALT_CHECK is not saved:
        le.set_halt_check(saved)


#: An instant no event in `config/macro_calendar.seed.json` is within hours of
#: (the nearest is the CPI release fourteen and a half hours earlier).
#: `test_the_macro_gate_reads_the_shipped_calendar.py` drives the harness's
#: reading and asserts it is CLEAR.
QUIET_MACRO_INSTANT = (2026, 10, 15, 4, 0)


@pytest.fixture(autouse=True)
def _the_shipped_macro_calendar_is_read_at_a_named_instant():
    """Read the shipped macro calendar's windows at a fixed instant, not today.

    The engine builds its macro provider on `config/macro_calendar.seed.json`,
    whose events are real FOMC, CPI and NFP releases, and the risk engine asks
    it with no time, so it reads the wall clock. Around each release the gate
    halves size for up to three hours and refuses entries for up to ninety
    minutes. Any test that builds the real engine and evaluates an idea would
    then pass on most days and fail in those hours, a verdict that depends on
    when the suite ran; the flake filter would re-run it inside the same hour
    and fail it again.

    Only a provider on the SHIPPED seed, asked with no time, is moved. A test
    about the windows passes `now=`, and a test that writes its own calendar
    relative to the real clock keeps reading the real clock. Staleness and
    blindness are decided when the calendar loads, against the real clock, and
    are untouched.

    PATCHED BY HAND, NOT THROUGH `monkeypatch`. The first version requested
    `monkeypatch`, and an autouse fixture that does so sets it up before every
    other fixture of every test, so its undo runs LAST. A fixture that patches
    by hand and restores in its own teardown (`live_multi_user` sets
    `type(CONFIG).is_live`) then restores first, and a `monkeypatch.setattr`
    the test made over the same attribute is undone afterwards, writing the
    fixture's lambda back onto the class. Every later test ran with `is_live`
    answering True: 89 failures in a full run, each forgiven by the flake
    filter because it passed alone.
    """
    from datetime import datetime as _dt
    from datetime import timezone as _tz

    from bot.core import macro_events as _me
    from bot.utils.paths import repo_path

    seed = repo_path("config/macro_calendar.seed.json")
    instant = _dt(*QUIET_MACRO_INSTANT, tzinfo=_tz.utc)
    cls = _me.MacroEventProvider
    real = cls.__dict__["_get_context_inner"]

    def _at_the_named_instant(self, symbol, now):
        if now is None and self._seed_path == seed:
            now = instant
        return real(self, symbol, now)

    cls._get_context_inner = _at_the_named_instant
    try:
        yield
    finally:
        cls._get_context_inner = real


@pytest.fixture(autouse=True)
def _live_universe_gate_off_unless_a_test_asks():
    """The LIVE_UNIVERSE check (default on) refuses a live evaluation on a
    market the benchmark never measured. Fifteen suites evaluate live mode
    on ARB, OP, SUI and the like to drive OTHER gates; with the check on,
    every one of them would read REJECTED for a reason it is not testing.
    Off here, restored after; `test_a_live_order_stays_in_the_measured_universe.py`
    turns it on and is the one place it is measured."""
    from bot.config import CONFIG
    prev = CONFIG.risk.live_universe_gate_enabled
    object.__setattr__(CONFIG.risk, "live_universe_gate_enabled", False)
    try:
        yield
    finally:
        object.__setattr__(CONFIG.risk, "live_universe_gate_enabled", prev)


@pytest.fixture(autouse=True)
def _live_scan_orders_risk_sized_unless_a_test_asks():
    """LIVE_SCAN_SIZE ships as "venue_min": a live order the scan produced is
    shrunk to the venue's minimum before the minimum gate and the caps read
    it. Ten suites drive `execute` with a scan idea to measure SOMETHING ELSE
    at the risk-sized amount (a limit sized at the price it rests at, the
    leverage set against the leverage sized, the slippage gate, the per-trade
    clamp); shrunk to the minimum, every one of them would read the same
    0.01 ETH for a reason it is not testing. "risk_sized" here, restored
    after. `test_the_live_scan_trades_the_venue_minimum.py` turns it back to
    the shipped value, reads the shipped default from a fresh process, and is
    the one place the shrink is measured."""
    from bot.config import CONFIG
    prev = CONFIG.execution.live_scan_size
    object.__setattr__(CONFIG.execution, "live_scan_size", "risk_sized")
    try:
        yield
    finally:
        object.__setattr__(CONFIG.execution, "live_scan_size", prev)


@pytest.fixture(autouse=True)
def _kelly_on_risk_off_unless_a_test_asks():
    """KELLY_ON_RISK_ENABLED ships on. On an empty or short tracker the floor
    (0.25% of equity at the stop) replaces the fixed-fractional budget, so
    every suite that sizes a fresh book to measure some other bound would
    read the floor instead. Off here, restored after. The floor and the
    flag-off no-op are measured in `test_kelly_sizing.py` and
    `test_signal_side_review_2026_10_24.py`, which turn it on."""
    from bot.config import CONFIG
    prev = CONFIG.risk.kelly_on_risk_enabled
    object.__setattr__(CONFIG.risk, "kelly_on_risk_enabled", False)
    try:
        yield
    finally:
        object.__setattr__(CONFIG.risk, "kelly_on_risk_enabled", prev)
