"""Two paths that reached privileged capability with no authorisation at all.

Both came out of a 67-agent adversarial sweep and were re-verified by hand.

1. `scan_confirm:` — tap-to-trade on a scan card called `engine.confirm_trade`
   with NO live-trading check. Grepping `bot/skills/scan_skill.py` for
   `_can_trade_live|_is_admin|has_permission|_guard` returned nothing, while its
   three sibling confirm paths all carry the H-18 block. A user in
   LIVE_TRADER_TELEGRAM_IDS who had never been granted per-user live could tap ✅
   and place a real order on the SHARED OPERATOR account — while the same person
   tapping `confirm:` on an /analyze card was refused.

2. Web chat executed ANY registry skill by name. `_guard_user` is called without
   a `command`, so its role branch (`if command and not ...has_permission`) was
   dead code, and web ids deliberately skip the Telegram allowlist. A stranger
   who signed up on the website was auto-provisioned with DEFAULT_AUTO_ROLE
   ("trader") and could POST "halt the bot" to /api/chat, tripping the GLOBAL
   circuit breaker. Separately, the $RCLAW tier gate was absent from that path
   entirely, so every paid feature was free through chat.

WHY `halt` IS NOT SIMPLY PERMISSION-CHECKED

Adding the role check alone did not close it: DEFAULT_AUTO_ROLE held the
`halt` permission, so a self-provisioned web account would still stop trading
for everybody. `HaltSkill` is global — shared circuit breaker, every per-user
risk engine, all pending ideas. The codebase had already drawn this line
elsewhere: `POST /api/controls/stop` refuses a merely SELF-SCOPED stop from a
web identity with 409 `telegram_required`. A global halt over chat cannot be
laxer than that, so `halt` is absent from the web-reachable set entirely.

POSTSCRIPT (H4). That paragraph named a defect and patched a transport. The
sentence "DEFAULT_AUTO_ROLE holds the `halt` permission" was a finding in its
own right, recorded here and left standing — and when Telegram later grew its
own self-provisioning door (`PAPER_AUTO_ACCEPT`, admitting strangers as
"trader"), the same authority was still wrong underneath it and there was no
`_WEB_SKILL_PERMISSION` on that side to save it. The auto-provisioned role now
holds no operator control; the omission from the map stays as the second layer.
"""

import ast
import pathlib
import re

import pytest

from bot.utils.user_store import DEFAULT_AUTO_ROLE, ROLE_PERMISSIONS
from tests.source_scan import code_only, segment_reader

REPO = pathlib.Path(__file__).resolve().parent.parent
HANDLER = REPO / "bot" / "skills" / "telegram_handler.py"


class _Users:
    def __init__(self, role):
        self.role = role

    def get(self, uid):
        return {"role": self.role, "authorized": True}

    def register(self, tg, name="", auto_role=""):
        return self.get(tg)

    def get_tier(self, uid):
        return "basic"

    def is_admitted(self, uid):
        """An admin's /approve — the second door into the allowlist beside the
        env vars. No admissions here: this fixture is about ROLE parity between
        the web and Telegram, and admission is a different gate."""
        return False

    def stripe_checkout_refusal(self, member):
        """No subscription is sold in this suite: the website's card billing is
        driven against the real store in
        test_a_stripe_subscription_holds_pro_and_nothing_else.py."""
        return "no_member"

    def apply_stripe_sync(self, member, **_kw):
        """No Stripe event reaches this suite (see the same file)."""
        return {"ok": False, "reason": "no_member"}

    def has_permission(self, uid, cmd):
        return self.permission_denial(uid, cmd) is None

    def permission_denial(self, uid, cmd):
        """The gateway asks for the REASON, not just yes/no: "role" and
        "stale_session" need different messages and different fixes. This
        fixture only models the role half, which is what the role-parity test
        below is about."""
        perms = ROLE_PERMISSIONS.get(self.role, set())
        return None if ("*" in perms or cmd in perms) else "role"


class _Handler:
    def __init__(self, role):
        self.users = _Users(role)


@pytest.fixture
def gateway():
    return pytest.importorskip("bot.web.user_gateway",
                               reason="web gateway needs aiohttp")


