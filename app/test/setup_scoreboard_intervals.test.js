'use strict';
/**
 * A setup cell shows n, a Wilson hit rate, mean R with the interval the
 * Python tree already uses, and a Benjamini-Hochberg q-value over the cells
 * that were actually published.
 *
 * The interval functions are twins of `wilson_lower_bound` / `parity._wilson`
 * and `shadow_book.mean_r_interval`, whose mean-R interval and p-value are
 * Student's t at n - 1 (`scan_stats.t_ppf`, `t_two_sided_p`), not the normal
 * z: at ten rows the normal interval is 13% too narrow. An unreadable input
 * is null, not a zero-width interval at 0. A measured flat book stays 0. A
 * cell left out because a dimension was missing, or because it fell past the
 * cap, is not in the q-value family.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const path = require('node:path');

const { computeAnalytics } = require('../lib/signal_analytics');
const inf = require('../lib/inference');
const { publicAnalytics, dollarKeys } = require('../lib/public_signal');
const WR = require('../public/js/winrate-bar');

const REPO = path.join(__dirname, '..', '..');

function cell(over = {}) {
  return {
    pnl: 1,
    signal_type: 'vwap_reversion',
    regime: 'TREND',
    timeframe: '1h',
    source: 'rules',
    direction: 'LONG',
    pattern: 'breakout',
    symbol: 'BTC/USDT',
    confidence: 0.7,
    ...over,
  };
}

function dims(setup) {
  return {
    signal_type: setup,
    regime: 'TREND',
    timeframe: '1h',
    source: 'rules',
    direction: 'LONG',
  };
}

/**
 * n rows whose mean and standard error realise the statistic ``t`` = mean/se.
 * The scoreboard reads that statistic at n - 1 degrees of freedom, so a
 * fixture that names a p-value builds it from the t quantile (`T_39` below),
 * not the normal one: a normal z of 2.5758 is p 0.0139 at 39 df, not 0.01.
 */
function rowsAtT(setup, n, mean, t) {
  const se = Math.abs(mean) / t;
  const variance = se * se * n;
  const d = Math.sqrt(variance * (n - 1) / n);
  const rows = [];
  for (let i = 0; i < n; i++) {
    const pnl = i < n / 2 ? mean + d : mean - d;
    rows.push(cell({ pnl, ...dims(setup) }));
  }
  return rows;
}

function moments(rows) {
  let sum = 0;
  let sum2 = 0;
  let wins = 0;
  for (const row of rows) {
    sum += row.pnl;
    sum2 += row.pnl * row.pnl;
    if (row.pnl > 0) wins += 1;
  }
  return { n: rows.length, sum, sum2, wins };
}

function rowHtml(html, setup) {
  const parts = html.split('class="wr-row');
  return parts.find((part) => part.includes(setup)) || '';
}

