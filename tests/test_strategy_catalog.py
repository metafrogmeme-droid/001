"""MARKETPLACE Phase 1 — the Strategy-Agent catalogue.

Every card in the catalogue is a REAL engine preset (never a fabricated agent),
its "how it trades" line is DERIVED from the live config (so it can't drift from
what the agent actually does), and the whole surface is §4-safe: strategy design
+ regime + qualitative risk only — never a dollar figure, never a claimed return.
The public gateway route serves it with no auth.
"""
import inspect
import json

from bot.core import strategy_catalog as sc
from bot.core.live_eligibility import (
    ELIGIBLE,
    MISSING,
    UNREADABLE,
    read_eligibility,
    record_path,
)
from bot.skills.skill_registry import RunStrategySkill


def test_catalog_is_exactly_the_real_presets():
    cards = sc.catalog()
    assert cards, "catalogue must not be empty"
    # One card per real preset — no invented agents, none dropped.
    card_names = {c["name"] for c in cards}
    preset_labels = {cfg.get("label", key.title())
                     for key, cfg in RunStrategySkill.PRESETS.items()}
    assert card_names == preset_labels
    assert len(cards) == len(RunStrategySkill.PRESETS)


def test_every_card_has_the_marketplace_shape():
    for c in sc.catalog():
        for field in ("id", "name", "icon", "tagline", "how", "regime",
                      "risk", "risk_label", "horizon", "run"):
            assert field in c, f"card missing {field}: {c}"
        # A preset the live bot runs says what it trades; one it does not
        # run says that first (`live_runs`, the reading /run asks).
        cfg = {sc._slug(k): v for k, v in RunStrategySkill.PRESETS.items()}[c["id"]]
        if sc.live_runs(cfg):
            assert c["id"] and c["how"].startswith("Trades ")
        else:
            assert c["how"].startswith(sc.NOT_RUN_LIVE), c["how"]
            assert "Trades " not in c["how"]
        # The run alias is a real chat/Telegram shortcut for this agent.
        assert c["run"]


def test_catalog_is_section4_safe_no_dollar_amounts():
    blob = repr(sc.catalog())
    assert "$" not in blob, "no dollar sign may appear in the public catalogue"
    # No DOLLAR metric keys leak onto a card. (Percent metrics like
    # total_return_pct and symbols like BTC/USDT are §4-safe — the rule is no
    # absolute dollar amounts, not "no percentages".)
    lowered = blob.lower()
    # (Not "balance" — the "🟡 Balanced" risk label legitimately contains it.)
    for leaky in ("net_pnl", "total_pnl", "final_equity", "avg_win_usd",
                  "max_drawdown_usd", "'balance'"):
        assert leaky not in lowered


def test_how_it_trades_is_derived_from_real_config():
    # Dip Sniper's line must reflect the ACTUAL preset thresholds, not editorial.
    dip = sc.get_agent("dip-sniper")
    assert dip is not None
    cfg = RunStrategySkill.PRESETS["dip sniper"]
    how = dip["how"]
    if cfg.get("rsi_threshold") is not None:
        assert f"RSI below {cfg['rsi_threshold']}" in how
    if cfg.get("rsi_min") is not None:
        assert f"RSI at or above {cfg['rsi_min']}" in how
    if cfg.get("direction") == "short_only":
        assert "short only" in how
    if cfg.get("confidence_threshold") is not None:
        assert f"{round(cfg['confidence_threshold'] * 100)}%" in how
    # Safe Scalper trades the most-liquid pairs (top3_volume) — derived phrasing.
    scalp = sc.get_agent("safe-scalper")
    assert scalp is not None
    if RunStrategySkill.PRESETS["safe scalper"].get("symbols") == "top3_volume":
        assert "most-liquid" in scalp["how"]


def test_get_agent_slug_and_miss():
    assert sc.get_agent("dip-sniper")["name"]
    assert sc.get_agent("Dip Sniper")["id"] == "dip-sniper"  # slug-normalised
    assert sc.get_agent("does-not-exist") is None
    assert sc.get_agent("") is None


def test_catalog_fail_soft_on_bad_source(monkeypatch):
    # If the preset source can't be read, the catalogue is empty, never a crash.
    import bot.skills.skill_registry as reg
    monkeypatch.delattr(reg.RunStrategySkill, "PRESETS", raising=False)
    assert sc.catalog() == []