def test_no_web_role_can_halt_the_shared_engine(gateway):
    """The reported scenario, for every role including admin.

    THE PREMISE MOVED, and this is the interesting half.

    This used to open by asserting `"halt" in ROLE_PERMISSIONS[DEFAULT_AUTO_ROLE]`
    — the reason a role check alone could not close the hole, so `halt` had to be
    left out of `_WEB_SKILL_PERMISSION` entirely. It no longer holds: H4 found
    the Telegram side of the same door (PAPER_AUTO_ACCEPT admitting strangers as
    "trader") and fixed the AUTHORITY rather than a second transport, so
    DEFAULT_AUTO_ROLE is now the self-admission role and holds no operator
    control.

    That assertion is not simply deleted, because deleting it would leave this
    test unable to tell "the transport denies it" from "no role could have run it
    anyway" — a green test measuring nothing. It is inverted instead: the loop
    below includes roles that DO still hold `halt` (trader via /approve, admin
    via `"*"`), and the transport must refuse them too. That is what makes the
    omission from the map load-bearing rather than incidental.
    """
    assert "halt" not in ROLE_PERMISSIONS.get(DEFAULT_AUTO_ROLE, set()), (
        "a self-provisioned account holds 'halt' again — see "
        "tests/test_self_admission_is_not_vouched.py")
    assert "halt" in ROLE_PERMISSIONS.get("trader", set()), (
        "no role holds 'halt' any more, so the loop below cannot distinguish a "
        "transport that denies it from one that was never asked")
    for role in ("trader", "viewer", "admin", "pending"):
        denied = gateway._web_skill_denied(_Handler(role), "web:stranger", "halt")
        assert denied is not None, f"role {role} can halt the shared engine from web chat"
        assert denied.status == 403


def test_an_unmapped_skill_is_denied_not_allowed(gateway):
    """Fail closed. A skill added later must be unreachable from web chat until
    somebody decides what it needs — the alternative is the original defect
    arriving again, silently."""
    denied = gateway._web_skill_denied(_Handler("admin"), "web:x", "some_new_skill")
    assert denied is not None and denied.status == 403


def test_web_role_permissions_match_telegram(gateway):
    """A viewer cannot run what a viewer cannot run on Telegram."""
    assert gateway._web_skill_denied(_Handler("viewer"), "web:x", "run_strategy") is not None
    assert gateway._web_skill_denied(_Handler("trader"), "web:x", "run_strategy") is None
    # ...and a permission both roles hold stays open.
    assert gateway._web_skill_denied(_Handler("viewer"), "web:x", "scan_market") is None


def test_the_web_dispatch_actually_calls_the_check(gateway):
    """The helper existing is worthless if the dispatch site does not call it.

    This is the exact failure mode the sweep was hunting, so it would be absurd
    not to pin it for the fix.
    """
    src = (REPO / "bot" / "web" / "user_gateway.py").read_text()
    i = src.index("skill = tg_handler.registry.get(skill_name)")
    j = src.index("await skill.execute(", i)
    assert "_web_skill_denied(" in src[i:j], (
        "the web chat dispatch reaches skill.execute without calling _web_skill_denied")


def test_the_web_path_consults_the_tier_gate(gateway):
    """$RCLAW paid features were free through web chat."""
    src = (REPO / "bot" / "web" / "user_gateway.py").read_text()
    fn = src[src.index("def _web_skill_denied"):src.index("def _guard_user")]
    assert "tier_gate" in fn and "check_user" in fn


def test_scan_confirm_no_longer_reaches_confirm_trade():
    """The tap-to-trade path carried the H-18 block its siblings have; the
    door itself is gone now.

    `scan_confirm:` placed a market order at the scan price with a flat 3%/6%
    that the card never showed. The scan card's ✅ is `confirm:<id>` on the
    card's own registered idea, so it goes through `_handle_callback`'s
    confirm branch and ITS H-18 block -- driven in
    `tests/test_every_confirm_trade_door_is_gated.py` (`_confirm_tap`) -- and
    an old `scan_confirm:` payload is refused. So no function in `scan_skill`
    dispatches `confirm_trade` at all, and a door grown back there would need
    its own gate: this is the SHAPE that says so. It reads `code_only()`,
    because the RAW-source version of this test was satisfied by a comment.
    """
    src = code_only((REPO / "bot" / "skills" / "scan_skill.py").read_text())
    read = segment_reader(src)
    dispatchers = [node.name for node in ast.walk(ast.parse(src))
                   if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and "engine.confirm_trade(" in (read(node) or "")]
    assert dispatchers == [], (
        f"scan_skill reaches confirm_trade again from {dispatchers}; the scan "
        "card's ✅ belongs on the one confirm: door")