test('the JS interval matches the Python functions on the same inputs', () => {
  // The web-app job installs Node only. ubuntu-latest has `python3` and not
  // `python3.11`, and it does not install the bot's dependencies. Importing
  // `bot.backtest.parity` loads `bot.config`, which imports dotenv, so that
  // import cannot run there. `wilson_lower_bound` and `mean_r_interval` use
  // the standard library. `_wilson` is compiled from its own source in
  // parity.py, with the readiness functions it reads in scope (it calls
  // `wilson_interval` since the learning store's groups read the same
  // arithmetic): still that function, not a second formula written beside it.
  const script = `
import ast, json, math
from pathlib import Path
from typing import Optional
from bot.core.scan_stats import t_ppf, t_two_sided_p
from bot.core.shadow_book import mean_r_interval, mean_r_p_value
from bot.learning.readiness import wilson_interval, wilson_lower_bound

tree = ast.parse(Path("bot/backtest/parity.py").read_text(encoding="utf-8"))
picked = []
for node in tree.body:
    if isinstance(node, ast.Assign):
        names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if names == ["_Z"]:
            picked.append(node)
    elif isinstance(node, ast.FunctionDef) and node.name == "_wilson":
        picked.append(node)
if len(picked) != 2 or not isinstance(picked[-1], ast.FunctionDef):
    raise SystemExit("parity.py did not yield module-level _Z and _wilson")
ns = {"wilson_interval": wilson_interval, "wilson_lower_bound": wilson_lower_bound,
      "Optional": Optional}
exec(compile(ast.Module(body=picked, type_ignores=[]), "bot/backtest/parity.py", "exec"), ns)
_wilson = ns["_wilson"]
wilson = []
for succ, n in [(21, 34), (27, 34), (0, 11), (1, 2), (20, 40), (0, 4), (3, 3), (10, 10), (5, 8)]:
    lo, hi = _wilson(succ, n)
    wilson.append({"succ": succ, "n": n, "lo": lo, "hi": hi,
                   "lower": wilson_lower_bound(succ, n)})
intervals = []
for n, s, s2 in [
    (2, 1.0, 5.0), (3, 0.0, 0.0), (10, 5.0, 15.0), (4, -4.0, 4.0),
    (30, 7.728, 12.5), (8, 3.5, 9.25), (15, -2.0, 40.0), (6, 1.25, 8.0),
    (1, 0.0, 0.0), (0, 0.0, 0.0),
]:
    iv = mean_r_interval(n, s, s2)
    nz = mean_r_interval(n, s, s2, z=1.96)
    intervals.append({"n": n, "sum": s, "sum2": s2,
                      "lo": None if iv is None else iv[0],
                      "hi": None if iv is None else iv[1],
                      "z_lo": None if nz is None else nz[0],
                      "z_hi": None if nz is None else nz[1],
                      "p": mean_r_p_value(n, s, s2)})
quantiles = [{"p": p, "df": df, "q": t_ppf(p, df)}
             for p in (0.975, 0.995, 0.9, 0.5)
             for df in (1, 2, 3.5, 9, 39, 200)]
tails = [{"t": t, "df": df, "p": t_two_sided_p(t, df)}
         for t in (0.0, 0.7, 2.0, 2.2621571627982036, 4.5, -3.1)
         for df in (1, 2.5, 9, 39)]
print(json.dumps({"wilson": wilson, "intervals": intervals,
                  "quantiles": quantiles, "tails": tails}))
`;
  // Prefer the interpreter this repo pins. The web-app runner only has
  // `python3` (3.12 on ubuntu-latest). Either can run the script above.
  const bin = ['python3.11', 'python3'].find((name) => {
    const probe = spawnSync(name, ['-c', 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'], {
      encoding: 'utf8',
    });
    return probe.status === 0;
  });
  assert.ok(bin, 'no Python >= 3.11 on PATH (tried python3.11 and python3)');
  const run = spawnSync(bin, ['-c', script], { cwd: REPO, encoding: 'utf8' });
  const detail = [run.stderr, run.error && run.error.message].filter(Boolean).join('\n');
  assert.equal(run.status, 0, detail || 'python exited without a status');
  const py = JSON.parse(run.stdout);
  for (const c of py.wilson) {
    const got = inf.wilsonInterval(c.succ, c.n);
    assert.ok(got, `Wilson refused a readable ${c.succ}/${c.n}`);
    assert.ok(Math.abs(got[0] - c.lo) < 1e-12, `lo ${got[0]} != ${c.lo}`);
    assert.ok(Math.abs(got[1] - c.hi) < 1e-12, `hi ${got[1]} != ${c.hi}`);
    assert.ok(Math.abs(got[0] - c.lower) < 1e-12);
    assert.ok(got[1] > got[0] || c.succ === c.n);
  }
  // The t distribution itself, before anything is built on it. Not a
  // tolerance that would let a second formula through: the port is the same
  // continued fraction and the same bisection, so the two agree to rounding.
  for (const c of py.quantiles) {
    const got = inf.tPpf(c.p, c.df);
    assert.ok(Math.abs(got - c.q) < 1e-9, `t_ppf(${c.p}, ${c.df}): ${got} != ${c.q}`);
  }
  for (const c of py.tails) {
    const got = inf.tTwoSidedP(c.t, c.df);
    assert.ok(Math.abs(got - c.p) < 1e-12, `tail(${c.t}, ${c.df}): ${got} != ${c.p}`);
  }
  for (const c of py.intervals) {
    const got = inf.meanRInterval(c.n, c.sum, c.sum2);
    if (c.lo === null) {
      assert.equal(got, null, `n=${c.n} invented an interval`);
      assert.equal(inf.meanRPValue(c.n, c.sum, c.sum2), null);
    } else {
      assert.deepEqual(got, [c.lo, c.hi]);
      // A normal interval is still drawn when a caller names its z, as the
      // Python one is: both arms, so a twin that ignored z would show.
      assert.deepEqual(inf.meanRInterval(c.n, c.sum, c.sum2, 1.96), [c.z_lo, c.z_hi]);
      const p = inf.meanRPValue(c.n, c.sum, c.sum2);
      assert.ok(Math.abs(p - c.p) < 1e-10, `p ${p} != ${c.p}`);
    }
  }
});

