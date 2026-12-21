"""The /fullscan card's shadow fills as `limit_shadow.REALISTIC` does, and scores net R.

The 20 Dec 2026 `/fullscan` math review, measurement items M1, M2 and M6.

M1. `bot/core/scan_replay.py` replays a ledger under a `FillSpec` and read only
its offset and its expiry: every spec filled on a touch, so a "realistic"
replay was not one. A spec that carries the resting-fill knobs now fills
through `decide_resting_fill`, the function `limit_shadow.simulate` asks, so
there is one reading of REALISTIC: 5 bp of trade-through qualifies a bar, 10
bp fills it whatever the queue, and between the two the seeded draw decides.
A bare touch does not fill. The fill rate is reported per gate, in the replay
and in the live ledger.

M2. A replayed trade is scored net: ``(R - c_x - c_f) / (1 + c_l)``, with
``c_x = (f_in + f_exit) / rho`` and ``c_l = (f_in + f_sl) / rho``. A resting
fill pays maker in, a fill at the signal close pays taker, the stop leg is
always taker, and funding is priced only from prints that were read; a print
nobody read leaves the trade "unpriced", never at zero. The card's net R:R is
the same formula, which `net_reward_risk` already priced leg by leg.

M6. A card whose first target sits past the extreme of the bars its structure
target reads is TAGGED (never refused, never hidden), and a Deep Scan shadow
row carries the tag so it can be measured apart.
"""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from bot.backtest.limit_fill import decide_resting_fill
from bot.config import CONFIG, ScanSetupConfig
from bot.core import limit_shadow as ls
from bot.core import trade_costs as tc
from bot.core.scan_levels import TP_R_MULTIPLE, TP_STRUCTURE, scan_levels
from bot.core.scan_replay import BAR_15M_SEC, CLOSED, OPEN, UNFILLED, replay, replay_row
from bot.core.shadow_book import ShadowBook

T0 = 1_766_000_000 - (1_766_000_000 % BAR_15M_SEC)   # a 15m boundary
ENTRY, SL, TP = 100.0, 98.0, 104.0


def _row(i=0, *, side="LONG", gates=("RISK_REWARD: 1.2 < 1.5",), created=None, **kw):
    entry, sl, tp = (ENTRY, SL, TP) if side == "LONG" else (ENTRY, 102.0, 96.0)
    row = {"id": f"R{i}", "symbol": f"S{i}/USDT", "direction": side, "entry": entry,
           "sl": sl, "tp": tp, "gates": list(gates), "gate": gates[0] if gates else "",
           "created_ts": float(T0 + BAR_15M_SEC + 60 if created is None else created)}
    row.update(kw)
    return row


def _bars(probe_low, *, side="LONG", after=(), n_after=24):
    """A signal bar, the bar the order is placed in, a probe bar, then a flat
    market that touches nothing (or ``after``'s bars)."""
    if side == "LONG":
        flat = (100.6, 100.9, 100.4, 100.7)
        probe = (100.5, 100.8, probe_low, 100.6)
    else:
        flat = (99.4, 99.6, 99.1, 99.3)
        probe = (99.5, 2 * ENTRY - probe_low, 99.2, 99.4)
    out = [[T0, 100.8, 101.0, 100.6, 100.8],               # signal bar: closes 100.8
           [T0 + BAR_15M_SEC, *flat],                      # the bar the order is placed in
           [T0 + 2 * BAR_15M_SEC, *probe]]
    ts = T0 + 3 * BAR_15M_SEC
    for b in after:
        out.append([ts, *b])
        ts += BAR_15M_SEC
    for _ in range(n_after):
        out.append([ts, *flat])
        ts += BAR_15M_SEC
    return out


REAL = ls.realistic_fill(ls.wall_clock_spec(None))
TOUCH = ls.wall_clock_spec(None)


# ── M1: one reading of REALISTIC ────────────────────────────────────────