# ── The web map must not be laxer than Telegram ───────────────────────────
#
# `_WEB_SKILL_PERMISSION` is a hand-written copy of what the Telegram side
# enforces via `@guard(...)`. Copies drift, and this one drifts SILENTLY in the
# dangerous direction: tighten a Telegram command's `@guard` and nothing tells
# you the web map still carries the old, looser permission, so the same skill
# becomes reachable by a role that was just locked out — by opening a different
# client.
#
# `test_command_audience_matches_permission.py` compares the catalog against
# `@guard` for exactly this reason, but reads only telegram_handler.py, so it
# never saw the web map. That is the same blind spot `guard_lint.py` had, and
# these two files were the entire structural coverage of authorisation.


#: Routed intents the web answers itself -> the seam that answers them, so
#: the invariant below can find the guarded Telegram command that renders the
#: SAME reading. Keyed by intent because that is what `_WEB_SKILL_PERMISSION`
#: is keyed by.
ROUTED_INTENT_SEAM = {
    "status": "status_card_text",
    # The website's own intercept reads, routed on both surfaces: each seam
    # is what the guarded slash command renders, so the walk below finds
    # `_cmd_networth` / `_cmd_rwa` / `_cmd_research` through it.
    "networth": "networth_card_text",
    "rwa": "rwa_card_text",
    "research": "research_card_text",
    # The website chat's own cards as commands: `_cmd_nft` / `_cmd_spot` /
    # `_cmd_airdrops` render these seams, so the walk finds them through it.
    "nft": "nft_card_text",
    "spot": "spot_card_text",
    "airdrops": "airdrops_card_text",
    "replay": "replay_card_text",
    "letter": "letter_card_text",
    "price_alert": "price_alert_card_text",
    "venue_router": "venue_router_card_text",
    "meme_radar": "meme_radar_card_text",
    "wallet": "wallet_card_text",
    "defi": "defi_card_text",
    "exposure": "exposure_card_text",
    # Idle yield left the website's intercept table. The chat door is
    # `idleyield_card_text`. `/idleyield` stays the operator's exchange
    # scan, so the walk finds the guarded door rather than that command.
    "idleyield": "idleyield_card_text",
}


def _telegram_skill_permissions() -> dict[str, set[str]]:
    """{skill: permissions that reach it on Telegram}, transitively.

    One hop of indirection is not optional here. `check_risk` and
    `get_portfolio` are dispatched by `_render_pane`, which carries no
    decorator of its own — it is called by `_cmd_dashboard`, which is
    `@guard("dashboard")`. Attributing dispatches only to the directly
    enclosing function reports those two as "not reachable on Telegram" and
    quietly drops them from the comparison. Two skills silently excluded from
    an authorisation check is precisely the failure this file exists for, so
    the walk follows `self.x(...)` calls.

    Read from every file that contributes methods to the handler class, for
    the same reason: the handler is being split into mixins, and a guarded
    dispatch that moved into one would otherwise vanish from this map — which
    fails loudly below (a web skill with nothing to compare against), but
    fails, on a surface that had not changed.
    """
    from tests.source_scan import handler_sources

    fns = {}
    for path in handler_sources():
        src = path.read_text()
        lines = src.splitlines(keepends=True)
        for node in ast.walk(ast.parse(src)):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            perms = {ast.literal_eval(d.args[0]) for d in node.decorator_list
                     if isinstance(d, ast.Call) and getattr(d.func, "id", "") == "guard"
                     and d.args}
            body = "".join(lines[node.lineno - 1:node.end_lineno])
            callees = {c.func.attr for c in ast.walk(node)
                       if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                       and isinstance(c.func.value, ast.Name) and c.func.value.id == "self"}
            fns.setdefault(node.name, (perms, set(re.findall(r'dispatch\(\s*"(\w+)"', body)),
                                       callees))

    def reachable(name, depth=3, seen=None):
        seen = set() if seen is None else seen
        if depth < 0 or name in seen or name not in fns:
            return set()
        seen.add(name)
        _, skills, callees = fns[name]
        return set(skills).union(*(reachable(c, depth - 1, seen) for c in callees)) \
            if callees else set(skills)

    out: dict[str, set[str]] = {}
    for name, (perms, _, _) in fns.items():
        for skill in (reachable(name) if perms else ()):
            out.setdefault(skill, set()).update(perms)

    # A routed intent the web answers from a SEAM rather than a registered
    # skill has no `dispatch("name")` to find, which is the tension the
    # `get_orders` slice recorded: "a command that renders the same seam
    # directly gives the invariant nothing to compare". So the seam is what is
    # compared — every guarded Telegram function that reaches it — and the
    # entry is keyed by the intent so the loop below needs no special case.
    def reaches(name, depth=3, seen=None):
        seen = set() if seen is None else seen
        if depth < 0 or name in seen or name not in fns:
            return set()
        seen.add(name)
        _p, _s, callees = fns[name]
        return set(callees).union(*(reaches(c, depth - 1, seen) for c in callees)) \
            if callees else set()

    for intent, seam in ROUTED_INTENT_SEAM.items():
        for name, (perms, _, _) in fns.items():
            if perms and seam in reaches(name):
                out.setdefault(intent, set()).update(perms)
    return out