test('a ten-row cell the normal interval clears is not cleared at its t', () => {
  // mean/se = 2.1 sits between the normal 1.96 and t's 2.262 at 9 df: the
  // state that tells the two instruments apart. Both arms, on the same rows.
  const rows = rowsAtT('tenrow', 10, 1, 2.1);
  const m = moments(rows);
  const normal = inf.meanRInterval(m.n, m.sum, m.sum2, 1.96);
  assert.ok(normal[0] > 0, `the normal interval was ${normal}: the fixture no longer separates them`);
  const g = computeAnalytics(rows).by_setup[0];
  assert.equal(g.n, 10);
  assert.ok(g.mean_r_lo < 0 && g.mean_r_hi > 0, `published ${g.mean_r_lo} to ${g.mean_r_hi}`);
  assert.deepEqual([g.mean_r_lo, g.mean_r_hi], inf.meanRInterval(m.n, m.sum, m.sum2));
  // Its p is the t test's, over 0.05, where the normal test's was under it.
  assert.ok(g.q_value > 0.05, `q ${g.q_value}`);
  assert.ok(Math.abs(g.q_value - inf.tTwoSidedP(2.1, 9)) < 1e-9);
  const html = WR.setupScoreboard([g]);
  assert.match(rowHtml(html, 'tenrow'), /interval -/);
});

test('an unreadable input is not a zero-width interval at 0', () => {
  assert.equal(inf.wilsonInterval(0, 0), null);
  assert.equal(inf.wilsonInterval(null, 5), null);
  assert.equal(inf.wilsonInterval(undefined, 5), null);
  assert.equal(inf.wilsonInterval(Number.NaN, 5), null);
  assert.equal(inf.wilsonInterval(-1, 5), null);
  assert.equal(inf.wilsonInterval(6, 5), null);
  assert.equal(inf.meanRInterval(1, 0, 0), null);
  assert.equal(inf.meanRInterval(2, Number.NaN, 1), null);
  assert.equal(inf.meanRInterval(2, null, 1), null);
  assert.equal(inf.meanRInterval(2, 1, Number.NaN), null);
  assert.equal(inf.meanRPValue(1, 4, 16), null);
  // Zero successes is a real bound of 0, and the interval still has width.
  const none = inf.wilsonInterval(0, 11);
  assert.equal(none[0], 0);
  assert.ok(none[1] > 0);
});