def test_the_realistic_spec_carries_realistics_own_knobs():
    for k in ("through_bp", "queue_p", "queue_sure_bp"):
        assert getattr(REAL, k) == getattr(ls.REALISTIC, k), k
    assert (REAL.through_bp, REAL.queue_p, REAL.queue_sure_bp) == (5.0, 0.5, 10.0)
    # It keeps the spec it was made from: offset and expiry are the card's.
    tied = ls.realistic_fill(ls.bar_tied_spec(0.15))
    assert tied.offset_atr == 0.15 and tied.expiry == "bar_tied"
    assert tied.name != ls.bar_tied_spec(0.15).name


def test_a_touch_fills_a_touch_spec_and_not_a_realistic_one():
    row, bars = _row(), _bars(ENTRY)          # the low prints the limit, 0 bp through
    assert replay_row(row, bars, TOUCH)["status"] in (CLOSED, OPEN)
    assert replay_row(row, bars, REAL)["status"] == UNFILLED


def test_four_basis_points_through_is_still_not_a_fill():
    row, bars = _row(), _bars(ENTRY * (1 - 4 / 10_000))
    assert replay_row(row, bars, REAL)["status"] == UNFILLED


def test_ten_basis_points_through_fills_whatever_the_queue():
    for i in range(12):
        row = _row(i, created=T0 + BAR_15M_SEC + 60 + i)
        got = replay_row(row, _bars(ENTRY * (1 - 10 / 10_000)), REAL)
        assert got["status"] in (CLOSED, OPEN), (i, got)


def test_between_five_and_ten_the_seeded_queue_decides_as_limit_fill_does():
    """The replay flips the coin `decide_resting_fill` flips: same order,
    same bar, same answer. Both arms must occur, or the sweep measured one."""
    low = ENTRY * (1 - 7 / 10_000)
    seen = set()
    for i in range(40):
        created = T0 + BAR_15M_SEC + 60 + 7 * i
        row = _row(i, created=created)
        bars = _bars(low)
        probe = bars[2]
        order = {"idea": SimpleNamespace(asset=row["symbol"], direction="LONG"),
                 "px": ENTRY, "placed_ts": float(created)}
        bar = SimpleNamespace(timestamp=float(probe[0]), open=probe[1], high=probe[2],
                              low=probe[3], close=probe[4])
        want = decide_resting_fill(ls._Cfg(REAL), order, bar) == "fill"
        got = replay_row(row, bars, REAL)["status"] in (CLOSED, OPEN)
        assert got == want, (i, got, want)
        seen.add(got)
    assert seen == {True, False}, "the sweep reached one arm of the queue only"


def test_the_bar_the_order_was_placed_in_does_not_fill_it():
    """A bar that opened before the order existed printed its low before the
    order rested: `decide_resting_fill` answers `rest`, the touch does not."""
    row = _row(created=T0 + BAR_15M_SEC + 60)
    deep = ENTRY * (1 - 20 / 10_000)
    bars = _bars(100.4)
    bars[1] = [T0 + BAR_15M_SEC, 100.6, 100.9, deep, 100.7]   # placed mid-bar
    assert replay_row(row, bars, TOUCH)["status"] in (CLOSED, OPEN)
    assert replay_row(row, bars, REAL)["status"] == UNFILLED


def test_the_fill_rate_is_reported_per_gate():
    sure, miss = ENTRY * (1 - 12 / 10_000), ENTRY
    rows = [_row(0, gates=["RISK_REWARD: x"]), _row(1, gates=["RISK_REWARD: y"]),
            _row(2, gates=["LIQUIDITY: z", "RISK_REWARD: w"]), _row(3, gates=["LIQUIDITY: v"])]
    bars = {rows[0]["symbol"]: _bars(sure), rows[1]["symbol"]: _bars(miss),
            rows[2]["symbol"]: _bars(sure), rows[3]["symbol"]: _bars(miss)}
    got = replay(rows, bars, REAL)["by_gate"]
    assert got["RISK_REWARD"]["with_bars"] == 3 and got["RISK_REWARD"]["filled"] == 2
    assert got["RISK_REWARD"]["fill_rate"] == pytest.approx(2 / 3)
    assert got["LIQUIDITY"]["fill_rate"] == pytest.approx(1 / 2)
    # A gate no row with bars named has no rate, not a 0% one.
    rows.append(_row(4, gates=["CONFIDENCE: q"]))
    assert replay(rows, bars, REAL)["by_gate"]["CONFIDENCE"]["fill_rate"] is None


