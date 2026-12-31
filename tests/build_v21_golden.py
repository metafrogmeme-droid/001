#!/usr/bin/env python3
"""Build the v2.1 golden fixtures. Run by hand, never by a test and never in CI.

    python3 tests/build_v21_golden.py fetch
    python3 tests/build_v21_golden.py expect --source /path/to/runeclaw-bitget-bot

``tests/test_v21_parity.py`` compares ``bot/core/v21`` with what the live
strategy's own code returns. That code lives in another repository
(``metafrogmeme-droid/runeclaw-bitget-bot``, proprietary, same owner), which
CI does not have. So its answers are recorded here once, into two fixtures,
and the test reads the fixtures.

``fetch`` reads public candles, keyless, from the two market endpoints the
live bot itself reads, and freezes them as the venue printed them (strings)
into ``tests/fixtures/v21_golden_public.json``. It sends no key and reads no
account.

``expect`` imports the live strategy from a checkout of that repository and
records, for every 15m tick of the frozen window, what its functions return:

* ``strategy.evaluate_symbol`` and ``strategy.trend_multiplier`` under the
  live recipe (that repository's ``examples/config.shadow.v21-live-wif.json``,
  with the crypto bar moved to the 240 minutes that run live, the warm-up to
  249 bars and the take-profit multiple to this repo's ``recipe.TP_ATR_MULT``,
  parsed by its own ``parse_config``);
* ``orders.stop_price`` and ``orders.take_profit_price`` for an entry at the
  signal's close, with the config's own multipliers;
* ``stale_flip.first_flip_close_ms``, and the verdict of the engine's own
  ``_non_crypto_close_only_blocks`` and ``_stale_flip_blocks`` at chosen
  moments around each flip, called on a stub that holds only what they read.

It does the same for the seeded 26-pair market of ``tests/v21_reference.py``
(``tests/fixtures/v21_golden_synthetic.json``), where the candles are
regenerated from the seed and only the answers are stored.

What a tick's view is: the engine asks the venue for the newest ``limit``
candles of an interval, of which the newest is still forming and is never
read. The frozen window holds closed candles only, so a view here is the
``limit - 1`` closed candles before the tick.

No code of that repository is copied into this file; it is imported from the
path given, and the commit and the hashes of the files that hold the rules
are written into each fixture.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from bisect import bisect_right
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from bot.core.v21 import recipe  # noqa: E402
from tests import v21_reference as ref  # noqa: E402

FIXTURES = REPO / "tests" / "fixtures"
PUBLIC = FIXTURES / "v21_golden_public.json"
SYNTHETIC = FIXTURES / "v21_golden_synthetic.json"

BASE_URL = "https://api.bitget.com"
PATH_CANDLES = "/api/v3/market/candles"
PATH_HISTORY_CANDLES = "/api/v3/market/history-candles"
CATEGORY = "USDT-FUTURES"

M15 = 15 * 60_000
INTERVAL_MS = {"15m": M15, "1H": 4 * M15, "4H": 16 * M15}
#: The engine reads the clock a few seconds after each 15m close.
TICK_OFFSET_MS = 15_000
#: A large crypto pair, a small-priced one, and a non-crypto one.
PUBLIC_SYMBOLS = ("BTCUSDT", "WIFUSDT", "XAUUSDT")
WINDOW_HOURS = 48
#: Where the engine is asked about a flip, in milliseconds after its first close.
PROBE_OFFSETS_MS = (15_000, 15 * 60_000 + 15_000, 30 * 60_000, 30 * 60_000 + 1,
                    45 * 60_000 + 15_000)
#: Every Nth tick is also asked about, flip or not (a side held for hours).
PROBE_EVERY = 16

SOURCE_CONFIG = "examples/config.shadow.v21-live-wif.json"
SOURCE_OVERRIDES = {"universe.crypto.bar_minutes": 240, "signal.warmup_bars": 249}


def source_overrides() -> dict:
    """What is changed in the source's config before its own parser reads it.

    The take-profit multiple is not typed here. That config file states the
    multiple of 29 Nov 2026; the source's code is asked at the one this repo's
    recipe holds, read when the fixtures are built, and the fixture records
    the override beside the config's name.
    """
    return {**SOURCE_OVERRIDES, "execution.tp_atr_mult": str(recipe.TP_ATR_MULT)}


SOURCE_RULE_FILES = (
    "src/runeclaw_bitget/indicators.py",
    "src/runeclaw_bitget/strategy.py",
    "src/runeclaw_bitget/stale_flip.py",
    "src/runeclaw_bitget/engine.py",
    "src/runeclaw_bitget/orders.py",
    "src/runeclaw_bitget/config.py",
)

SYNTHETIC_GENERATOR = {"seed": 21, "count": 4300, "start_ms": ref.START_MS}
#: 15m closes (as an index into the seeded path) the synthetic market is read at.
SYNTHETIC_TICKS = (4203, 4236, 4262, 4281, 4300)

TICK_COLUMNS = (
    "t", "fresh", "ready", "bars", "bar_ts", "side", "atr", "stop", "close", "prev_side",
    "prev_stop", "atr_pct", "trend", "trend_mult", "stop_price", "tp_price",
)
PROBE_COLUMNS = ("now_ms", "side", "verdict", "first_close_ms", "age_ms")


# --- the fixture file -------------------------------------------------------


def _encode(node: Any, indent: int = 0) -> str:
    """JSON with one row per line: a list of scalars stays on its line."""
    pad = " " * indent
    if isinstance(node, dict):
        if not node:
            return "{}"
        items = [f'{pad} {json.dumps(k)}: {_encode(v, indent + 1)}' for k, v in node.items()]
        return "{\n" + ",\n".join(items) + "\n" + pad + "}"
    if isinstance(node, (list, tuple)):
        if all(not isinstance(v, (dict, list, tuple)) for v in node):
            return json.dumps(list(node), separators=(",", ":"))
        return "[\n" + ",\n".join(f"{pad} {_encode(v, indent + 1)}" for v in node) + "\n" + pad + "]"
    return json.dumps(node)


def write_fixture(path: Path, doc: dict) -> None:
    text = _encode(doc) + "\n"
    json.loads(text)
    path.write_text(text, encoding="utf-8")
    print(f"wrote {path.relative_to(REPO)} ({len(text):,} bytes)")


# --- fetch: public candles, keyless -----------------------------------------


def _get(path: str, params: dict[str, str]) -> list:
    url = BASE_URL + path + "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={"User-Agent": "candle-fixture/1.0"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                doc = json.loads(response.read())
            if doc.get("code") != "00000":
                raise RuntimeError(f"venue answered {doc.get('code')}")
            return list(doc["data"])
        except Exception:
            if attempt == 3:
                raise
            time.sleep(1.5 * (attempt + 1))
    raise AssertionError("unreachable")


def _rows(data: list) -> dict[int, list]:
    """``ts -> [ts, open, high, low, close]`` with the prices as printed."""
    out: dict[int, list] = {}
    for row in data:
        ts = int(row[0])
        prices = [str(v) for v in row[1:5]]
        for price in prices:
            if Decimal(price) <= 0:
                raise RuntimeError("the venue printed a non-positive price")
        out[ts] = [ts, *prices]
    return out


def fetch_closed(symbol: str, interval: str, first_ts: int, end_ms: int) -> list[list]:
    """Closed candles of ``interval`` that opened in ``[first_ts, end_ms)``.

    The recent ones come from the plain candles endpoint (what the live bot
    reads on every tick); older ones are paged from the history endpoint.
    Where both endpoints printed the same candle they must agree.
    """
    step = INTERVAL_MS[interval]
    params = {"category": CATEGORY, "symbol": symbol, "interval": interval}
    recent = _rows(_get(PATH_CANDLES, {**params, "limit": "1000"}))
    overlap = _rows(_get(PATH_HISTORY_CANDLES,
                         {**params, "endTime": str(end_ms), "limit": "100"}))
    shared = [ts for ts in overlap if ts in recent and ts + step <= end_ms]
    if not shared:
        raise RuntimeError(f"{symbol} {interval}: the two endpoints share no closed candle")
    for ts in shared:
        if recent[ts] != overlap[ts]:
            raise RuntimeError(f"{symbol} {interval}: the two endpoints disagree at {ts}")
    have = dict(recent)
    cursor = min(have)
    while cursor > first_ts:
        page = _rows(_get(PATH_HISTORY_CANDLES,
                          {**params, "endTime": str(cursor), "limit": "100"}))
        older = {ts: row for ts, row in page.items() if ts < cursor}
        if not older:
            raise RuntimeError(f"{symbol} {interval}: history ended at {cursor}")
        have.update(older)
        cursor = min(older)
        time.sleep(0.15)
    rows = [have[ts] for ts in sorted(have) if first_ts <= ts and ts + step <= end_ms]
    stamps = [row[0] for row in rows]
    if any(ts % step for ts in stamps):
        raise RuntimeError(f"{symbol} {interval}: a candle is off the grid")
    missing = [ts for ts in range(stamps[0], stamps[-1] + step, step) if ts not in have]
    if missing:
        raise RuntimeError(f"{symbol} {interval}: {len(missing)} candles missing, first {missing[0]}")
    return rows


def cmd_fetch(args: argparse.Namespace) -> None:
    now_ms = int(time.time() * 1000)
    end_ms = args.end_ms if args.end_ms is not None else now_ms // M15 * M15
    if end_ms % M15 or end_ms > now_ms:
        raise SystemExit("--end-ms must be a 15m boundary that has passed")
    first_tick = end_ms - WINDOW_HOURS * 4 * M15 + M15
    symbols: dict[str, dict] = {}
    for symbol in PUBLIC_SYMBOLS:
        limits = {"15m": ref.QUARTER_LIMIT, "1H": ref.history_limit_of(symbol),
                  "4H": ref.TREND_LIMIT}
        candles = {}
        for interval, limit in limits.items():
            # The view at the first tick reaches ``limit - 1`` closed candles back.
            first_ts = (first_tick - limit * INTERVAL_MS[interval]) // INTERVAL_MS[interval] \
                * INTERVAL_MS[interval]
            candles[interval] = fetch_closed(symbol, interval, first_ts, end_ms)
            print(f"{symbol} {interval}: {len(candles[interval])} closed candles")
        symbols[symbol] = {"limits": limits, "candles": candles}
    doc = {
        "_note": (
            "Frozen public candles and what the live v2.1 strategy's own code returns on "
            "them. Built by tests/build_v21_golden.py; read by tests/test_v21_parity.py. "
            "Candles: Bitget public market endpoints, keyless, prices as the venue printed "
            "them, closed candles only. Expectations: see 'source'. Do not edit by hand."
        ),
        "fetched": {
            "base_url": BASE_URL,
            "endpoints": [PATH_CANDLES, PATH_HISTORY_CANDLES],
            "category": CATEGORY,
            "at_ms": now_ms,
        },
        "window": {
            "first_tick_ms": first_tick,
            "last_tick_ms": end_ms,
            "tick_offset_ms": TICK_OFFSET_MS,
            "view": "at a tick, the newest (limit - 1) closed candles of each interval",
        },
        "symbols": symbols,
    }
    write_fixture(PUBLIC, doc)


# --- expect: what the live strategy's own code returns ----------------------


class Source:
    """The live strategy, imported from a checkout of its repository."""

    def __init__(self, root: Path) -> None:
        self.root = root
        sys.path.insert(0, str(root / "src"))
        from runeclaw_bitget import orders, stale_flip, strategy  # type: ignore[import-not-found]
        from runeclaw_bitget.config import parse_config  # type: ignore[import-not-found]
        from runeclaw_bitget.engine import Engine  # type: ignore[import-not-found]
        from runeclaw_bitget.models import (  # type: ignore[import-not-found]
            Candle,
            ContractSpec,
            Side,
        )

        self.orders, self.stale_flip, self.strategy = orders, stale_flip, strategy
        self.Engine, self.Candle, self.ContractSpec, self.Side = Engine, Candle, ContractSpec, Side
        doc = json.loads((root / SOURCE_CONFIG).read_text(encoding="utf-8"))
        self.overrides = source_overrides()
        for dotted, value in self.overrides.items():
            node = doc
            *parents, leaf = dotted.split(".")
            for key in parents:
                node = node[key]
            node[leaf] = value
        self.cfg = parse_config(json.dumps(doc))

    def provenance(self) -> dict:
        commit = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True).stdout.strip()
        dirty = subprocess.run(
            ["git", "-C", str(self.root), "status", "--porcelain", "--", "src", "examples"],
            check=True, capture_output=True, text=True).stdout.strip()
        if dirty:
            raise SystemExit("the source checkout has local changes; record from a clean one")
        cfg = self.cfg
        return {
            "repository": "metafrogmeme-droid/runeclaw-bitget-bot",
            "commit": commit,
            "rule_files_sha256": {
                name: hashlib.sha256((self.root / name).read_bytes()).hexdigest()
                for name in SOURCE_RULE_FILES
            },
            "config": SOURCE_CONFIG,
            "config_overrides": self.overrides,
            "recipe_as_parsed": {
                "kv": str(cfg.signal.kv),
                "atr_period": cfg.signal.atr_period,
                "warmup_bars": cfg.signal.warmup_bars,
                "crypto_bar_minutes": cfg.rule_for("BTCUSDT").bar_minutes,
                "crypto_evaluation": str(cfg.rule_for("BTCUSDT").evaluation),
                "non_crypto_bar_minutes": cfg.rule_for("XAUUSDT").bar_minutes,
                "non_crypto_evaluation": str(cfg.rule_for("XAUUSDT").evaluation),
                "ema_fast": cfg.signal.trend.ema_fast,
                "ema_slow": cfg.signal.trend.ema_slow,
                "counter_trend_mult": str(cfg.signal.trend.counter_trend_mult),
                "sl_atr_mult": str(cfg.execution.sl_atr_mult),
                "tp_atr_mult": str(cfg.execution.tp_atr_mult),
                "tp_fraction": str(cfg.execution.tp_fraction),
                "stale_flip_max_age_minutes": cfg.risk.stale_flip.max_age_minutes,
                "non_crypto_close_only": cfg.risk.non_crypto_close_only,
                "initial_entry": cfg.signal.initial_entry,
            },
        }

    def candle(self, row: list) -> Any:
        ts, o, h, low, c = row[:5]
        return self.Candle(int(ts), *(Decimal(v if isinstance(v, str) else repr(v))
                                      for v in (o, h, low, c)))

    def spec(self, symbol: str, tick: Decimal) -> Any:
        return self.ContractSpec(
            symbol=symbol, price_place=-tick.as_tuple().exponent, tick=tick, volume_place=0,
            size_multiplier=Decimal(1), min_trade_num=Decimal(1), min_trade_usdt=Decimal(5),
            status="online", max_leverage=1)

    def tick_row(self, symbol: str, view: dict[str, list], now: int, tick: Decimal) -> list:
        cfg = self.cfg
        got = self.strategy.evaluate_symbol(
            symbol, cfg.rule_for(symbol), cfg.signal,
            history=view["1H"], quarter=view["15m"], trend_candles=view["4H"], now_ms=now)
        signal = got.signal
        trend = None if got.trend is None else str(got.trend)
        if signal is None:
            return [now - TICK_OFFSET_MS, got.fresh, got.ready, got.bars, got.bar_ts,
                    None, None, None, None, None, None, None, trend, None, None, None]
        mult = self.strategy.trend_multiplier(
            signal.side, got.trend, cfg.signal.trend.counter_trend_mult)
        spec = self.spec(symbol, tick)
        return [
            now - TICK_OFFSET_MS, got.fresh, got.ready, got.bars, got.bar_ts,
            str(signal.side), str(signal.atr), str(signal.stop), str(signal.close),
            None if signal.prev_side is None else str(signal.prev_side),
            None if signal.prev_stop is None else str(signal.prev_stop),
            str(got.atr_pct), trend, str(mult),
            str(self.orders.stop_price(
                signal.side, signal.close, signal.atr, cfg.execution.sl_atr_mult, spec)),
            str(self.orders.take_profit_price(
                signal.side, signal.close, signal.atr, cfg.execution.tp_atr_mult, spec)),
        ]

    def probe(self, symbol: str, view: dict[str, list], now: int, side: str) -> list:
        """What the engine's own two entry rules say about opening ``side`` at ``now``."""
        events: list[tuple[str, dict]] = []
        stub = SimpleNamespace(
            _cfg=self.cfg,
            _market=SimpleNamespace(candles=lambda _symbol, _interval, _limit: view["1H"]),
            _emit=lambda name, **fields: events.append((name, fields)),
        )
        tick = SimpleNamespace(now=now)
        want = self.Side(side)
        if self.Engine._non_crypto_close_only_blocks(stub, tick, symbol, want):
            assert events[-1][0] == "SKIP_NON_CRYPTO_CLOSE_ONLY"
            return [now, side, "close_only_non_crypto", None, None]
        blocked = self.Engine._stale_flip_blocks(
            stub, tick, symbol, SimpleNamespace(quarter=view["15m"]), want)
        if blocked:
            name, fields = events[-1]
            assert name == "FLIP_STALE_NO_OPEN"
            return [now, side, "close_only_stale_flip", fields["first_close_ms"], fields["age_ms"]]
        if events and events[-1][0] == "FLIP_STALE_UNKNOWN":
            assert events[-1][1]["reason"] == "unknown"
            return [now, side, "entry_open_age_unknown", None, None]
        rule = self.cfg.rule_for(symbol)
        max_age_ms = self.cfg.risk.stale_flip.max_age_ms
        first = self.stale_flip.first_flip_close_ms(
            history=view["1H"], quarter=view["15m"], rule=rule, kv=self.cfg.signal.kv,
            atr_period=self.cfg.signal.atr_period, now_ms=now, new_side=want,
            lookback_ms=max_age_ms + max(rule.bar_ms, 2 * M15))
        assert first is not None and now - first <= max_age_ms
        return [now, side, "entry_open", first, now - first]