test('Benjamini-Hochberg changes which of the displayed tests clear 0.05', () => {
  // Four tests. Three have p < 0.05. Only the smallest survives the family.
  // A null is a cell whose interval could not be computed: it stays null and
  // it is not in m. Both arms: one q stays under 0.05, two that were under
  // on the raw p move over.
  const qs = inf.bhQValues([0.01, null, 0.03, 0.04, 0.20]);
  assert.equal(qs[1], null);
  assert.ok(qs[0] < 0.05, `the smallest q was ${qs[0]}`);
  assert.ok(qs[2] >= 0.05 && qs[3] >= 0.05, `FDR left ${qs[2]}, ${qs[3]} significant`);
  assert.ok(0.03 < 0.05 && 0.04 < 0.05);
  const withHidden = inf.bhQValues([0.001, 0.01, 0.03, 0.04, 0.20]);
  assert.notEqual(withHidden[1], qs[0], 'a test outside the list did not move q');
});

test('a measured zero stays zero, and a one-row cell has no interval', () => {
  const flat = computeAnalytics([
    cell({ pnl: 0 }), cell({ pnl: 0 }), cell({ pnl: 0 }), cell({ pnl: 0 }),
  ]);
  assert.equal(flat.by_setup.length, 1);
  const g = flat.by_setup[0];
  assert.equal(g.n, 4);
  assert.equal(g.hit_rate, 0);
  assert.equal(g.mean_r, 0);
  assert.equal(g.net_r, 0);
  assert.equal(g.wilson_lo, 0);
  assert.ok(g.wilson_hi > 0);
  assert.deepEqual([g.mean_r_lo, g.mean_r_hi], [0, 0]);
  assert.equal(g.q_value, 1);
  assert.equal(g.flat, 4);

  const thin = computeAnalytics([cell({ pnl: 0, signal_type: 'sweep' })]);
  const one = thin.by_setup[0];
  assert.equal(one.n, 1);
  assert.equal(one.hit_rate, 0);
  assert.equal(one.mean_r, 0);
  assert.equal(one.mean_r_lo, null);
  assert.equal(one.mean_r_hi, null);
  assert.equal(one.q_value, null);
  assert.ok(one.wilson_lo != null && one.wilson_hi != null);

  const html = WR.setupScoreboard(thin.by_setup);
  assert.match(html, /hit 0/);
  assert.match(html, /mean 0R/);
  assert.match(html, /interval unavailable/);
  assert.match(html, /q unavailable/);
  assert.doesNotMatch(html, /interval 0 to 0/);
  assert.doesNotMatch(html, /q 0(?!\.)/);
});

