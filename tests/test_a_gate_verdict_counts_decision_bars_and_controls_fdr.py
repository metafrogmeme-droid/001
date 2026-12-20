"""A shadow gate's verdict: t on an effective n, and FDR across the cells.

The 20 Dec 2026 `/fullscan` math review, measurement item M3.

The ledger flagged a gate from a 95% normal interval on its sole-cause R from
ten rows up. Two things made that interval too narrow:

* **The rows are not independent.** One sweep refuses several symbols on the
  same 4h decision bar, and they ride the same market. The effective sample is
  ``n / (1 + (m_bar - 1) * rho_hat)``: ``m_bar`` rows a decision bar on
  average, ``rho_hat`` their intra-bar correlation (one-way ANOVA). A sample
  whose every row came from one bar is one observation of the market.
* **A normal quantile at n = 10 is a t quantile at 9 degrees of freedom,
  understated.** A verdict's quantile is Student's t at ``n_eff - 1``. The
  default interval stays normal: the website scoreboard's JS twin and the
  PoC retest read it.

And the ledger flags many gates and many gate x regime cells at once, so a
verdict is flagged only where Benjamini-Hochberg at ``q = 0.10`` keeps it
across its family. The sample judged is the sole-cause subset AFTER FEES
(M2): a blocked trade that would have won before fees and lost after them did
not cost the gate anything.
"""
from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from bot.core import scan_stats as st
from bot.core import shadow_book as sb
from bot.core.shadow_book import (
    MIN_GATE_TRADES,
    SCOPE_ALL_CHECKS,
    ShadowBook,
    gate_verdict,
    mean_r_interval,
    r_after_fees,
)

BAR = st.DECISION_BAR_SEC
T0 = 1_766_000_000 - (1_766_000_000 % BAR)


# ── the quantile, the p-value, the design effect, BH ───────────────────


@pytest.mark.parametrize("df,want", [(1, 12.7062), (2, 4.3027), (9, 2.2622),
                                     (30, 2.0423), (1e7, 1.9600)])
def test_the_t_quantile_is_students(df, want):
    assert st.t_ppf(0.975, df) == pytest.approx(want, abs=2e-4)


def test_the_t_quantile_takes_a_fractional_df_and_is_monotone():
    a, b, c = st.t_ppf(0.975, 2.0), st.t_ppf(0.975, 2.5), st.t_ppf(0.975, 3.0)
    assert a > b > c
    assert st.t_ppf(0.975, 0.0) is None and st.t_ppf(1.0, 5) is None


def test_the_two_sided_p_is_the_quantiles_inverse():
    for df in (1, 4, 9, 40):
        assert st.t_two_sided_p(st.t_ppf(0.975, df), df) == pytest.approx(0.05, abs=1e-6)
    assert st.t_two_sided_p(0.0, 5) == pytest.approx(1.0)


def test_singleton_bars_leave_n_as_it_is():
    d = st.design_effect([0.1, -0.4, 2.0, -1.0], [1, 2, 3, 4])
    assert d["n_eff"] == pytest.approx(4.0) and d["m_bar"] == 1.0


def test_identical_rows_inside_a_bar_count_as_one_row():
    vals = [2.0] * 5 + [-1.0] * 5 + [0.5] * 5
    bars = [1] * 5 + [2] * 5 + [3] * 5
    d = st.design_effect(vals, bars)
    assert d["rho_hat"] == pytest.approx(1.0)
    assert d["n_eff"] == pytest.approx(3.0)