class Views:
    """A symbol's frozen candles, served as the engine would have been served."""

    def __init__(self, source: Source, candles: dict[str, list], limits: dict[str, int]) -> None:
        self.limits = limits
        self.candles = {k: [source.candle(r) for r in rows] for k, rows in candles.items()}
        self.closes = {k: [c.ts + INTERVAL_MS[k] for c in v] for k, v in self.candles.items()}

    def at(self, now: int) -> dict[str, list]:
        out = {}
        for interval, candles in self.candles.items():
            end = bisect_right(self.closes[interval], now)
            out[interval] = candles[max(0, end - (self.limits[interval] - 1)):end]
        return out


def price_tick(rows: list[list]) -> Decimal:
    """The finest price step the venue printed for this symbol."""
    places = max(max(0, -Decimal(v).as_tuple().exponent) for row in rows for v in row[1:5])
    return Decimal(1).scaleb(-places)


def record(source: Source, symbol: str, views: Views, ticks: list[int], tick: Decimal) -> dict:
    rows, probes, seen = [], [], set()

    def ask(now: int, side: str) -> None:
        if (now, side) not in seen:
            seen.add((now, side))
            probes.append(source.probe(symbol, views.at(now), now, side))

    prev_side = None
    for index, t in enumerate(ticks):
        now = t + TICK_OFFSET_MS
        row = source.tick_row(symbol, views.at(now), now, tick)
        rows.append(row)
        side = row[TICK_COLUMNS.index("side")]
        if side is None:
            continue
        flipped = prev_side is not None and side != prev_side
        prev_side = side
        if flipped:
            for offset in PROBE_OFFSETS_MS:
                if t + offset <= ticks[-1] + TICK_OFFSET_MS:
                    ask(t + offset, side)
        elif index % PROBE_EVERY == 0:
            ask(now, side)
    probes.sort(key=lambda p: (p[0], p[1]))
    return {"tick_columns": list(TICK_COLUMNS), "ticks": rows,
            "probe_columns": list(PROBE_COLUMNS), "probes": probes}


