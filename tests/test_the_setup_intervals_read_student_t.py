"""The setup surfaces read a mean-R interval at Student's t, not the normal z.

The 20 Dec 2026 `/fullscan` math review (M3) found the normal interval too
narrow on small samples: at ten rows z = 1.96 is 13% narrower than t at nine
degrees of freedom (2.262). PR #861 moved the shadow ledger's gate verdicts
to t. This file holds the two other readers of `shadow_book.mean_r_interval`
to the same instrument:

* `poc_retest_record.shadow_verdict`, the PoC retest's live verdict;
* the website setup scoreboard, through its JS twin `app/lib/inference.js`
  (held to the Python numbers by `app/test/setup_scoreboard_intervals.test.js`).

And it pins the one family left on the normal interval on purpose:
`arb_tracker.mean_interval`, the instrument of the arb verdict, the
live-vs-backtest parity edge and the analyze card's setup record. Those are
other published verdicts, judged apart; moving them is its own change, and
this test is the thing that change has to edit.
"""
from __future__ import annotations

import math

import pytest

from bot.core import scan_stats as st
from bot.core.arb_tracker import mean_interval
from bot.core.poc_retest_record import SetupOutcome, shadow_verdict
from bot.core.shadow_book import mean_r_interval


def _outcomes(wins: int, losses: int, win_r: float = 2.4) -> list[SetupOutcome]:
    return ([SetupOutcome("target", "d", r=win_r, trigger_index=0)] * wins
            + [SetupOutcome("stop", "d", r=-1.0, trigger_index=0)] * losses)


def _moments(rs):
    n = len(rs)
    return n, sum(rs), sum(r * r for r in rs)


# Eight targets at +2.4R and six stops: n = 14, mean +0.94R. The normal
# interval clears zero (lower end about +0.03R); t at 13 df does not (about
# -0.07R). The state that tells the two instruments apart.
WINS, LOSSES = 8, 6


def test_the_fixture_separates_the_two_instruments():
    rs = [2.4] * WINS + [-1.0] * LOSSES
    n, s, s2 = _moments(rs)
    normal = mean_r_interval(n, s, s2, z=1.96)
    t = mean_r_interval(n, s, s2)
    assert normal is not None and normal[0] > 0, "the fixture no longer separates them"
    assert t is not None and t[0] < 0 < t[1]


def test_a_poc_setup_the_normal_interval_would_pass_is_not_a_survivor():
    v = shadow_verdict(_outcomes(WINS, LOSSES))
    assert v.verdict == "too_thin", v.why
    assert "straddles zero" in v.why
    rs = [2.4] * WINS + [-1.0] * LOSSES
    n, s, s2 = _moments(rs)
    assert v.interval == mean_r_interval(n, s, s2)
    mean = s / n
    var = (s2 - n * mean * mean) / (n - 1)
    assert v.interval[0] == pytest.approx(
        mean - st.t_ppf(0.975, n - 1) * math.sqrt(var / n), abs=1e-4)


def test_a_clear_poc_edge_still_survives_at_t():
    """The other arm: t is wider, not a refusal of everything."""
    v = shadow_verdict(_outcomes(12, 4))
    assert v.verdict == "survives", v.why
    assert v.interval is not None and v.interval[0] > 0


def test_the_arb_family_stays_on_the_normal_interval_by_decision():
    """`arb_tracker.mean_interval` is a separate instrument, on z = 1.96.

    Not an oversight: its three readers (the arb verdict, the parity edge on
    the live page and in letters, the analyze card's setup record) publish
    verdicts this change did not judge. When they move, this assertion moves
    with them, in the commit that moves them.
    """
    rs = [2.4] * WINS + [-1.0] * LOSSES
    n, s, s2 = _moments(rs)
    iv = mean_interval(rs)
    assert iv == mean_r_interval(n, s, s2, z=1.96)
    assert iv is not None and iv[0] > 0
