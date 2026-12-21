"""The statistics a shadow gate's verdict is made with: t, an effective n, and FDR.

READ-ONLY ARITHMETIC, from the 20 Dec 2026 `/fullscan` math review (M3). The
shadow ledger (`bot/core/shadow_book.py`) flagged a gate when a 95% NORMAL
interval on its blocked trades' R cleared zero, from ten rows up. Three things
were wrong with that, and each has one function here:

* **A normal quantile at n = 10 is too narrow.** The mean of a small sample is
  Student's t, at ``df = n - 1`` (`t_ppf`, `t_two_sided_p`). The degrees of
  freedom may be fractional: they come from an effective n.
* **The rows are not independent.** One sweep refuses several symbols on one
  4h decision bar, and those rows ride the same market move. The effective
  sample is ``n / (1 + (m_bar - 1) * rho_hat)`` (`design_effect`): ``m_bar``
  rows a decision bar on average and ``rho_hat`` their intra-bar correlation,
  the one-way ANOVA estimator clipped to [0, 1]. A sample whose every row came
  from ONE bar is one observation of the market: its correlation cannot be
  estimated, and an unestimated correlation is not zero.
* **Many looks at once.** The ledger flags every gate, and every gate x regime
  cell. Benjamini-Hochberg at ``q = 0.10`` across the family (`bh_reject`)
  decides which flags survive.

Pure: no clock, no config, no I/O. scipy is not in the lock, so the t
distribution is the regularized incomplete beta function (a continued
fraction, Lentz), checked against the published table in
`tests/test_a_gate_verdict_counts_decision_bars_and_controls_fdr.py`.
"""
from __future__ import annotations

import math
from typing import Hashable, Optional, Sequence

#: A ledger row's decision bar: the 4h bar the scan that refused it read.
DECISION_BAR_SEC = 14400

#: The false discovery rate the ledger's verdicts are held to, per family.
FDR_Q = 0.10


def decision_bar(ts) -> Optional[int]:
    """The 4h bar an epoch second falls in, or None for a time nobody read."""
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
        return None
    return int(ts // DECISION_BAR_SEC)


# ── Student's t ─────────────────────────────────────────────────────────


def _betacf(a: float, b: float, x: float) -> float:
    """The continued fraction of the incomplete beta function (modified Lentz)."""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 400):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    return h


def _betainc(a: float, b: float, x: float) -> float:
    """The regularized incomplete beta function I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln_front = (math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                + a * math.log(x) + b * math.log1p(-x))
    front = math.exp(ln_front)
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def _valid_df(df) -> Optional[float]:
    if isinstance(df, bool) or not isinstance(df, (int, float)):
        return None
    f = float(df)
    return f if math.isfinite(f) and f > 0 else None


def _tail(t: float, d: float) -> float:
    """P(|T| >= |t|) at ``d`` degrees of freedom, for a valid t and d."""
    if math.isinf(t):
        return 0.0
    return _betainc(d / 2.0, 0.5, d / (d + t * t))


def t_two_sided_p(t, df) -> Optional[float]:
    """P(|T| >= |t|) for Student's t at ``df`` (fractional allowed), or None."""
    d = _valid_df(df)
    if d is None or isinstance(t, bool) or not isinstance(t, (int, float)):
        return None
    tt = float(t)
    if math.isnan(tt):
        return None
    return _tail(tt, d)


def t_ppf(p, df) -> Optional[float]:
    """The ``p`` quantile of Student's t at ``df``, for ``0.5 <= p < 1``; None otherwise.

    Bisection on the two-sided tail, which is monotone in t: 200 halvings of
    an interval that brackets every quantile this module asks for.
    """
    d = _valid_df(df)
    if d is None or isinstance(p, bool) or not isinstance(p, (int, float)):
        return None
    if not 0.5 <= float(p) < 1.0:
        return None
    if float(p) == 0.5:
        return 0.0
    tail = 2.0 * (1.0 - float(p))
    lo, hi = 0.0, 1.0
    while _tail(hi, d) > tail:
        hi *= 2.0
        if hi > 1e12:
            return None
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if _tail(mid, d) > tail:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


# ── the effective sample ────────────────────────────────────────────────


def design_effect(values: Sequence[float], clusters: Sequence[Hashable]) -> dict:
    """``{n, clusters, m_bar, rho_hat, n_eff}`` for values grouped by cluster.

    ``rho_hat`` is the one-way ANOVA intra-cluster correlation, clipped to
    [0, 1]: a negative estimate is noise, and a design effect below one would
    claim the clustering ADDED information. With one cluster it cannot be
    estimated, and the sample is one observation (``n_eff = 1``). With every
    cluster a singleton there is nothing to correct (``n_eff = n``).
    """
    n = len(values)
    if n != len(clusters):
        raise ValueError("one cluster key a value")
    out = {"n": n, "clusters": 0, "m_bar": None, "rho_hat": None, "n_eff": float(n)}
    if n == 0:
        return out
    groups: dict = {}
    for v, c in zip(values, clusters):
        groups.setdefault(c, []).append(float(v))
    k = len(groups)
    m_bar = n / k
    out["clusters"] = k
    out["m_bar"] = m_bar
    if k == n:
        out["rho_hat"] = 0.0
        return out
    if k == 1:
        out["rho_hat"] = None
        out["n_eff"] = 1.0
        return out
    grand = sum(float(v) for v in values) / n
    ssb = sum(len(g) * (sum(g) / len(g) - grand) ** 2 for g in groups.values())
    ssw = sum(sum((x - sum(g) / len(g)) ** 2 for x in g) for g in groups.values())
    msb = ssb / (k - 1)
    msw = ssw / (n - k)
    m0 = (n - sum(len(g) ** 2 for g in groups.values()) / n) / (k - 1)
    denom = msb + (m0 - 1.0) * msw
    rho = 0.0 if denom <= 0 else (msb - msw) / denom
    rho = min(1.0, max(0.0, rho))
    out["rho_hat"] = rho
    out["n_eff"] = n / (1.0 + (m_bar - 1.0) * rho)
    return out


# ── the family ──────────────────────────────────────────────────────────


def bh_reject(pvalues: Sequence[Optional[float]], q: float = FDR_Q) -> list[bool]:
    """Benjamini-Hochberg step-up at ``q``: which hypotheses are rejected.

    A p-value of None is a test nobody could run: it is not counted in the
    family and is never rejected.
    """
    idx = [i for i, p in enumerate(pvalues)
           if isinstance(p, (int, float)) and not isinstance(p, bool) and math.isfinite(p)]
    m = len(idx)
    out = [False] * len(pvalues)
    if m == 0:
        return out
    ranked = sorted(idx, key=lambda i: float(pvalues[i]))  # type: ignore[arg-type]
    cut = 0
    for rank, i in enumerate(ranked, start=1):
        if float(pvalues[i]) <= rank / m * q:  # type: ignore[arg-type]
            cut = rank
    for i in ranked[:cut]:
        out[i] = True
    return out