def coverage(doc: dict) -> dict:
    """What the recorded answers exercise, so a test can refuse a thin fixture."""
    sides, trends, mults, verdicts, flips = set(), set(), set(), set(), 0
    boundary = set()
    for entry in doc["symbols"].values():
        col = {name: i for i, name in enumerate(entry["tick_columns"])}
        prev = None
        for row in entry["ticks"]:
            side = row[col["side"]]
            if side is None:
                continue
            sides.add(side)
            trends.add(row[col["trend"]])
            mults.add((row[col["trend"]] == side, row[col["trend_mult"]]))
            flips += prev is not None and side != prev
            prev = side
        for _now, _side, verdict, _first, age in entry["probes"]:
            verdicts.add(verdict)
            if age in (30 * 60_000, 30 * 60_000 + 1):
                boundary.add((age, verdict))
    return {
        "sides": sorted(sides), "trends": sorted(str(t) for t in trends),
        "multipliers": sorted([with_trend, mult] for with_trend, mult in mults),
        "verdicts": sorted(verdicts), "flips": flips,
        "boundary": sorted([age, verdict] for age, verdict in boundary),
    }


def cmd_expect(args: argparse.Namespace) -> None:
    source = Source(Path(args.source).resolve())
    provenance = source.provenance()

    public = json.loads(PUBLIC.read_text(encoding="utf-8"))
    window = public["window"]
    ticks = list(range(window["first_tick_ms"], window["last_tick_ms"] + M15, M15))
    for symbol, entry in public["symbols"].items():
        tick = price_tick(entry["candles"]["15m"])
        views = Views(source, entry["candles"], entry["limits"])
        recorded = record(source, symbol, views, ticks, tick)
        # Dropped first, so a second ``expect`` writes the keys where the
        # first one did and the diff of a rebuild is the answers that moved.
        for key in recorded:
            entry.pop(key, None)
        entry["price_tick"] = str(tick)
        entry.update(recorded)
        # Candles last: the answers are what a reviewer reads first.
        entry["candles"] = entry.pop("candles")
        print(f"{symbol}: {len(recorded['ticks'])} ticks, {len(recorded['probes'])} probes")
    public["source"] = provenance
    public["coverage"] = coverage(public)
    ordered = {k: public[k] for k in ("_note", "source", "fetched", "window", "coverage", "symbols")}
    write_fixture(PUBLIC, ordered)
    print(json.dumps(public["coverage"], indent=1))

    generator = dict(SYNTHETIC_GENERATOR)
    synthetic: dict[str, Any] = {
        "_note": (
            "What the live v2.1 strategy's own code returns on the seeded 26-pair market of "
            "tests/v21_reference.py. Only the answers are stored; the candles are regenerated "
            "from 'generator'. Built by tests/build_v21_golden.py. Do not edit by hand."
        ),
        "source": provenance,
        "generator": generator,
        "window": {"tick_offset_ms": TICK_OFFSET_MS,
                   "ticks_ms": [generator["start_ms"] + i * M15 for i in SYNTHETIC_TICKS],
                   "view": "tests/v21_reference.py::synthetic_market at each tick"},
        "tolerance": "1e-7",
        "symbols": {},
    }
    paths = {symbol: ref.synthetic_15m(i, generator["seed"], generator["count"],
                                       generator["start_ms"])
             for i, symbol in enumerate(ref.SYMBOLS)}
    for symbol in ref.SYMBOLS:
        tick = price_tick([[r[0], *(repr(v) for v in r[1:5])] for r in paths[symbol]])
        rows, probes = [], []
        for t in synthetic["window"]["ticks_ms"]:
            now = t + TICK_OFFSET_MS
            served = ref.served(symbol, ref.expand(paths[symbol], now))
            view = {k: [source.candle(r) for r in v] for k, v in served.items()}
            row = source.tick_row(symbol, view, now, tick)
            rows.append(row)
            side = row[TICK_COLUMNS.index("side")]
            if side is not None:
                probes.append(source.probe(symbol, view, now, side))
        synthetic["symbols"][symbol] = {
            "price_tick": str(tick), "tick_columns": list(TICK_COLUMNS), "ticks": rows,
            "probe_columns": list(PROBE_COLUMNS), "probes": probes}
    synthetic["coverage"] = coverage(synthetic)
    ordered = {k: synthetic[k] for k in
               ("_note", "source", "generator", "window", "tolerance", "coverage", "symbols")}
    write_fixture(SYNTHETIC, ordered)
    print(json.dumps(synthetic["coverage"], indent=1))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser("fetch", help="freeze public candles (keyless)")
    fetch.add_argument("--end-ms", type=int, default=None,
                       help="the last 15m close of the window (default: the newest)")
    fetch.set_defaults(run=cmd_fetch)
    expect = sub.add_parser("expect", help="record the live strategy's answers")
    expect.add_argument("--source", required=True,
                        help="a clean checkout of metafrogmeme-droid/runeclaw-bitget-bot")
    expect.set_defaults(run=cmd_expect)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