def test_the_live_ledger_reports_its_fill_rate_per_gate(tmp_path):
    book = ShadowBook(state_file=str(tmp_path / "sb.json"))

    def idea(sym):
        return SimpleNamespace(id=sym, asset=sym, entry_price=ENTRY, stop_loss=SL,
                               take_profit=TP, strategy_type="swing",
                               direction=SimpleNamespace(value="LONG"))
    for i, (gate, filled) in enumerate([("A: x", True), ("A: y", False), ("A: z", False),
                                        ("B: w", True)]):
        tr = book.record_rejection(idea(f"S{i}/USDT"), [gate], gate, ref_price=101.0,
                                   now_ts=float(T0), scope="all_checks")
        if filled:
            tr.update(status="closed", outcome="tp", r=2.0, fill_ts=T0 + 60.0, exit_ts=T0 + 600.0)
        else:
            tr.update(status="never_filled", exit_ts=T0 + 20_000.0)
    pend = book.record_rejection(idea("P/USDT"), ["C: p"], "C", ref_price=101.0,
                                 now_ts=float(T0), scope="all_checks")
    assert pend["status"] == "pending"
    rep = book.gate_fill_report()
    assert rep["A"]["filled"] == 1 and rep["A"]["never_filled"] == 2
    assert rep["A"]["fill_rate"] == pytest.approx(1 / 3)
    assert rep["B"]["fill_rate"] == pytest.approx(1.0)
    assert rep["A"]["fill_model"] == "touch"
    # A pending row has not been decided: no rate, never a 0%.
    assert rep["C"]["fill_rate"] is None and rep["C"]["pending"] == 1


# ── M2: net R, one formula ──────────────────────────────────────────────


def test_net_r_is_the_reviews_formula():
    rho = 0.02
    f_in = tc.leg_rate_pct(tc.MAKER) / 100.0
    f_tp = tc.leg_rate_pct(tc.EXIT_LIQUIDITY) / 100.0
    f_sl = tc.leg_rate_pct(tc.STOP_LIQUIDITY) / 100.0
    c_w, c_l = (f_in + f_tp) / rho, (f_in + f_sl) / rho
    got = tc.net_r_multiple(2.0, rho, entry_liquidity=tc.MAKER,
                            exit_liquidity=tc.EXIT_LIQUIDITY)
    assert got == pytest.approx((2.0 - c_w) / (1.0 + c_l))
    assert got < 2.0
    # A full stop is exactly one net R: the risk leg already carries its fees.
    assert tc.net_r_multiple(-1.0, rho, entry_liquidity=tc.MAKER,
                             exit_liquidity=tc.STOP_LIQUIDITY) == pytest.approx(-1.0)
    # Funding paid is a cost in R, over the same denominator.
    paid = tc.net_r_multiple(2.0, rho, entry_liquidity=tc.MAKER,
                             exit_liquidity=tc.EXIT_LIQUIDITY, funding_frac=0.0004)
    assert paid == pytest.approx((2.0 - c_w - 0.0004 / rho) / (1.0 + c_l))
    for junk in (0.0, -0.01, float("nan"), None):
        assert tc.net_r_multiple(2.0, junk, entry_liquidity=tc.MAKER,
                                 exit_liquidity=tc.TAKER) is None