def test_copy_follow_shows_the_verdict_and_withholds_profit_factor_below_one(tmp_path, monkeypatch):
    """Profit factor, trade count, folds, and a discovery mark are on the card.

    A measured profit factor below 1 is not listed for copy/follow until an
    eligibility artefact for that preset says it survives. A missing verdict
    is not a profit factor of 0 and it is not an offer. The artefact is not
    the running-strategy record the live gate reads.
    """
    cards = {c["id"]: c for c in sc.catalog()}
    for aid in ("full-scan", "eth-ma-trend", "dip-sniper"):
        card = cards[aid]
        assert card["copy_follow"] is False
        assert card["copy_follow_reason"] == "below_one"
        score = card["scorecard"]
        assert score["data_mark"] == "discovery"
        assert score["folds"] is None
        assert isinstance(score["metrics"]["total_trades"], int)
        assert score["metrics"]["profit_factor"] < 1
    # Re-recorded on the repaired majors window: neither took a trade. Their
    # ratios are not measured, and "no trades" is not "below 1".
    for aid in ("momentum-hunter", "safe-scalper"):
        card = cards[aid]
        assert card["copy_follow"] is False
        assert card["copy_follow_reason"] == "no_trades"
        m = card["scorecard"]["metrics"]
        assert m["total_trades"] == 0
        assert m["profit_factor"] is None and m["win_rate"] is None and m["sharpe_ratio"] is None
        assert m["total_return_pct"] == 0.0, "a flat book is measured; only its ratios are not"
    for aid in ("daily-vol-rotation", "alt-sweep"):
        assert cards[aid]["copy_follow"] is False
        assert cards[aid]["copy_follow_reason"] == "no_verdict"

    scored = {"metrics": {"profit_factor": 1, "total_trades": 3}, "data_mark": "discovery"}
    assert sc.follow_listing(scored, MISSING) == (True, "offered")
    never = {"metrics": {"profit_factor": 1, "total_trades": 0}, "data_mark": "discovery"}
    assert sc.follow_listing(never, ELIGIBLE) == (False, "no_trades"), (
        "no trades is no verdict, whatever the ratio field says or a record grants")
    below = {"metrics": {"profit_factor": 0.99, "total_trades": 4}, "data_mark": "discovery"}
    assert sc.follow_listing(below, MISSING) == (False, "below_one")
    zero = {"metrics": {"profit_factor": 0, "total_trades": 1}, "data_mark": "discovery"}
    assert sc.follow_listing(zero, MISSING) == (False, "below_one")
    assert sc.follow_listing(zero, ELIGIBLE) == (True, "offered")
    assert sc.follow_listing(zero, UNREADABLE) == (False, "eligibility_unreadable")
    unread = {"metrics": {"profit_factor": None, "total_trades": 4}, "data_mark": "discovery"}
    assert sc.follow_listing(unread, MISSING) == (False, "no_verdict")
    assert sc.follow_listing(None, ELIGIBLE) == (False, "no_verdict")
    assert sc.follow_listing({"omitted": "No track record is published."}, ELIGIBLE) == (
        False, "no_verdict")

    monkeypatch.setattr(sc, "_ELIGIBILITY_ROOT", str(tmp_path))
    body = {"schema": 1, "strategy_hash": "presets/full-scan",
            "verdict": "survives", "stage": "minimum"}
    path = record_path("presets/full-scan", tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(body))
    again = {c["id"]: c for c in sc.catalog()}
    assert again["full-scan"]["copy_follow"] is True
    assert again["full-scan"]["copy_follow_reason"] == "offered"
    assert again["safe-scalper"]["copy_follow"] is False
    assert read_eligibility("a" * 64, tmp_path).state == MISSING


def test_folds_pass_through_and_a_missing_block_is_not_zero(tmp_path, monkeypatch):
    card = {
        "dataset": "majors_1h", "dataset_hash": "abc", "honest": True,
        "metrics": {
            "profit_factor": 1.2, "total_trades": 3, "total_return_pct": 1,
            "win_rate": 0.5, "max_drawdown_pct": 1, "sharpe_ratio": 0.1,
        },
        "folds": {"requested": 6, "run": 6, "profitable": 0},
    }
    directory = tmp_path / "scorecards"
    directory.mkdir()
    path = directory / "dip-sniper.json"
    path.write_text(json.dumps(card))
    monkeypatch.setattr(sc, "_SCORECARD_DIR", str(directory))
    loaded = sc._load_scorecard("dip-sniper")
    # A card recorded before the traded count passes its counts through,
    # and its traded count is None: not recorded, never zero folds traded.
    assert loaded["folds"] == {"requested": 6, "run": 6, "profitable": 0, "traded": None}
    assert loaded["data_mark"] == "discovery"
    assert loaded["metrics"]["profit_factor"] == 1.2
    card["folds"] = {"run": "6", "profitable": True}
    path.write_text(json.dumps(card))
    assert sc._load_scorecard("dip-sniper")["folds"] is None
    card.pop("folds")
    path.write_text(json.dumps(card))
    assert sc._load_scorecard("dip-sniper")["folds"] is None


def test_the_lineup_note_is_one_paragraph():
    note = sc.catalogue_note()
    assert note.count("Every agent is") == 1
    assert "percent and ratio only" in note
    assert "A card with no track record has none." in note
    assert "leaderboard" in note
    assert "$" not in note
    src = inspect.getsource(
        __import__("bot.web.user_gateway", fromlist=["x"]).handle_strategies_public)
    assert "catalogue_note()" in src
    assert src.count("Every agent is") == 0