def test_independent_looking_bars_keep_most_of_n():
    vals = [2.0, -1.0, 2.0, -1.0] * 4
    bars = [i // 2 for i in range(16)]                 # pairs that disagree
    d = st.design_effect(vals, bars)
    assert d["rho_hat"] == pytest.approx(0.0) and d["n_eff"] == pytest.approx(16.0)


def test_one_decision_bar_is_one_observation():
    d = st.design_effect([2.0, 1.8, 2.1, -1.0], [7, 7, 7, 7])
    assert d["n_eff"] == pytest.approx(1.0)


def test_bh_keeps_what_its_step_up_keeps():
    assert st.bh_reject([0.001, 0.02, 0.04, 0.5], q=0.10) == [True, True, True, False]
    # One p of 0.03 among ten has to clear 0.01.
    ps = [0.03] + [0.9] * 9
    assert st.bh_reject(ps, q=0.10) == [False] * 10
    # A p nobody computed is not a test and is never rejected.
    assert st.bh_reject([None, 0.001], q=0.10) == [False, True]


# ── a verdict's interval is t on n_eff; the default stays the normal one ──


def test_a_gate_verdict_reads_t_at_n_minus_one():
    n, vals = 10, [0.2, 0.4] * 5
    s, s2 = sum(vals), sum(v * v for v in vals)
    lo_t, hi_t = mean_r_interval(n, s, s2, student_t=True)
    lo_z, hi_z = mean_r_interval(n, s, s2)
    assert lo_t < lo_z and hi_t > hi_z
    var = (s2 - n * (s / n) ** 2) / (n - 1)
    assert hi_t - (s / n) == pytest.approx(st.t_ppf(0.975, n - 1) * math.sqrt(var / n), abs=1e-4)
    # The verdict's bounds ARE the t interval, not the default.
    lo, hi, _verdict = gate_verdict(n, s, s2)
    assert (lo, hi) == (lo_t, hi_t)


def test_the_default_interval_is_still_the_normal_one_its_twins_read():
    """`app/lib/inference.js` (the website setup scoreboard) and
    `poc_retest_record.shadow_verdict` read the default. M3 moves the ledger's
    gate verdicts to t by name and leaves those two surfaces where they were."""
    n, vals = 10, [0.2, 0.4] * 5
    s, s2 = sum(vals), sum(v * v for v in vals)
    var = (s2 - n * (s / n) ** 2) / (n - 1)
    lo, hi = mean_r_interval(n, s, s2)
    assert (lo, hi) == mean_r_interval(n, s, s2, z=1.96)
    assert hi - (s / n) == pytest.approx(1.96 * math.sqrt(var / n), abs=1e-4)


def test_a_smaller_effective_n_widens_it():
    vals = [0.2, 0.4] * 10
    s, s2 = sum(vals), sum(v * v for v in vals)
    full = mean_r_interval(20, s, s2, student_t=True)
    clustered = mean_r_interval(20, s, s2, n_eff=4.0, student_t=True)
    assert clustered[0] < full[0] and clustered[1] > full[1]
    assert mean_r_interval(20, s, s2, n_eff=1.0, student_t=True) is None
    # Both the quantile AND the standard error read n_eff, not n.
    var = (s2 - 20 * (s / 20) ** 2) / 19
    assert clustered[1] - s / 20 == pytest.approx(
        st.t_ppf(0.975, 3.0) * math.sqrt(var / 4.0), abs=1e-4)


# ── the shadow ledger's verdicts ────────────────────────────────────────


def _idea(sym, entry=100.0, sl=98.0, tp=104.0):
    return SimpleNamespace(id=sym, asset=sym, entry_price=entry, stop_loss=sl,
                           take_profit=tp, strategy_type="swing",
                           direction=SimpleNamespace(value="LONG"))


def _close(book, gates, r, *, bar, regime="TREND", sym=None, outcome="expired"):
    ts = float(T0 + bar * BAR + 60)
    tr = book.record_rejection(_idea(sym or f"S{len(book._trades)}/USDT"), gates,
                               "; ".join(gates), ref_price=101.0, now_ts=ts,
                               regime=regime, scope=SCOPE_ALL_CHECKS)
    assert tr is not None and tr["status"] == "pending"
    tr.update(status="closed", outcome=outcome, r=r, fill_ts=ts + 60.0, exit_ts=ts + 600.0)
    return tr


def test_after_fees_r_is_the_formula_on_the_rows_own_levels():
    tr = {"r": 2.0, "entry": 100.0, "sl": 98.0, "outcome": "tp",
          "created_ts": 1.0, "fill_ts": 61.0}
    from bot.core import trade_costs as tc
    assert r_after_fees(tr) == pytest.approx(tc.net_r_multiple(
        2.0, 0.02, entry_liquidity=tc.MAKER, exit_liquidity=tc.EXIT_LIQUIDITY))
    # Filled the moment it was recorded: a marketable order, taker in.
    now = dict(tr, fill_ts=1.0)
    assert r_after_fees(now) < r_after_fees(tr)
    assert r_after_fees(dict(tr, outcome="sl", r=-1.0)) == pytest.approx(-1.0)
    for junk in ({"r": None}, dict(tr, sl=100.0), dict(tr, entry=None)):
        assert r_after_fees(junk) is None
    # Without both times the entry leg is unknown: no figure, not the
    # cheaper maker leg (an unread creation time used to price as maker).
    for unread in (dict(tr, created_ts=None), dict(tr, fill_ts=None)):
        assert r_after_fees(unread) is None


def test_a_gate_that_eats_edge_before_fees_saves_money_after_them(tmp_path):
    """+0.03R a blocked trade before fees is about -0.01R after them, on a 2%
    stop: the trades this gate refused would have lost money, so it saved."""
    book = ShadowBook(state_file=str(tmp_path / "sb.json"))
    for i in range(24):
        _close(book, ["G: x"], 0.02 if i % 2 else 0.04, bar=i)
    g = book.gate_report()["G"]
    assert g["sole_avg_r"] == pytest.approx(0.03)
    assert g["sole_avg_r_after_fees"] < 0
    assert g["verdict"] == "saving"
    assert g["r_basis"] == "after_fees" and g["funding"] == "unpriced"


def test_rows_from_one_decision_bar_are_one_observation(tmp_path):
    """Both arms on one sample: spread over 24 bars it is a verdict; all on
    one bar it is no interval at all."""
    spread = ShadowBook(state_file=str(tmp_path / "a.json"))
    lumped = ShadowBook(state_file=str(tmp_path / "b.json"))
    for i in range(24):
        r = 1.6 if i % 3 else 1.2
        _close(spread, ["G: x"], r, bar=i)
        _close(lumped, ["G: x"], r, bar=0)
    a, b = spread.gate_report()["G"], lumped.gate_report()["G"]
    assert a["verdict"] == "eating_edge" and a["sole_n_eff"] == pytest.approx(24.0)
    assert b["sole_n_eff"] == pytest.approx(1.0)
    assert b["verdict"] is None and b["lower_r"] is None


def test_the_verdicts_across_gates_are_fdr_controlled(tmp_path):
    """A gate whose interval clears zero on its own can still be one of
    several looks: BH at 0.10 across the gates decides whether it is flagged."""
    book = ShadowBook(state_file=str(tmp_path / "sb.json"))
    strong = [1.5, 1.9] * 6
    # p = 0.035 after fees on 12 bars: inside its own 95% interval's reach
    # (p < 0.05), outside BH's at rank two of eight (2/8 x 0.10 = 0.025).
    marginal = [2.2, -1.0, 2.2, 2.2, -1.0, 2.2, 2.2, -1.0, 2.2, 2.2, -1.0, 2.2]
    for i, r in enumerate(strong):
        _close(book, ["STRONG: x"], r, bar=i)
    for i, r in enumerate(marginal):
        _close(book, ["MARGINAL: x"], r, bar=100 + i)
    noise = [(-1.0 if j % 2 else 1.2) for j in range(12)]
    for k in range(6):
        for i, r in enumerate(noise):
            _close(book, [f"NOISE{k}: x"], r, bar=200 + 20 * k + i)
    rep = book.gate_report()
    assert rep["STRONG"]["verdict"] == "eating_edge"
    m = rep["MARGINAL"]
    assert m["lower_r"] > 0, "the interval alone would flag it"
    assert m["p_value"] > 0.10 * 1 / 8 * 2, "and BH over eight gates does not"
    assert m["verdict"] == "undistinguished"
    assert rep["STRONG"]["fdr_q"] == pytest.approx(0.10)


def test_a_cell_too_thin_for_a_verdict_is_not_one_of_the_looks(tmp_path):
    """BH's family is the cells a verdict can be made for. Six gates of four
    rows each can flag nothing, so they do not dilute the two that can: the
    marginal gate (p 0.035) is rank two of two here, not of eight."""
    book = ShadowBook(state_file=str(tmp_path / "sb.json"))
    for i, r in enumerate([1.5, 1.9] * 6):
        _close(book, ["STRONG: x"], r, bar=i)
    marginal = [2.2, -1.0, 2.2, 2.2, -1.0, 2.2, 2.2, -1.0, 2.2, 2.2, -1.0, 2.2]
    for i, r in enumerate(marginal):
        _close(book, ["MARGINAL: x"], r, bar=100 + i)
    for k in range(6):
        for i in range(4):
            _close(book, [f"THIN{k}: x"], -1.0 if i % 2 else 1.2, bar=200 + 10 * k + i)
    rep = book.gate_report()
    assert all(rep[f"THIN{k}"]["p_value"] is not None for k in range(6))
    assert all(rep[f"THIN{k}"]["verdict"] is None for k in range(6))
    assert rep["MARGINAL"]["verdict"] == "eating_edge"


def test_every_gate_regime_cell_carries_an_fdr_controlled_verdict(tmp_path):
    book = ShadowBook(state_file=str(tmp_path / "sb.json"))
    for i in range(12):
        _close(book, ["G: x"], 1.5 if i % 2 else 1.9, bar=i, regime="TREND")
    for i in range(12):
        _close(book, ["G: x"], -1.0 if i % 2 else 1.2, bar=50 + i, regime="CHOP")
    for i in range(4):
        _close(book, ["G: x"], 1.5, bar=90 + i, regime="RANGE")
    cells = book.gate_regime_report()["G"]
    assert cells["TREND"]["verdict"] == "eating_edge"
    assert cells["CHOP"]["verdict"] == "undistinguished"
    # Too few to bound is no verdict, not a pass of the test.
    assert cells["RANGE"]["verdict"] is None and cells["RANGE"]["sole_n"] == 4
    # The charged figures every reader used are still there, unchanged.
    assert cells["TREND"]["n"] == 12
    assert cells["TREND"]["net_r"] == pytest.approx(sum(1.5 if i % 2 else 1.9 for i in range(12)))
    for c in cells.values():
        assert c["fdr_q"] == pytest.approx(0.10)


def test_the_regime_family_is_every_gates_cells_not_one_gates(tmp_path):
    """A cell that BH would keep among its own gate's cells (it is the only
    one) is one of eight across the ledger, and is not flagged there."""
    book = ShadowBook(state_file=str(tmp_path / "sb.json"))
    for i, r in enumerate([1.5, 1.9] * 6):
        _close(book, ["G: x"], r, bar=i)
    marginal = [2.2, -1.0, 2.2, 2.2, -1.0, 2.2, 2.2, -1.0, 2.2, 2.2, -1.0, 2.2]
    for i, r in enumerate(marginal):
        _close(book, ["H: x"], r, bar=100 + i)
    for k in range(6):
        for i in range(12):
            _close(book, [f"N{k}: x"], -1.0 if i % 2 else 1.2, bar=200 + 20 * k + i)
    cells = book.gate_regime_report()
    h = cells["H"]["TREND"]
    assert h["lower_r"] > 0 and 0.025 < h["p_value"] < 0.05
    assert h["verdict"] == "undistinguished"
    assert cells["G"]["TREND"]["verdict"] == "eating_edge"


def test_the_leaf_is_still_the_one_place_a_verdict_is_made(monkeypatch, tmp_path):
    seen = []

    def fake(n, sum_r, sum_r2, **kw):
        seen.append((n, kw.get("n_eff"), kw.get("fdr_pass")))
        return -9.0, 9.0, "planted"

    monkeypatch.setattr(sb, "gate_verdict", fake)
    book = ShadowBook(state_file=str(tmp_path / "sb.json"))
    for i in range(3):
        _close(book, ["G: x"], 2.0, bar=i)
    g = book.gate_report()["G"]
    assert g["verdict"] == "planted"
    assert seen == [(3, pytest.approx(3.0), True)]
    assert book.gate_regime_report()["G"]["TREND"]["verdict"] == "planted"


def test_the_floor_and_the_fdr_pass_both_live_in_the_leaf():
    lo, hi, v = gate_verdict(MIN_GATE_TRADES - 1, 20.0, 40.1)
    assert lo is not None and lo > 0 and v is None
    vals = [1.6, 1.2] * 10
    s, s2 = sum(vals), sum(x * x for x in vals)
    assert gate_verdict(20, s, s2)[2] == "eating_edge"
    assert gate_verdict(20, s, s2, fdr_pass=False)[2] == "undistinguished"