def test_the_risk_leg_is_the_stops_whatever_leg_the_trade_left_on():
    """``c_l`` prices the stop, the leg the risk is measured on, even for a
    trade that left at a resting (maker) target: the two legs differ there."""
    rho = 0.02
    f_in, f_mk = tc.leg_rate_pct(tc.MAKER) / 100.0, tc.leg_rate_pct(tc.MAKER) / 100.0
    f_sl = tc.leg_rate_pct(tc.STOP_LIQUIDITY) / 100.0
    assert f_sl != f_mk, "the fixture cannot tell the two legs apart"
    got = tc.net_r_multiple(2.0, rho, entry_liquidity=tc.MAKER, exit_liquidity=tc.MAKER)
    assert got == pytest.approx((2.0 - (f_in + f_mk) / rho) / (1.0 + (f_in + f_sl) / rho))


def test_the_card_net_rr_is_the_same_formula_priced_leg_by_leg():
    e, s, t = 100.0, 98.0, 104.0
    costed = tc.net_reward_risk(e, s, t, order_type="limit")
    ef = tc.fee_usd(e, tc.leg_rate_pct(tc.MAKER))
    tf = tc.fee_usd(t, tc.leg_rate_pct(tc.EXIT_LIQUIDITY))
    sf = tc.fee_usd(s, tc.leg_rate_pct(tc.STOP_LIQUIDITY))
    risk = e - s
    assert costed.net == pytest.approx(((t - e) / risk - (ef + tf) / risk) / (1 + (ef + sf) / risk))
    # And the review's rates-at-entry form agrees to well under a hundredth.
    approx = tc.net_r_multiple(2.0, risk / e, entry_liquidity=tc.MAKER,
                               exit_liquidity=tc.EXIT_LIQUIDITY)
    assert costed.net == pytest.approx(approx, abs=1e-3)


def test_the_stop_leg_is_taker_even_if_take_profits_one_day_rest(monkeypatch):
    """`EXIT_LIQUIDITY` is the take-profit's leg. A stop is a trigger that
    crosses the book when it fires, so the day a target rests as maker the
    stop must still be charged taker."""
    e, s, t = 100.0, 98.0, 104.0
    before = tc.net_reward_risk(e, s, t, order_type="limit")
    monkeypatch.setattr(tc, "EXIT_LIQUIDITY", tc.MAKER)
    after = tc.net_reward_risk(e, s, t, order_type="limit")
    maker, taker = tc.leg_rate_pct(tc.MAKER), tc.leg_rate_pct(tc.TAKER)
    assert after.cost_pct == pytest.approx(maker + taker * s / e)
    assert after.cost_pct == pytest.approx(before.cost_pct)
    assert after.net > before.net, "the target leg did move to maker"


def test_a_replayed_trade_is_scored_net_with_its_own_entry_leg():
    sure = ENTRY * (1 - 12 / 10_000)
    win = _bars(sure, after=[(100.5, TP + 0.5, 100.2, TP)])
    lose = _bars(sure, after=[(100.2, 100.4, SL - 0.5, SL - 0.2)])
    rho = (ENTRY - SL) / ENTRY
    w = replay_row(_row(), win, REAL)
    assert (w["status"], w["exit"], w["entry_liquidity"]) == (CLOSED, "tp", tc.MAKER)
    assert w["net_r"] == pytest.approx(tc.net_r_multiple(
        w["r"], rho, entry_liquidity=tc.MAKER, exit_liquidity=tc.EXIT_LIQUIDITY))
    assert w["net_r"] < w["r"]
    lo = replay_row(_row(), lose, REAL)
    assert (lo["exit"], lo["r"]) == ("sl", -1.0)
    assert lo["net_r"] == pytest.approx(-1.0)
    # A limit already through the signal close is a taker fill at once.
    now = replay_row(_row(entry=100.9, sl=98.9, tp=104.9), win, REAL)
    assert now["entry_liquidity"] == tc.TAKER
    # Without prints, funding is unpriced: said, not zeroed.
    assert w["funding"] == "unpriced" and w["funding_r"] is None
    summary = replay([_row()], {"S0/USDT": win}, REAL)
    assert summary["funding"] == "unpriced"
    assert summary["avg_net_r"] == pytest.approx(w["net_r"])