test('q-values are over the published cells only', () => {
  const specs = [
    // Two-sided p 0.01, 0.03, 0.04 and 0.20 at 39 degrees of freedom: the
    // t quantiles `scan_stats.t_ppf(1 - p / 2, 39)` returns.
    ['alpha', 40, 1, 2.70791318351766],
    ['beta', 40, 1, 2.2524014929769933],
    ['gamma', 40, 1, 2.1247420712933627],
    ['delta', 40, 1, 1.3036385886212831],
  ];
  const groups = Object.fromEntries(specs.map(([name, n, mean, t]) => [name, rowsAtT(name, n, mean, t)]));
  const shown = specs.flatMap(([name]) => groups[name]);
  // A strong book with no timeframe is not a cell, and an unreadable R is
  // not a row. Neither may move the family.
  const omitted = [
    cell({ pnl: 9, signal_type: 'alpha', timeframe: null }),
    cell({ pnl: 9, signal_type: 'secret', timeframe: null }),
    cell({ pnl: 'nope', signal_type: 'alpha' }),
  ];
  // Smaller n, so the cap drops it. Its p is far smaller than the others;
  // leaving it in the family would move their q.
  const hidden = rowsAtT('hidden', 20, 1, 4.5);

  const published = computeAnalytics(shown.concat(omitted), { top: 4 });
  assert.equal(published.by_setup.length, 4);
  assert.ok(!published.by_setup.some((g) => g.setup === 'hidden' || g.setup === 'secret'));
  assert.ok(published.by_setup.every((g) => g.timeframe && g.setup));
  assert.ok(!('q_value' in published.by_pattern[0]));

  const ps = published.by_setup.map((g) => {
    const m = moments(groups[g.setup]);
    const p = inf.meanRPValue(m.n, m.sum, m.sum2);
    assert.equal(g.n, m.n);
    assert.equal(g.hit_rate, m.wins / m.n);
    const wilson = inf.wilsonInterval(m.wins, m.n);
    assert.ok(Math.abs(g.wilson_lo - wilson[0]) < 1e-12);
    assert.ok(Math.abs(g.wilson_hi - wilson[1]) < 1e-12);
    const interval = inf.meanRInterval(m.n, m.sum, m.sum2);
    assert.deepEqual([g.mean_r_lo, g.mean_r_hi], interval);
    return p;
  });
  const expectQ = inf.bhQValues(ps);
  published.by_setup.forEach((g, i) => {
    assert.ok(Math.abs(g.q_value - expectQ[i]) < 1e-12, `${g.setup} q drifted`);
  });

  const rawSig = published.by_setup.filter((g, i) => ps[i] < 0.05).map((g) => g.setup);
  const fdrSig = published.by_setup.filter((g) => g.q_value < WR.Q_DISPLAY).map((g) => g.setup);
  assert.ok(rawSig.length > fdrSig.length, `raw ${rawSig} FDR ${fdrSig}`);
  assert.deepEqual(fdrSig, ['alpha']);
  assert.ok(rawSig.includes('beta') && rawSig.includes('gamma'));
  assert.ok(!fdrSig.includes('beta') && !fdrSig.includes('gamma'));

  // Colour does not follow the q-value. alpha's interval clears zero and
  // its q is under 0.05; it still reads exploratory, and the row stays muted.
  const board = WR.setupScoreboard(published.by_setup);
  assert.match(rowHtml(board, 'alpha'), /exploratory/);
  assert.equal(rowHtml(board, 'alpha').includes('wr-pos'), false);
  assert.match(rowHtml(board, 'beta'), /exploratory/);
  assert.equal(rowHtml(board, 'beta').includes('wr-pos'), false);
  assert.match(rowHtml(board, 'beta'), /interval /);
  assert.match(rowHtml(board, 'delta'), /q /);

  const crowded = computeAnalytics(shown.concat(hidden), { top: 5 });
  const alphaShown = published.by_setup.find((g) => g.setup === 'alpha');
  const alphaAll = crowded.by_setup.find((g) => g.setup === 'alpha');
  assert.notEqual(alphaAll.q_value, alphaShown.q_value);

  const scrubbed = publicAnalytics(published);
  assert.deepEqual(dollarKeys(scrubbed), []);
  const kept = scrubbed.by_setup.find((g) => g.setup === 'alpha');
  assert.equal(kept.hit_rate, alphaShown.hit_rate);
  assert.equal(kept.q_value, alphaShown.q_value);
  assert.equal(kept.mean_r_lo, alphaShown.mean_r_lo);
  assert.ok(!('p_value' in kept) && !('_p' in kept));
});