def test_every_routed_intent_the_web_answers_has_a_seam_to_compare():
    """Two tables, one fact. A routed intent added to `WEB_ROUTED_PERMISSION`
    without a seam here is reachable from the web and compared against
    nothing — the silent half of this file's own failure mode."""
    from bot.skills.skill_permissions import WEB_ROUTED_PERMISSION

    assert set(WEB_ROUTED_PERMISSION) == set(ROUTED_INTENT_SEAM), (
        set(WEB_ROUTED_PERMISSION) ^ set(ROUTED_INTENT_SEAM))


def _roles_holding(permission: str) -> set[str]:
    return {r for r, ps in ROLE_PERMISSIONS.items() if "*" in ps or permission in ps}


def test_no_web_skill_is_reachable_by_a_role_telegram_would_refuse(gateway):
    """The real invariant: web ⊆ Telegram, per skill, measured in ROLES.

    Comparing permission STRINGS would pass on `"scan"` vs `"scan"` and miss the
    case that matters — two different strings whose role sets differ. The
    question is who can reach the skill, so that is what is compared.
    """
    telegram = _telegram_skill_permissions()
    assert len(telegram) >= 15, (
        f"only {len(telegram)} skills resolved from telegram_handler.py — the "
        "parse broke and this test is comparing almost nothing")

    # No slash command and no `dispatch` for either name. `draft_trade` asks
    # `trade`, the permission `/trade` is guarded with. `memory_note` asks
    # `memory`, held by trader, paper and viewer. The comparison is that
    # permission's roles, written here so another chat-only skill cannot
    # arrive unnamed.
    chat_only = {"draft_trade": "trade", "memory_note": "memory",
                 # `market_read` asks `analyze`, the permission of /analyze,
                 # the same read-only question about one symbol.
                 "market_read": "analyze"}
    assert set(chat_only) <= set(gateway._WEB_SKILL_PERMISSION)
    assert not (set(chat_only) & set(telegram)), (
        "a chat-only exemption names a skill Telegram already dispatches")

    laxer = []
    for skill, web_perm in gateway._WEB_SKILL_PERMISSION.items():
        tg_perms = telegram.get(skill)
        if not tg_perms:
            # Not a skip: a web-reachable skill with no Telegram equivalent has
            # no reference point for "not laxer than Telegram", so it must be
            # decided deliberately rather than default to allowed.
            assert chat_only.get(skill) == web_perm, (
                f"{skill!r} is reachable from web chat but never dispatched behind a "
                "@guard on Telegram — there is nothing to compare it against")
            tg_perms = {web_perm}
        extra = _roles_holding(web_perm) - set().union(*map(_roles_holding, tg_perms))
        if extra:
            laxer.append(f"{skill}: web '{web_perm}' admits {sorted(extra)}, "
                         f"Telegram {sorted(tg_perms)} does not")
    assert not laxer, "web chat is laxer than Telegram:\n  " + "\n  ".join(laxer)


def test_halt_is_the_only_telegram_skill_deliberately_off_the_web(gateway):
    """Absence is load-bearing, so it is asserted rather than assumed.

    A future edit that adds `halt` back to the map reopens the shared circuit
    breaker to anyone who signs up on the website; a future edit that drops a
    different skill should have to say why here.
    """
    missing = set(_telegram_skill_permissions()) - set(gateway._WEB_SKILL_PERMISSION)
    assert missing == {"halt"}, (
        f"expected only 'halt' to be web-unreachable, got {sorted(missing)} — "
        "if that is intended, record the reason here; if not, web chat just "
        "gained or lost a capability silently")
