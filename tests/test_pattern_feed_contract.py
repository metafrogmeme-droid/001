"""The pattern-signal feed contract: what 001 reads, and every feed it refuses.

The detector lives in the strategy-lab repository and writes two files under
``${RUNECLAW_STATE_DIR:-data}/patterns/``. 001 only reads them. A feed that
breaks the contract is refused whole: the reading is ``invalid``, it carries
no signal, and every surface says "feed unavailable" instead of drawing one.
A missing file is not a refusal: it is "no signals yet" / "no results yet".

Each refusal is driven by mutating the valid fixture, and each boundary is
driven on both sides, so a validator that refused everything (or nothing)
fails here.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from bot.patterns import feed
from bot.patterns.families import FAMILIES

FIX = Path(__file__).resolve().parent / "fixtures" / "patterns"
H4 = 4 * 3600 * 1000


def _signals() -> dict:
    return json.loads((FIX / "signals.valid.json").read_text(encoding="utf-8"))


def _results() -> dict:
    return json.loads((FIX / "results.valid.json").read_text(encoding="utf-8"))


GEN = _signals()["generated_at"]
NOW = GEN + 60_000


def _refused(doc, now=NOW) -> str:
    with pytest.raises(feed.FeedRefused) as err:
        feed.validate_signals(doc, now_ms=now)
    return err.value.code


def _refused_results(doc, now=NOW) -> str:
    with pytest.raises(feed.FeedRefused) as err:
        feed.validate_results(doc, now_ms=now)
    return err.value.code


def _write(tmp_path: Path, signals=None, results=None, *, raw_signals=None) -> Path:
    d = tmp_path / "patterns"
    d.mkdir(parents=True, exist_ok=True)
    if raw_signals is not None:
        (d / "signals.json").write_text(raw_signals, encoding="utf-8")
    elif signals is not None:
        (d / "signals.json").write_text(json.dumps(signals), encoding="utf-8")
    if results is not None:
        (d / "results.json").write_text(json.dumps(results), encoding="utf-8")
    return tmp_path


# ── the valid store ─────────────────────────────────────────────────────────

def test_the_fixture_is_a_valid_feed():
    doc = feed.validate_signals(_signals(), now_ms=NOW)
    assert [s["id"] for s in doc["signals"]] == [s["id"] for s in _signals()["signals"]]
    assert len(feed.validate_results(_results(), now_ms=NOW)) == 3


def test_a_store_that_validates_reads_ok(tmp_path):
    root = _write(tmp_path, _signals(), _results())
    reading = feed.read_store(root, now_ms=NOW)
    assert reading.feed.state == "ok"
    assert reading.feed.reason is None
    assert len(reading.feed.signals) == 4
    assert reading.results.state == "ok"
    assert len(reading.results.trades) == 3


def test_the_store_is_under_the_bots_state_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNECLAW_STATE_DIR", str(tmp_path))
    assert feed.store_dir() == tmp_path / "patterns"
    monkeypatch.delenv("RUNECLAW_STATE_DIR")
    assert feed.store_dir().parts[-2:] == ("data", "patterns")


def test_missing_files_are_no_signals_yet_not_an_error(tmp_path):
    reading = feed.read_store(tmp_path, now_ms=NOW)
    assert reading.feed.state == "absent"
    assert reading.results.state == "absent"
    assert reading.feed.signals == ()
    assert reading.results.trades == ()


def test_results_missing_beside_a_valid_feed_is_no_results_yet(tmp_path):
    reading = feed.read_store(_write(tmp_path, _signals()), now_ms=NOW)
    assert (reading.feed.state, reading.results.state) == ("ok", "absent")


# ── freshness ───────────────────────────────────────────────────────────────

def test_a_feed_nine_hours_old_is_fresh_and_one_ms_older_is_stale(tmp_path):
    root = _write(tmp_path, _signals())
    at_limit = feed.read_store(root, now_ms=GEN + 9 * 3600 * 1000)
    past = feed.read_store(root, now_ms=GEN + 9 * 3600 * 1000 + 1)
    assert at_limit.feed.state == "ok"
    assert past.feed.state == "stale"
    # A stale feed shows no card.
    assert past.feed.signals == ()
    assert past.feed.generated_at == GEN


def test_a_feed_written_in_the_future_is_refused():
    doc = _signals()
    doc["generated_at"] = NOW + 10 * 60 * 1000
    assert _refused(doc) == "generated_in_future"


# ── the 4H boundary and closed candles only ────────────────────────────────

@pytest.mark.parametrize("shift", [1, 60_000, 3600_000])
def test_candle_close_off_a_4h_boundary_is_refused(shift):
    doc = _signals()
    doc["candle_close_ts"] -= shift
    assert _refused(doc) == "candle_close_not_4h"


def test_candle_close_after_generated_at_is_refused():
    doc = _signals()
    doc["candle_close_ts"] += H4
    assert _refused(doc, now=doc["candle_close_ts"] + 1) == "candle_close_after_generated"


def test_candle_close_in_the_future_is_refused():
    doc = _signals()
    doc["candle_close_ts"] += H4
    doc["generated_at"] = doc["candle_close_ts"] + 30_000
    assert _refused(doc, now=doc["candle_close_ts"] - 1) in ("candle_close_in_future", "generated_in_future")


@pytest.mark.parametrize("shift", [1, 3600_000])
def test_decision_close_off_a_4h_boundary_is_refused(shift):
    doc = _signals()
    doc["signals"][0]["decision_close_ts"] -= shift
    assert _refused(doc) == "decision_close_not_4h"


def test_a_daily_signal_decided_off_a_day_boundary_is_refused():
    doc = _signals()
    daily = next(s for s in doc["signals"] if s["timeframe"] == "1d")
    daily["decision_close_ts"] += H4
    for row in daily["candles"]:
        row[0] += H4
    assert _refused(doc) == "decision_close_not_timeframe"


def _decided_one_candle_later(doc: dict) -> dict:
    sig = doc["signals"][0]
    sig["decision_close_ts"] += H4
    for row in sig["candles"]:
        row[0] += H4
    for line in sig["lines"]:
        for pt in line["points"]:
            pt[0] += H4
    for piv in sig["pivots"]:
        piv["ts"] += H4
    return doc


def test_decision_close_in_the_future_is_refused():
    assert _refused(_decided_one_candle_later(_signals())) == "decision_close_in_future"


def test_decision_close_after_generated_at_is_refused():
    doc = _decided_one_candle_later(_signals())
    now = doc["signals"][0]["decision_close_ts"] + 60_000
    assert _refused(doc, now=now) == "decision_close_after_generated"


def test_decision_close_after_the_feeds_last_candle_is_refused():
    doc = _signals()
    doc["candle_close_ts"] -= H4
    assert _refused(doc) == "decision_close_after_candle_close"


def test_a_candle_that_had_not_closed_at_generated_at_is_refused():
    doc = _signals()
    sig = doc["signals"][0]
    last = sig["candles"][-1]
    # A row that opened at the decision close is still forming at generated_at.
    sig["candles"] = sig["candles"][1:] + [[last[0] + H4] + last[1:]]
    assert _refused(doc) == "forming_candle"


def test_a_closed_candle_after_the_decision_is_refused():
    doc = _signals()
    doc["generated_at"] += H4
    doc["candle_close_ts"] += H4
    sig = doc["signals"][0]
    last = sig["candles"][-1]
    sig["candles"] = sig["candles"][1:] + [[last[0] + H4] + last[1:]]
    assert _refused(doc, now=doc["generated_at"] + 1) == "candle_after_decision"


def test_the_last_candle_must_be_the_decision_candle():
    doc = _signals()
    doc["signals"][0]["candles"].pop()
    assert _refused(doc) == "decision_candle_missing"


def test_candles_out_of_order_are_refused():
    doc = _signals()
    c = doc["signals"][0]["candles"]
    c[3], c[4] = c[4], c[3]
    assert _refused(doc) == "bad_candle"


@pytest.mark.parametrize("row_edit", [
    lambda r: r.__setitem__(2, r[3] - 1),        # high below low
    lambda r: r.__setitem__(5, -1.0),            # negative volume
    lambda r: r.__setitem__(4, float("nan")),    # not a number
    lambda r: r.__setitem__(1, True),            # a bool is not a price
    lambda r: r.append(1.0),                     # seven columns
])
def test_a_malformed_candle_is_refused(row_edit):
    doc = _signals()
    row_edit(doc["signals"][0]["candles"][5])
    assert _refused(doc) == "bad_candle"


@pytest.mark.parametrize("n,ok", [(4, False), (5, True), (40, True), (41, False)])
def test_a_signal_carries_five_to_forty_candles(n, ok):
    doc = _signals()
    sig = doc["signals"][0]
    rows = sig["candles"]
    if n <= len(rows):
        sig["candles"] = rows[-n:]
    else:
        first = rows[0]
        sig["candles"] = [[first[0] - H4] + first[1:]] + rows
    # Lines and pivots must stay inside the candles they annotate.
    sig["lines"], sig["pivots"] = [], []
    if ok:
        feed.validate_signals(doc, now_ms=NOW)
    else:
        assert _refused(doc) == "candle_count"


# ── levels ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("targets_r", [
    [1.2, 2.1], [1.2, 2.1, 3.4, 4.0], [1.2, 1.2, 3.4], [2.1, 1.2, 3.4],
    [0, 2.1, 3.4], [-1.2, 2.1, 3.4], ["1.2", 2.1, 3.4], [True, 2.1, 3.4], None,
])
def test_targets_r_must_be_three_increasing_positives(targets_r):
    doc = _signals()
    doc["signals"][0]["targets_r"] = targets_r
    assert _refused(doc) == "targets_r"


def test_targets_r_that_disagree_with_the_prices_are_refused():
    doc = _signals()
    doc["signals"][0]["targets_r"] = [1.3, 2.1, 3.4]
    assert _refused(doc) == "targets_r_mismatch"


def test_a_long_with_its_stop_above_entry_is_refused():
    doc = _signals()
    sig = doc["signals"][0]
    assert sig["direction"] == "long"
    sig["stop"] = sig["entry"] + (sig["entry"] - sig["stop"])
    assert _refused(doc) == "wrong_side"


def test_a_short_with_a_target_above_entry_is_refused():
    doc = _signals()
    sig = next(s for s in doc["signals"] if s["direction"] == "short")
    sig["targets"] = [sig["entry"] + (sig["entry"] - t) for t in sig["targets"]]
    assert _refused(doc) == "wrong_side"


def test_a_short_the_right_way_round_is_accepted():
    # The control for the two above: the fixture's short has its stop above
    # entry and its targets below, and passes.
    doc = _signals()
    sig = next(s for s in doc["signals"] if s["direction"] == "short")
    assert sig["stop"] > sig["entry"] > sig["targets"][0] > sig["targets"][2]
    feed.validate_signals(doc, now_ms=NOW)


# ── identity, vocabulary, shape ─────────────────────────────────────────────

def test_duplicate_ids_are_refused():
    doc = _signals()
    doc["signals"][1]["id"] = doc["signals"][0]["id"]
    assert _refused(doc) == "duplicate_id"


@pytest.mark.parametrize("where,key", [
    ("top", "order_type"), ("top", "leverage"), ("signal", "qty"), ("signal", "size_usd"),
    ("signal", "side"), ("signal", "reduce_only"), ("gate", "execute"), ("signal", "client_oid"),
    ("signal", "place_order"), ("signal", "confirm"), ("top", "webhook_url"), ("signal", "api_key"),
])
def test_a_field_that_looks_like_an_order_instruction_is_refused(where, key):
    doc = _signals()
    target = {"top": doc, "signal": doc["signals"][0], "gate": doc["gate"]}[where]
    target[key] = "market"
    assert _refused(doc) == "order_instruction"


def test_an_order_instruction_inside_a_line_is_refused():
    doc = _signals()
    doc["signals"][0]["lines"][0]["order"] = {"type": "limit"}
    assert _refused(doc) == "order_instruction"


@pytest.mark.parametrize("where", ["top", "signal", "gate"])
def test_an_unknown_field_is_refused(where):
    doc = _signals()
    target = {"top": doc, "signal": doc["signals"][0], "gate": doc["gate"]}[where]
    target["note"] = "hello"
    assert _refused(doc) == "unknown_field"


@pytest.mark.parametrize("missing", ["generated_at", "gate", "signals", "rules_sha256"])
def test_a_missing_top_level_field_is_refused(missing):
    doc = _signals()
    del doc[missing]
    assert _refused(doc) == "missing_field"


@pytest.mark.parametrize("version", [0, 2, "1", True, None, 1.0])
def test_an_unknown_schema_version_is_refused(version):
    doc = _signals()
    doc["schema_version"] = version
    assert _refused(doc) == "schema_version"


def test_a_feed_from_another_rulebook_is_refused():
    doc = _signals()
    doc["rules_sha256"] = "f" * 64
    assert _refused(doc) == "rules_mismatch"


def test_an_unknown_pattern_is_refused():
    doc = _signals()
    doc["signals"][0]["pattern"] = "diamond"
    assert _refused(doc) == "unknown_pattern"


@pytest.mark.parametrize("pattern,direction", [
    ("cup_handle", "short"), ("ascending_triangle", "short"), ("descending_triangle", "long")])
def test_a_direction_the_rulebook_does_not_define_is_refused(pattern, direction):
    doc = _signals()
    sig = next(s for s in doc["signals"] if s["direction"] == direction)
    sig["pattern"] = pattern
    assert _refused(doc) == "direction_not_in_rulebook"


@pytest.mark.parametrize("symbol", ["BTCUSDT", "btc/usdt", "BTC/USD", "<b>X</b>/USDT", ""])
def test_a_symbol_outside_the_pair_shape_is_refused(symbol):
    doc = _signals()
    doc["signals"][0]["symbol"] = symbol
    assert _refused(doc) == "symbol"


@pytest.mark.parametrize("tf", ["1h", "15m", "6h", "4H", ""])
def test_a_timeframe_below_four_hours_or_off_the_list_is_refused(tf):
    doc = _signals()
    doc["signals"][0]["timeframe"] = tf
    assert _refused(doc) == "timeframe"


def test_an_unknown_pivot_label_is_refused():
    doc = _signals()
    doc["signals"][0]["pivots"][0]["label"] = "BUY HERE"
    assert _refused(doc) == "bad_pivot"


def test_a_pivot_off_the_candles_is_refused():
    doc = _signals()
    doc["signals"][0]["pivots"][0]["ts"] += 1
    assert _refused(doc) == "bad_pivot"


def test_a_line_outside_the_candles_is_refused():
    doc = _signals()
    doc["signals"][0]["lines"][0]["points"][0][0] -= 100 * H4
    assert _refused(doc) == "bad_line"


@pytest.mark.parametrize("status", ["passed", "pending", "failed"])
def test_each_gate_status_is_read(status):
    doc = _signals()
    doc["gate"]["status"] = status
    assert feed.validate_signals(doc, now_ms=NOW)["gate"]["status"] == status


def test_an_unknown_gate_status_is_refused():
    doc = _signals()
    doc["gate"]["status"] = "approved"
    assert _refused(doc) == "gate"


# ── the file itself ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,code", [
    ("{not json", "not_json"),
    ('{"schema_version": NaN}', "not_json"),
    ("[]", "not_object"),
    ("", "not_json"),
])
def test_an_unreadable_file_is_invalid_and_carries_no_signal(tmp_path, raw, code):
    reading = feed.read_store(_write(tmp_path, raw_signals=raw), now_ms=NOW)
    assert reading.feed.state == "invalid"
    assert reading.feed.reason == code
    assert reading.feed.signals == ()


def test_an_oversized_file_is_refused_before_it_is_parsed(tmp_path, monkeypatch):
    monkeypatch.setattr(feed, "MAX_FILE_BYTES", 100)
    reading = feed.read_store(_write(tmp_path, _signals()), now_ms=NOW)
    assert (reading.feed.state, reading.feed.reason) == ("invalid", "too_large")


def test_every_refusal_reads_as_invalid_with_no_signal(tmp_path):
    doc = _signals()
    doc["signals"][1]["id"] = doc["signals"][0]["id"]
    reading = feed.read_store(_write(tmp_path, doc), now_ms=NOW)
    assert (reading.feed.state, reading.feed.reason) == ("invalid", "duplicate_id")
    assert reading.feed.signals == ()
    # The detail names a field, never echoes a value from the file.
    assert doc["signals"][0]["id"] not in reading.feed.detail


# ── results.json ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("version", [0, 2, "1", True])
def test_results_with_an_unknown_schema_version_are_refused(version):
    doc = _results()
    doc["schema_version"] = version
    assert _refused_results(doc) == "schema_version"


def test_a_trade_with_an_unknown_outcome_is_refused():
    doc = _results()
    doc["trades"][0]["outcome"] = "win"
    assert _refused_results(doc) == "outcome"


def test_a_trade_opened_before_the_forward_run_is_refused():
    """A backtest replay or a test #77 row has a timestamp before the forward
    paper run began, and the scoreboard counts forward paper trades only."""
    doc = _results()
    doc["trades"][0]["opened_ts"] = feed.FORWARD_SINCE_MS - 1
    assert _refused_results(doc) == "not_forward"
    doc["trades"][0]["opened_ts"] = feed.FORWARD_SINCE_MS
    assert len(feed.validate_results(doc, now_ms=NOW)) == 3


def test_a_trade_closed_before_it_opened_is_refused():
    doc = _results()
    t = doc["trades"][0]
    t["closed_ts"] = t["opened_ts"] - 1
    assert _refused_results(doc) == "trade_times"


def test_a_trade_closed_in_the_future_is_refused():
    doc = _results()
    doc["trades"][0]["closed_ts"] = NOW + 3600_000
    assert _refused_results(doc) == "trade_times"


def test_a_signal_traded_twice_is_refused():
    doc = _results()
    doc["trades"][1]["signal_id"] = doc["trades"][0]["signal_id"]
    assert _refused_results(doc) == "duplicate_trade"


@pytest.mark.parametrize("key", ["qty", "order_id", "leverage", "notional_usd", "pnl_usd"])
def test_a_trade_row_with_an_order_or_money_field_is_refused(key):
    doc = _results()
    doc["trades"][0][key] = 1
    assert _refused_results(doc) in ("order_instruction", "unknown_field")


@pytest.mark.parametrize("net_r", [None, "1.0", float("inf"), True])
def test_a_trade_without_a_finite_net_r_is_refused(net_r):
    doc = _results()
    doc["trades"][0]["net_r"] = net_r
    assert _refused_results(doc) == "net_r"


def test_invalid_results_read_as_invalid_beside_a_valid_feed(tmp_path):
    doc = _results()
    doc["trades"][0]["outcome"] = "win"
    reading = feed.read_store(_write(tmp_path, _signals(), doc), now_ms=NOW)
    assert reading.feed.state == "ok"
    assert (reading.results.state, reading.results.reason) == ("invalid", "outcome")
    assert reading.results.trades == ()


# ── the schema and the validator are one reading ───────────────────────────

def _schema(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def test_the_schema_names_the_validators_vocabulary():
    s = _schema("signals.schema.json")
    item = s["properties"]["signals"]["items"]["properties"]
    assert set(s["required"]) == set(feed.SIGNALS_KEYS) == set(s["properties"])
    assert set(item) == set(feed.SIGNAL_KEYS)
    assert set(s["properties"]["gate"]["properties"]) == set(feed.GATE_KEYS)
    assert item["pattern"]["enum"] == list(FAMILIES)
    assert item["direction"]["enum"] == list(feed.DIRECTIONS)
    assert item["timeframe"]["enum"] == list(feed.TIMEFRAMES)
    assert item["entry_kind"]["enum"] == list(feed.ENTRY_KINDS)
    assert item["status"]["enum"] == list(feed.SIGNAL_STATUSES)
    assert s["properties"]["gate"]["properties"]["status"]["enum"] == list(feed.GATE_STATUSES)
    assert set(item["pivots"]["items"]["properties"]["label"]["enum"]) == set(feed.PIVOT_LABELS)
    assert item["candles"]["maxItems"] == feed.MAX_CANDLES
    assert item["candles"]["minItems"] == feed.MIN_CANDLES
    r = _schema("results.schema.json")
    trade = r["properties"]["trades"]["items"]["properties"]
    assert set(trade) == set(feed.TRADE_KEYS)
    assert trade["outcome"]["enum"] == list(feed.OUTCOMES)
    assert trade["opened_ts"]["minimum"] == feed.FORWARD_SINCE_MS


def test_the_fixture_has_exactly_the_schemas_keys():
    doc = _signals()
    assert set(doc) == set(feed.SIGNALS_KEYS)
    for sig in doc["signals"]:
        assert set(sig) == set(feed.SIGNAL_KEYS)


def test_the_fixtures_are_what_the_builder_writes(tmp_path, monkeypatch):
    """The committed fixtures are the builder's output, byte for byte."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("build_fixtures", FIX / "build_fixtures.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "HERE", tmp_path)
    mod.main()
    for name in ("signals.valid.json", "results.valid.json"):
        assert (tmp_path / name).read_bytes() == (FIX / name).read_bytes(), name


def test_nothing_is_written_by_a_read(tmp_path):
    root = _write(tmp_path, _signals(), _results())
    before = {p: p.read_bytes() for p in (root / "patterns").iterdir()}
    feed.read_store(root, now_ms=NOW)
    assert {p: p.read_bytes() for p in (root / "patterns").iterdir()} == before


def test_reading_does_not_mutate_the_callers_document():
    doc = _signals()
    snapshot = copy.deepcopy(doc)
    feed.validate_signals(doc, now_ms=NOW)
    assert doc == snapshot