test('the board shows the payload numbers and does not paint an unestablished cell', () => {
  const base = {
    setup: 'vwap_reversion', regime: 'TREND', timeframe: '1h',
    source: 'rules', direction: 'LONG', n: 20, win_rate: 70, mean_r: 1.2,
    hit_rate: 0.7, wilson_lo: 0.481, wilson_hi: 0.854,
  };
  // Positive point estimate, interval reaches both sides of zero, q does not
  // clear. The percentage is still shown. The colour is not.
  const open = WR.setupScoreboard([{
    ...base, mean_r_lo: -0.2, mean_r_hi: 2.4, q_value: 0.2,
  }]);
  assert.match(open, /70%/);
  assert.match(open, /hit 0\.7/);
  assert.match(open, /Wilson 0\.481 to 0\.854/);
  assert.match(open, /mean 1\.2R/);
  assert.match(open, /interval -0\.2 to 2\.4/);
  assert.match(open, /q 0\.2/);
  assert.equal(rowHtml(open, 'vwap_reversion').includes('wr-pos'), false);
  assert.match(open, /wr-unrated/);
  assert.doesNotMatch(open, /wr-fill/);

  // Same point estimate, interval clear of zero, q under the display level.
  // The numbers stay. The established colour does not: the cell is exploratory.
  const held = WR.setupScoreboard([{
    ...base, mean_r_lo: 0.2, mean_r_hi: 2.4, q_value: 0.01,
  }]);
  assert.match(held, /exploratory/);
  assert.equal(held.includes('wr-pos'), false);
  assert.equal(held.includes('wr-fill'), false);

  // q exactly at the level does not clear. Touching zero does not either.
  const edgeQ = WR.setupScoreboard([{
    ...base, mean_r_lo: 0.2, mean_r_hi: 2.4, q_value: WR.Q_DISPLAY,
  }]);
  assert.equal(rowHtml(edgeQ, 'vwap_reversion').includes('wr-pos'), false);
  const touch = WR.setupScoreboard([{
    ...base, mean_r_lo: 0, mean_r_hi: 2.4, q_value: 0.01,
  }]);
  assert.equal(rowHtml(touch, 'vwap_reversion').includes('wr-pos'), false);

  // A losing rate whose interval is entirely below zero is still exploratory.
  const loss = WR.setupScoreboard([{
    ...base, win_rate: 30, hit_rate: 0.3, mean_r: -1,
    mean_r_lo: -2, mean_r_hi: -0.1, q_value: 0.01,
  }]);
  assert.match(loss, /exploratory/);
  assert.equal(loss.includes('wr-neg'), false);
  const lossOpen = WR.setupScoreboard([{
    ...base, win_rate: 30, hit_rate: 0.3, mean_r: -1,
    mean_r_lo: -2, mean_r_hi: 0.1, q_value: 0.01,
  }]);
  assert.equal(rowHtml(lossOpen, 'vwap_reversion').includes('wr-neg'), false);

  // The numbers are the payload's, not a second formula. 0.1234 is not the
  // Wilson bound of 14/20.
  const planted = WR.setupScoreboard([{
    ...base, wilson_lo: 0.1234, wilson_hi: 0.4321,
    mean_r_lo: 0.2, mean_r_hi: 2.4, q_value: 0.01,
  }]);
  assert.match(planted, /Wilson 0\.1234 to 0\.4321/);

  // A null mean is not 0R. A missing interval is not 0 to 0.
  const absent = WR.setupDetail({
    n: 4, hit_rate: null, mean_r: null, mean_r_lo: null, mean_r_hi: null, q_value: null,
  });
  assert.match(absent, /hit unavailable/);
  assert.match(absent, /mean unavailable/);
  assert.match(absent, /interval unavailable/);
  assert.match(absent, /q unavailable/);
  assert.equal(absent.includes('0R'), false);
  assert.equal(absent.includes('interval 0'), false);

  // A pattern column has no interval fields, so the sample floor is still
  // the whole colour rule.
  const pattern = WR.buildRows([{ pattern: 'flag', win_rate: 61, n: 47 }], 'pattern');
  assert.match(pattern, /wr-pos/);
});

// ── pyRound is Python's round, on every value a sweep can name ────────────

function python() {
  return ['python3.11', 'python3'].find((name) => spawnSync(name, ['-c',
    'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'],
  { encoding: 'utf8' }).status === 0);
}

