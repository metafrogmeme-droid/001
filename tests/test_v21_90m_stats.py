"""The shadow record: read from a file Dev delivers, or said to be pending.

No figure about how the strategy did is written in this repository. The
numbers come from ``${RUNECLAW_STATE_DIR:-data}/v21_90m/stats.json`` alone,
and this reader decides what of that file may be shown:

* no file: ``pending``, no numbers (never a zero);
* a file that will not read or breaks the contract: ``unreadable``, shown as
  pending with the reason's code, no numbers;
* a file older than seven days: ``stale``, no numbers;
* otherwise every window, and two of them side by side: the gate window and
  the most recent one, each with its trade count and dates. Showing the
  favourable one alone is the defect this exists to prevent.

The windows in ``tests/fixtures/v21_90m/stats.measured.fixture.json`` are a
fixture: measured on a shadow sleeve that is not the live recipe, and used
here only to drive the reader.
"""
from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bot.core.v21_90m import stats
from bot.core.v21_90m.stats import (
    RECORD_KEYS,
    STATUS_PENDING,
    STATUS_READ,
    STATUS_STALE,
    STATUS_UNREADABLE,
    WIRE_WINDOW_KEYS,
    StatsRefused,
    check_stats,
    read_record,
    stats_file,
)

FIXTURE = Path(__file__).parent / "fixtures" / "v21_90m" / "stats.measured.fixture.json"
#: Two days after the fixture's as_of: neither future nor stale.
NOW = int(datetime(2026, 12, 13, 8, 0, tzinfo=UTC).timestamp() * 1000)
DAY = 24 * 3600 * 1000


def doc() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def write(tmp_path: Path, value) -> Path:
    path = tmp_path / "stats.json"
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
    return path


# --- where the file is ------------------------------------------------------


def test_the_file_lives_under_the_bots_state_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNECLAW_STATE_DIR", str(tmp_path))
    assert stats_file() == tmp_path / "v21_90m" / "stats.json"


def test_without_a_state_dir_it_lives_under_data(monkeypatch):
    monkeypatch.delenv("RUNECLAW_STATE_DIR", raising=False)
    path = stats_file()
    assert path.parts[-3:] == ("data", "v21_90m", "stats.json")
    assert path.is_absolute()
    monkeypatch.setenv("RUNECLAW_STATE_DIR", "   ")
    assert stats_file() == path


# --- the three answers with no numbers --------------------------------------


def test_no_file_is_pending_with_no_numbers(tmp_path):
    record = read_record(NOW, path=tmp_path / "missing.json")
    assert tuple(record) == RECORD_KEYS
    assert record["status"] == STATUS_PENDING
    assert record["windows"] == [] and record["shown"] == []
    assert record["as_of_ms"] is None and record["reason"] is None


def test_an_empty_file_is_pending(tmp_path):
    assert read_record(NOW, path=write(tmp_path, ""))["status"] == STATUS_PENDING


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", "null", "\"text\""])
def test_a_file_that_will_not_read_is_unreadable_not_empty(tmp_path, text):
    record = read_record(NOW, path=write(tmp_path, text))
    assert record["status"] == STATUS_UNREADABLE
    assert record["reason"]
    assert record["windows"] == [] and record["shown"] == []


def test_a_directory_where_the_file_should_be_is_unreadable(tmp_path):
    where = tmp_path / "stats.json"
    where.mkdir()
    assert read_record(NOW, path=where)["status"] == STATUS_UNREADABLE


def test_a_record_older_than_seven_days_is_stale_with_no_numbers(tmp_path):
    as_of = datetime.fromisoformat(doc()["as_of"])
    as_of_ms = int(as_of.timestamp() * 1000)
    path = write(tmp_path, doc())
    assert read_record(as_of_ms + 7 * DAY, path=path)["status"] == STATUS_READ
    record = read_record(as_of_ms + 7 * DAY + 1, path=path)
    assert record["status"] == STATUS_STALE
    assert record["as_of_ms"] == as_of_ms
    assert record["windows"] == [] and record["shown"] == []


# --- a record that reads ----------------------------------------------------


def test_every_window_is_read_and_two_are_shown_side_by_side(tmp_path):
    record = read_record(NOW, path=write(tmp_path, doc()))
    assert record["status"] == STATUS_READ
    assert record["sleeve"] == doc()["sleeve"]
    assert record["differences"] == doc()["differences_from_live"]
    assert [w["id"] for w in record["windows"]] == [w["id"] for w in doc()["windows"]]
    for window in record["windows"]:
        assert tuple(window) == WIRE_WINDOW_KEYS
        assert isinstance(window["closed_trades"], int)
        assert isinstance(window["from_ms"], int) and isinstance(window["to_ms"], int)
    # The gate window, and the most recent one: latest end, then latest start.
    assert record["shown"] == ["gate_window", "since_8dec_crypto"]