def test_public_gateway_route_is_registered_no_auth():
    src = inspect.getsource(__import__("bot.web.user_gateway", fromlist=["x"]))
    assert 'add_get("/public/strategies", handle_strategies_public)' in src
    h = inspect.getsource(
        __import__("bot.web.user_gateway", fromlist=["x"]).handle_strategies_public)
    # Public by construction — no per-user guard, and it serves the catalogue.
    assert "_guard_user" not in h
    assert "strategy_catalog.catalog()" in h


def test_a_card_the_live_bot_does_not_run_says_who_runs_it():
    # The sentence is a claim about a backtest, so it is held to the card's
    # own track record: "the frozen backtest runs it" only beside one, and a
    # preset without one says why there is none.
    by_slug = {sc._slug(k): v for k, v in RunStrategySkill.PRESETS.items()}
    seen = set()
    for c in sc.catalog():
        cfg = by_slug[c["id"]]
        if sc.live_runs(cfg):
            assert sc.NOT_RUN_LIVE not in c["how"]
            continue
        seen.add(c["id"])
        measured = isinstance(c.get("scorecard"), dict) and "metrics" in c["scorecard"]
        assert ("The frozen backtest runs it." in c["how"]) is measured, c["id"]
        if not measured:
            assert c["scorecard"] and c["scorecard"].get("omitted"), c["id"]
    assert seen == {"eth-ma-trend", "alt-sweep", "daily-vol-rotation", "limit-scanner",
                    "multi-trend", "daily-trend"}
    rotation = sc.get_agent("daily-vol-rotation")
    assert "No backtest evaluates it either." in rotation["how"]
    sleeve = sc.get_agent("daily-trend")
    assert "the pre-registered daily study that passed its bar is in the engineering log" in sleeve["how"]
    assert "last closed daily bars" in sleeve["how"] and "1h bars" not in sleeve["how"]
    alt = sc.get_agent("alt-sweep")
    assert "A backtest of it opens nothing" in alt["how"]
    assert "because a run of it does not size a fill" in alt["how"]
    assert "for this universe" not in alt["how"]


# ── a refused record is not "no record" (review of the sixty PRs, #497) ──


def test_a_refused_record_is_said_as_refused():
    from bot.core.live_eligibility import MALFORMED, MISMATCH, NO_STAGE, NOT_SURVIVES
    zero = {"metrics": {"profit_factor": 0, "total_trades": 1}, "data_mark": "discovery"}
    assert sc.follow_listing(zero, MISMATCH) == (False, "eligibility_refused")
    assert sc.follow_listing(zero, MALFORMED) == (False, "eligibility_refused")
    # A record that says the preset does not survive is the "no record says
    # it survives" sentence, which is true of it.
    assert sc.follow_listing(zero, NOT_SURVIVES) == (False, "below_one")
    assert sc.follow_listing(zero, NO_STAGE) == (False, "below_one")
    # Profit factor at or above 1 never asks.
    one = {"metrics": {"profit_factor": 1.1, "total_trades": 9}, "data_mark": "discovery"}
    assert sc.follow_listing(one, MISMATCH) == (True, "offered")


def test_a_record_written_by_the_readme_is_honoured_and_a_code_hash_is_refused(tmp_path, monkeypatch):
    """The README now says what the preset record names: itself."""
    import re as _re
    from pathlib import Path as _Path

    readme = (_Path(__file__).resolve().parents[1] / "benchmark" / "eligibility"
              / "README.md").read_text(encoding="utf-8")
    block = readme[readme.index("## A preset's record"):]
    example = json.loads(_re.search(r"```json\n(.*?)```", block, _re.S).group(1))
    assert example["strategy_hash"] == "presets/full-scan"
    monkeypatch.setattr(sc, "_ELIGIBILITY_ROOT", str(tmp_path))
    path = record_path("presets/full-scan", tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(example))
    assert sc._preset_eligibility_state("full-scan") == ELIGIBLE
    path.write_text(json.dumps({**example, "strategy_hash": "a" * 64}))
    assert sc._preset_eligibility_state("full-scan") == "mismatch"


def test_the_three_lists_of_withheld_reasons_are_one_list():
    """The producer, the copy door's set and the painter's sentences."""
    import ast
    import re as _re
    from pathlib import Path as _Path

    root = _Path(__file__).resolve().parents[1]
    tree = ast.parse((root / "bot/core/strategy_catalog.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
              and n.name == "follow_listing")
    produced = {n.value.elts[1].value for n in ast.walk(fn)
                if isinstance(n, ast.Return) and isinstance(n.value, ast.Tuple)
                and isinstance(n.value.elts[1], ast.Constant)} - {"offered"}
    copy_js = (root / "app/routes/copy.js").read_text(encoding="utf-8")
    listed = set(_re.findall(r"'(\w+)'", _re.search(
        r"WITHHELD_REASONS = new Set\(\[(.*?)\]\)", copy_js, _re.S).group(1)))
    painter = (root / "app/public/js/agent-scorecard.js").read_text(encoding="utf-8")
    worded = set(_re.findall(r"reason === '(\w+)'", painter))
    assert produced == listed == worded, (produced, listed, worded)
    assert "eligibility_refused" in produced