def test_funding_is_priced_from_prints_that_bracket_the_trade():
    sure = ENTRY * (1 - 12 / 10_000)
    bars = _bars(sure, after=[(100.6, 100.9, 100.4, 100.7)] * 8 + [(100.5, TP + 0.5, 100.2, TP)])
    row = _row()
    fill_s, exit_s = bars[2][0], bars[3 + 8][0]
    prints = [((fill_s - 3600) * 1000, 0.0001), (((fill_s + exit_s) // 2) * 1000, 0.0001),
              ((exit_s + 3600) * 1000, 0.0001)]
    got = replay_row(row, bars, REAL, funding_prints=prints)
    assert got["funding"] == "priced"
    rho = (ENTRY - SL) / ENTRY
    assert got["net_r"] == pytest.approx(tc.net_r_multiple(
        got["r"], rho, entry_liquidity=tc.MAKER, exit_liquidity=tc.EXIT_LIQUIDITY,
        funding_frac=0.0001))
    # A gap wider than a funding interval is a print nobody read.
    gappy = [((fill_s - 9 * 3600) * 1000, 0.0001), prints[2]]
    assert replay_row(row, bars, REAL, funding_prints=gappy)["funding"] == "unpriced"
    every = replay([row], {row["symbol"]: bars}, REAL, funding={row["symbol"]: prints})
    assert every["funding"] == "priced"


# ── M6: a first target past the 20-bar extreme is tagged, not refused ───


def _cfg(**over) -> ScanSetupConfig:
    return dataclasses.replace(ScanSetupConfig(), **over)


def test_an_r_multiple_target_past_the_extreme_is_tagged():
    highs = [101.0] * 20
    lows = [99.0] * 20
    lv = scan_levels("LONG", 100.0, 1.0, highs=highs, lows=lows, cfg=_cfg())
    assert lv.tp_basis == TP_R_MULTIPLE and lv.tp1 > max(highs)
    assert lv.tp1_past_extreme is True
    short = scan_levels("SHORT", 100.0, 1.0, highs=highs, lows=lows, cfg=_cfg())
    assert short.tp1 < min(lows) and short.tp1_past_extreme is True


def test_a_structure_target_is_not_past_its_own_extreme():
    highs = [100.0 + 0.5 * i for i in range(20)]
    lows = [99.0] * 20
    lv = scan_levels("LONG", 100.0, 1.0, highs=highs, lows=lows, cfg=_cfg())
    assert lv.tp_basis == TP_STRUCTURE and lv.tp1_past_extreme is False


def test_no_bars_is_no_reading_of_the_extreme():
    lv = scan_levels("LONG", 100.0, 1.0, cfg=_cfg())
    assert lv is not None and lv.tp1_past_extreme is None


def test_a_tagged_card_is_still_a_card(monkeypatch):
    from bot.skills.scan_skill import _build_scan_payload
    row = {"sym": "ETH/USDT", "price": 100.0, "dir": "LONG", "score": 0.7, "rsi": 55.0,
           "atr": 1.0, "vol_ratio": 1.4, "patterns": [], "sma20": 99.0, "sma50": 98.0,
           "bar_highs": tuple([101.0] * 20), "bar_lows": tuple([99.0] * 20)}
    (card,) = _build_scan_payload([row], None)["entry_cards"]
    assert card["tp1_past_extreme"] is True


def test_deep_scan_shadow_rows_carry_the_tag_and_are_measured_apart(tmp_path):
    from bot.core import deepscan_shadow as dsh
    from bot.core.deepscan_score import stamp_levels
    book = ShadowBook(state_file=str(tmp_path / "ds.json"))
    flat = {"symbol": "A/USDT", "price": 100.0, "direction": "LONG", "rsi": 55.0,
            "vol_ratio": 2.0, "tf": "4h"}
    tagged = stamp_levels(dict(flat), atr=1.0, highs=[101.0] * 20, lows=[99.0] * 20,
                          cfg=CONFIG.scan)
    plain = stamp_levels(dict(flat, symbol="B/USDT"), atr=1.0,
                         highs=[100.0 + 0.5 * i for i in range(20)], lows=[99.0] * 20,
                         cfg=CONFIG.scan)
    assert tagged["tp1_past_extreme"] is True and plain["tp1_past_extreme"] is False
    assert dsh.record_hits([tagged, plain], book=book, now_ts=float(T0)) == 2
    rows = {r["symbol"]: r for r in book._trades}
    assert rows["A/USDT"]["tags"] == ["tp1_past_extreme"]
    assert "tags" not in rows["B/USDT"]
    for r in book._trades:
        r.update(status="closed", outcome="tp", r=2.0, fill_ts=T0 + 60.0)
    rep = book.tag_report()
    assert rep["tp1_past_extreme"]["closed"] == 1
    assert rep["untagged"]["closed"] == 1
    assert rep["tp1_past_extreme"]["avg_r_after_fees"] < 2.0


def test_shadow_prints_the_deep_scan_tag_line_only_once_a_row_closed(tmp_path):
    from bot.core import deepscan_shadow as dsh
    from bot.core.deepscan_score import stamp_levels
    book = ShadowBook(state_file=str(tmp_path / "ds.json"))
    assert dsh.tag_line(book) == "", "an empty ledger is not a line of dashes"
    flat = {"symbol": "A/USDT", "price": 100.0, "direction": "LONG", "rsi": 55.0,
            "vol_ratio": 2.0, "tf": "4h"}
    hit = stamp_levels(dict(flat), atr=1.0, highs=[101.0] * 20, lows=[99.0] * 20,
                       cfg=CONFIG.scan)
    dsh.record_hits([hit], book=book, now_ts=float(T0))
    assert dsh.tag_line(book) == "", "a pending row has not closed"
    book._trades[0].update(status="closed", outcome="tp", r=2.0, fill_ts=T0 + 60.0)
    line = dsh.tag_line(book)
    avg = book.tag_report()["tp1_past_extreme"]["avg_r_after_fees"]
    assert "1 closed" in line and f"{avg:+.2f}R" in line
    assert "the rest 0 closed, avg —" in line


def test_the_shadow_board_prints_each_gates_fill_rate_and_no_rate_when_undecided(tmp_path):
    book = ShadowBook(state_file=str(tmp_path / "sb.json"))

    def idea(sym):
        return SimpleNamespace(id=sym, asset=sym, entry_price=ENTRY, stop_loss=SL,
                               take_profit=TP, strategy_type="swing",
                               direction=SimpleNamespace(value="LONG"))
    for i, status in enumerate(["closed", "never_filled", "never_filled"]):
        tr = book.record_rejection(idea(f"A{i}/USDT"), ["AAA: x"], "AAA", ref_price=101.0,
                                   now_ts=float(T0 + i * 14400), scope="all_checks")
        if status == "closed":
            tr.update(status="closed", outcome="tp", r=2.0, fill_ts=tr["created_ts"] + 60)
        else:
            tr.update(status="never_filled", exit_ts=tr["created_ts"] + 20_000.0)
    tr = book.record_rejection(idea("B/USDT"), ["BBB: x"], "BBB", ref_price=101.0,
                               now_ts=float(T0), scope="all_checks")
    tr.update(status="closed", outcome="sl", r=-1.0, fill_ts=T0 + 60.0)
    out = book.render_report()
    line = next(ln for ln in out.splitlines() if "Filled (ticker touch)" in ln)
    assert "AAA 33% of 3" in line and "BBB 100% of 1" in line
    # A gate whose only limit is still resting prints no rate at all.
    book.record_rejection(idea("C/USDT"), ["CCC: x"], "CCC", ref_price=101.0,
                          now_ts=float(T0), scope="all_checks")
    assert "CCC" not in next(ln for ln in book.render_report().splitlines()
                             if "Filled (ticker touch)" in ln)