def test_the_numbers_cross_the_wire_as_text_as_delivered(tmp_path):
    record = read_record(NOW, path=write(tmp_path, doc()))
    by_id = {w["id"]: w for w in record["windows"]}
    source = {w["id"]: w for w in doc()["windows"]}
    for wid, window in by_id.items():
        assert float(window["profit_factor"]) == source[wid]["profit_factor"]
        assert float(window["net_return_pct"]) == source[wid]["net_return_pct"]
        if source[wid]["max_drawdown_pct"] is None:
            assert window["max_drawdown_pct"] is None
        else:
            assert float(window["max_drawdown_pct"]) == source[wid]["max_drawdown_pct"]
        assert window["closed_trades"] == source[wid]["closed_trades"]


def test_the_most_recent_window_is_shown_even_when_it_is_the_worse_one(tmp_path):
    """The fixture's recent window is the losing one. Change which window is
    the favourable one and the pick does not follow it: it follows the dates."""
    better = doc()
    for w in better["windows"]:
        if w["id"] == "since_8dec_crypto":
            w["profit_factor"], w["net_return_pct"] = 9.0, 50.0
    worse = doc()
    a = read_record(NOW, path=write(tmp_path, better))["shown"]
    b = read_record(NOW, path=write(tmp_path, worse))["shown"]
    assert a == b == ["gate_window", "since_8dec_crypto"]


def test_when_the_gate_window_is_the_newest_the_next_newest_is_beside_it(tmp_path):
    changed = doc()
    for w in changed["windows"]:
        if w["id"] == "gate_window":
            w["to"] = "2026-12-11T05:00Z"     # after the others, before the record's as_of
    assert read_record(NOW, path=write(tmp_path, changed))["shown"] == [
        "gate_window", "since_8dec_crypto"]


def test_with_no_gate_verdict_the_two_newest_are_shown(tmp_path):
    changed = doc()
    for w in changed["windows"]:
        w["verdict"] = None
    shown = read_record(NOW, path=write(tmp_path, changed))["shown"]
    assert shown == ["realized_to_11dec_crypto", "since_8dec_crypto"]


# --- the contract: every refusal --------------------------------------------


def refused(changed: dict, now_ms: int = NOW) -> str:
    with pytest.raises(StatsRefused) as raised:
        check_stats(changed, now_ms)
    return raised.value.reason


def with_window(change) -> dict:
    out = doc()
    change(out["windows"][0])
    return out


def test_the_fixture_passes_the_contract():
    assert check_stats(doc(), NOW)["windows"]


@pytest.mark.parametrize("version", [0, 2, "1", None, True, 1.0])
def test_an_unknown_schema_version_is_refused(version):
    changed = doc()
    changed["schema_version"] = version
    assert refused(changed) == "schema_version"


def test_a_missing_schema_version_is_refused():
    changed = doc()
    del changed["schema_version"]
    assert refused(changed) == "schema_version"


def test_an_as_of_in_the_future_is_refused_beyond_five_minutes():
    as_of_ms = int(datetime.fromisoformat(doc()["as_of"]).timestamp() * 1000)
    check_stats(doc(), as_of_ms - 5 * 60 * 1000)
    assert refused(doc(), as_of_ms - 5 * 60 * 1000 - 1) == "as_of_future"


@pytest.mark.parametrize("as_of", ["", "yesterday", "2026-12-11", "2026-12-11T08:03:00", 1765440180])
def test_an_as_of_that_is_not_a_zoned_time_is_refused(as_of):
    changed = doc()
    changed["as_of"] = as_of
    assert refused(changed) == "as_of"


def test_more_than_six_windows_is_refused():
    changed = doc()
    base = changed["windows"][0]
    changed["windows"] = [dict(base, id=f"w{i}") for i in range(7)]
    assert refused(changed) == "windows_count"
    changed["windows"] = changed["windows"][:6]
    check_stats(changed, NOW)


def test_fewer_than_two_windows_is_refused():
    """One window cannot be shown beside another."""
    changed = doc()
    changed["windows"] = changed["windows"][:1]
    assert refused(changed) == "windows_count"
    changed["windows"] = "none"
    assert refused(changed) == "windows_count"


def test_a_duplicate_window_id_is_refused():
    changed = doc()
    changed["windows"][1]["id"] = changed["windows"][0]["id"]
    assert refused(changed) == "window_id"


@pytest.mark.parametrize("key", ["from", "to", "source", "id", "label", "basis", "closed_trades",
                                 "profit_factor", "net_return_pct", "max_drawdown_pct", "verdict"])
def test_a_window_missing_a_key_is_refused(key):
    assert refused(with_window(lambda w: w.pop(key))) == "window_keys"


def test_a_window_with_a_key_the_contract_does_not_name_is_refused():
    """So no dollar figure can ride along in a key nobody reads."""
    assert refused(with_window(lambda w: w.update(net_usd=12.5))) == "window_keys"