test('pyRound answers what Python round answers, ties and all', () => {
  // It scaled by 10^digits in floating point first: 0.00375 is 0.0037499…
  // exactly and Python answers 0.0037, while 0.00375 * 10000 is 37.5 and
  // this answered 0.0038. Over this sweep the old rounding differed from
  // Python on 9,939 of 80,000 values at four places.
  const vals = [];
  for (let k = 0; k < 20000; k += 1) vals.push(k / 20000, -(k / 20000), k * 0.00005 + 0.000025, k / 80000);
  vals.push(0.03125, -0.03125, 0.00375, 0.00045, 2.5, 0.5, 1.5, 5e-324);
  const bin = python();
  assert.ok(bin, 'no Python >= 3.11 on PATH');
  const run = spawnSync(bin, ['-c',
    'import json,sys; v=json.load(sys.stdin); print(json.dumps([[round(x,4),round(x,2),round(x,0)] for x in v]))'],
  { input: JSON.stringify(vals), encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 });
  assert.equal(run.status, 0, run.stderr);
  const py = JSON.parse(run.stdout);
  const differ = [];
  vals.forEach((v, i) => {
    [4, 2, 0].forEach((d, j) => {
      if (inf.pyRound(v, d) !== py[i][j] && !(inf.pyRound(v, d) === 0 && py[i][j] === 0)) {
        differ.push([v, d, py[i][j], inf.pyRound(v, d)]);
      }
    });
  });
  assert.deepEqual(differ.slice(0, 5), []);
});

test('an exact binary tie goes to the even neighbour, both signs', () => {
  assert.equal(inf.pyRound(0.03125, 4), 0.0312);   // 625 / 20000, exact in binary
  assert.equal(inf.pyRound(-0.03125, 4), -0.0312);
  assert.equal(inf.pyRound(0.09375, 4), 0.0938);   // the tie whose even side is up
  assert.equal(inf.pyRound(2.5, 0), 2);
  assert.equal(inf.pyRound(0.00375, 4), 0.0037);
  assert.equal(inf.pyRound(Number.NaN, 4), null);
});

test('the interval of the finding prints the bot\'s ends', () => {
  // Two rows at 0.00375R: the bot's mean_r_interval gives (0.0037, 0.0037).
  assert.deepEqual(inf.meanRInterval(2, 0.0075, 0.000028125), [0.0037, 0.0037]);
});

test('the detail line shows each figure in four places, not sixteen digits', () => {
  // Twelve rows, 8 at +2R and 4 at -1R: the payload's own figures.
  const line = WR.setupDetail({
    n: 12, hit_rate: 0.6666666666666666, wilson_lo: 0.3906175873976139,
    wilson_hi: 0.8618821601026386, mean_r: 1, mean_r_lo: 0.16430000000000003,
    mean_r_hi: 1.8357, q_value: 0.019016436081129573,
  });
  assert.equal(line,
    'n 12 · hit 0.6667 · Wilson 0.3906 to 0.8619 · mean 1R · interval 0.1643 to 1.8357 · q 0.019');
});

test('a small figure keeps two significant figures, a zero stays 0, a sign stays', () => {
  const line = WR.setupDetail({
    n: 40, hit_rate: 0, wilson_lo: 0, wilson_hi: 0.0875, mean_r: -0.33333333333333337,
    mean_r_lo: -0.75, mean_r_hi: 0.08333333333333331, q_value: 0.000012345,
  });
  assert.match(line, /hit 0 · Wilson 0 to 0\.0875 · mean -0\.3333R · interval -0\.75 to 0\.0833 · q 0\.000012$/);
});

test('the cell label shows its mean in four places too', () => {
  const html = WR.setupScoreboard([{
    setup: 'breakout', regime: 'trend', timeframe: '1h', source: 'scan', direction: 'LONG',
    n: 40, win_rate: 55, hit_rate: 0.55, mean_r: 0.33333333333333337,
    mean_r_lo: 0.1, mean_r_hi: 0.6, q_value: 0.2,
  }]);
  assert.match(html, /LONG · 0\.3333R/);
  assert.equal(html.includes('0.33333333'), false);
});