@pytest.mark.parametrize("key", ["from", "to"])
@pytest.mark.parametrize("value", [None, "", "soon", "2026-11-27", "2026-11-27T09:11"])
def test_a_window_date_that_is_not_a_zoned_time_is_refused(key, value):
    assert refused(with_window(lambda w: w.update({key: value}))) == "window_dates"


def test_a_window_that_ends_before_it_starts_is_refused():
    assert refused(with_window(lambda w: w.update({"from": "2026-12-11T00:00Z",
                                                   "to": "2026-12-10T00:00Z"}))) == "window_dates"


def test_a_window_that_ends_after_the_record_was_made_is_refused():
    assert refused(with_window(lambda w: w.update(to="2026-12-12T00:00Z"))) == "window_dates"


@pytest.mark.parametrize("source", ["", "   ", None, 7])
def test_a_window_without_a_source_is_refused(source):
    assert refused(with_window(lambda w: w.update(source=source))) == "text"


@pytest.mark.parametrize("basis", ["", "realised", "MARK_TO_MARKET", None, "backtest"])
def test_an_unknown_basis_is_refused(basis):
    assert refused(with_window(lambda w: w.update(basis=basis))) == "window_basis"


@pytest.mark.parametrize("count", [-1, 1.5, "768", None, True, False, float("nan")])
def test_a_bad_trade_count_is_refused(count):
    assert refused(with_window(lambda w: w.update(closed_trades=count))) == "closed_trades"


def test_zero_trades_is_a_count_not_a_refusal():
    check_stats(with_window(lambda w: w.update(closed_trades=0)), NOW)


@pytest.mark.parametrize("key", ["profit_factor", "net_return_pct"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), None, "1.02", True])
def test_a_non_finite_or_missing_figure_is_refused(key, value):
    assert refused(with_window(lambda w: w.update({key: value}))) == key


def test_a_negative_profit_factor_is_refused():
    assert refused(with_window(lambda w: w.update(profit_factor=-0.1))) == "profit_factor"


@pytest.mark.parametrize("value", [0.5, float("nan"), float("inf"), "-6.5", True])
def test_a_drawdown_that_is_positive_or_not_finite_is_refused(value):
    assert refused(with_window(lambda w: w.update(max_drawdown_pct=value))) == "max_drawdown_pct"


def test_a_drawdown_may_be_zero_or_absent():
    check_stats(with_window(lambda w: w.update(max_drawdown_pct=0)), NOW)
    check_stats(with_window(lambda w: w.update(max_drawdown_pct=None)), NOW)


@pytest.mark.parametrize("verdict", [7, "", "x" * 40, ["PASS"]])
def test_a_verdict_that_is_not_a_short_word_is_refused(verdict):
    assert refused(with_window(lambda w: w.update(verdict=verdict))) == "verdict"


@pytest.mark.parametrize("text", [
    "a safe window", "no scams here", "AI-generated record", "AI signal record",
    "made 12 USDT", "up $40", "x" * 200,
])
def test_free_text_with_forbidden_words_money_or_bulk_is_refused(text):
    assert refused(with_window(lambda w: w.update(label=text))) == "text"
    changed = doc()
    changed["differences_from_live"] = [text]
    assert refused(changed) == "text"


def test_a_sleeve_and_differences_of_the_wrong_shape_are_refused():
    changed = doc()
    changed["sleeve"] = None
    assert refused(changed) == "text"
    changed = doc()
    changed["differences_from_live"] = "no chop gate"
    assert refused(changed) == "differences"
    changed = doc()
    changed["differences_from_live"] = ["one"] * 7
    assert refused(changed) == "differences"


def test_keys_that_start_with_an_underscore_are_notes_and_ignored():
    changed = doc()
    changed["_note"] = {"anything": [1, 2, 3]}
    check_stats(changed, NOW)


def test_an_unknown_top_level_key_is_refused():
    changed = doc()
    changed["equity_usd"] = 1000
    assert refused(changed) == "keys"


def test_a_refused_file_reads_as_unreadable_with_its_code(tmp_path):
    changed = copy.deepcopy(doc())
    changed["windows"][0]["closed_trades"] = -3
    record = read_record(NOW, path=write(tmp_path, changed))
    assert record["status"] == STATUS_UNREADABLE
    assert record["reason"] == "closed_trades"
    assert record["windows"] == [] and record["shown"] == []


def test_the_reader_never_writes(tmp_path):
    path = write(tmp_path, "{broken")
    before = path.read_bytes()
    read_record(NOW, path=path)
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["stats.json"]


def test_the_module_reads_the_state_dir_and_nothing_else_from_the_environment():
    text = Path(stats.__file__).read_text(encoding="utf-8")
    assert "RUNECLAW_STATE_DIR" in text
