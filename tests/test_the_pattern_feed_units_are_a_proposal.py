"""The pattern-feed producer's unit and timer are a proposal, and say what they do.

The Patterns tab reads ``${RUNECLAW_STATE_DIR:-data}/patterns`` and nothing
wrote it (docs/patterns-feed.md). The producer is the strategy lab's
``python -m lab.feed.pattern_feed --out DIR``; it is not in this repository.
What is here is how it would be scheduled: a oneshot service and a timer in
``scripts/systemd/``, in the shape of the position watchdog's, that nothing
installs.

What these tests hold:

- the service is one pass of the lab's producer, as the ``runeclaw`` user,
  with the watchdog unit's hardening, no restart, no deploy step, and no
  environment file: the producer reads public candles and is handed no key;
- it writes where this repository reads: the ``--out`` directory is the one
  ``bot.patterns.feed.store_dir`` returns for the unit's own state directory;
- the timer fires two minutes after every 4h close in UTC, catches up a pass
  missed while the box was off, and one missed pass does not make the feed
  stale;
- nothing in the repository installs or starts either, and the install steps,
  the output directory and the rollback are in docs/patterns-feed.md.

The calendar is read by a small parser here and, where ``systemd-analyze`` is
installed, by systemd itself. A box without it skips that test and says so.
"""
from __future__ import annotations

import configparser
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from bot.patterns import feed

ROOT = Path(__file__).resolve().parent.parent
UNITS = ROOT / "scripts" / "systemd"
SERVICE = "runeclaw-pattern-feed.service"
TIMER = "runeclaw-pattern-feed.timer"
WATCHDOG = "runeclaw-position-watchdog.service"
DOC = "docs/patterns-feed.md"

FOUR_HOURS_S = 4 * 3600
HARDENING = ("NoNewPrivileges", "PrivateTmp")


def _unit(name):
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    assert parser.read(UNITS / name, encoding="utf-8"), f"{name} is gone"
    return parser


def _text(name):
    return (UNITS / name).read_text(encoding="utf-8")


# --- the service --------------------------------------------------------------

class TestTheService:
    def test_it_is_one_pass_of_the_labs_producer(self):
        unit = _unit(SERVICE)
        service = unit["Service"]
        assert service["Type"] == "oneshot"
        assert service["User"] == "runeclaw"
        argv = service["ExecStart"].split()
        assert argv[0].endswith("/.venv/bin/python")
        assert argv[1:] == ["-m", "lab.feed.pattern_feed", "--out", "${RUNECLAW_STATE_DIR}/patterns"]
        # A oneshot started by a timer: nothing restarts it and nothing enables it.
        assert "Restart" not in service
        assert not unit.has_section("Install")

    def test_it_runs_from_the_lab_and_not_from_the_bot(self):
        service = _unit(SERVICE)["Service"]
        # The bot's units run deploy.sh first and work in the bot's checkout.
        # This one does neither: it is another repository's program.
        assert "ExecStartPre" not in service
        assert "ExecStartPost" not in service
        bot_dirs = {_unit(u)["Service"]["WorkingDirectory"]
                    for u in ("runeclaw-bot.service", "runeclaw-bridge.service", WATCHDOG)}
        assert service["WorkingDirectory"] not in bot_dirs
        assert service["ExecStart"].startswith(service["WorkingDirectory"] + "/")
        # No module of this repository is started by it.
        assert not re.search(r"-m\s+bot\.|api_bridge", service["ExecStart"])

    def test_it_is_handed_no_environment_file_and_no_key(self):
        service = _unit(SERVICE)["Service"]
        # The bot's .env holds the exchange keys. The producer reads public
        # candles, so the unit loads no file and sets one variable.
        for way_in in ("EnvironmentFile", "PassEnvironment", "LoadCredential",
                       "LoadCredentialEncrypted", "SetCredential", "ImportCredential"):
            assert way_in not in service, way_in
        names = [pair.split("=", 1)[0] for pair in service["Environment"].split()]
        assert names == ["RUNECLAW_STATE_DIR"]
        secret_like = re.compile(r"KEY|SECRET|TOKEN|PASSWORD|PASSPHRASE|PRIVATE", re.I)
        for key in ("Environment", "ExecStart"):
            assert not secret_like.search(service[key]), key

    def test_it_writes_where_this_repository_reads(self):
        service = _unit(SERVICE)["Service"]
        name, state_dir = service["Environment"].split("=", 1)
        assert name == "RUNECLAW_STATE_DIR"
        assert state_dir.startswith("/"), "a relative state directory depends on who starts the unit"
        out = service["ExecStart"].split()[-1].replace("${RUNECLAW_STATE_DIR}", state_dir)
        # The reader's own answer for the same setting, not a path written twice.
        assert Path(out) == feed.store_dir({"RUNECLAW_STATE_DIR": state_dir})
        # And the reader does follow the setting: another value moves it.
        assert feed.store_dir({"RUNECLAW_STATE_DIR": "/srv/other"}) == Path("/srv/other/patterns")

    def test_it_has_the_watchdog_units_hardening(self):
        ours, theirs = _unit(SERVICE)["Service"], _unit(WATCHDOG)["Service"]
        for key in HARDENING:
            assert theirs[key] == "true", f"the watchdog unit no longer sets {key}"
            assert ours[key] == theirs[key]
        for key in ("StandardOutput", "StandardError"):
            assert ours[key] == theirs[key] == "journal"
        assert ours["SyslogIdentifier"] == "runeclaw-pattern-feed"
        # A pass that hangs is ended; the next tick starts a fresh one.
        assert 0 < int(ours["TimeoutStartSec"]) < FOUR_HOURS_S


# --- the timer ----------------------------------------------------------------

CALENDAR = re.compile(r"^\*-\*-\* (\d{2})/(\d+):(\d{2}):(\d{2}) UTC$")


def _daily_seconds(expr):
    """Seconds after 00:00 UTC at which ``*-*-* HH/N:MM:SS UTC`` fires."""
    m = CALENDAR.match(expr)
    assert m, f"not a calendar this test reads: {expr!r}"
    start, step, minute, second = (int(g) for g in m.groups())
    assert step > 0
    return [h * 3600 + minute * 60 + second for h in range(start, 24, step)]


class TestTheTimer:
    def test_it_starts_the_service(self):
        timer = _unit(TIMER)
        assert timer["Timer"]["Unit"] == SERVICE
        assert timer["Install"]["WantedBy"] == "timers.target"

    def test_it_fires_two_minutes_after_every_4h_close_in_utc(self):
        fires = _daily_seconds(_unit(TIMER)["Timer"]["OnCalendar"])
        assert len(fires) == 6
        # A 4h candle closes on a multiple of four hours from 00:00 UTC
        # (candle_close_ts is a multiple of 14400000 ms in the contract).
        assert [t % FOUR_HOURS_S for t in fires] == [120] * 6
        assert [t // FOUR_HOURS_S for t in fires] == [0, 1, 2, 3, 4, 5]

    def test_the_parser_reads_what_it_claims(self):
        assert _daily_seconds("*-*-* 00/4:02:00 UTC") == [120 + h * 3600 for h in (0, 4, 8, 12, 16, 20)]
        assert _daily_seconds("*-*-* 01/6:30:00 UTC") == [h * 3600 + 1800 for h in (1, 7, 13, 19)]
        # Local time, or a calendar with no zone, is not a 4h close in UTC.
        for bad in ("*-*-* 00/4:02:00", "*:02", "*-*-* 00/4:02:00 Europe/Amsterdam"):
            with pytest.raises(AssertionError):
                _daily_seconds(bad)

    def test_a_missed_pass_is_caught_up_and_does_not_make_the_feed_stale(self):
        timer = _unit(TIMER)["Timer"]
        assert timer["Persistent"] == "true"
        # Two intervals: the pass that was missed and the one after it.
        assert 2 * FOUR_HOURS_S * 1000 < feed.STALE_AFTER_MS
        # A third would be stale, which is what the reader should then say.
        assert 3 * FOUR_HOURS_S * 1000 > feed.STALE_AFTER_MS
        # No boot or interval trigger beside the calendar: a pass between
        # closes would only rewrite the same closed candle.
        for key in ("OnBootSec", "OnUnitActiveSec", "OnStartupSec", "OnActiveSec"):
            assert key not in timer

    def test_systemd_reads_the_calendar_the_same_way(self):
        exe = shutil.which("systemd-analyze")
        if not exe:
            pytest.skip("systemd-analyze not available: systemd was NOT asked about the calendar")
        expr = _unit(TIMER)["Timer"]["OnCalendar"]
        proc = subprocess.run([exe, "calendar", "--iterations=6", expr],
                              capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, proc.stderr
        stamps = re.findall(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) UTC", proc.stdout)
        assert len(stamps) == 6, proc.stdout
        seconds = sorted(
            int(datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()) % 86400
            for s in stamps)
        assert seconds == _daily_seconds(expr)

    def test_systemd_accepts_every_directive(self):
        exe = shutil.which("systemd-analyze")
        if not exe:
            pytest.skip("systemd-analyze not available: the schema was NOT checked")
        for name in (SERVICE, TIMER):
            proc = subprocess.run([exe, "verify", str(UNITS / name)],
                                  capture_output=True, text=True, timeout=60)
            blob = f"{proc.stdout}\n{proc.stderr}"
            # Path and user complaints are about this box, not the unit.
            bad = [ln for ln in blob.splitlines()
                   if "Unknown key name" in ln or "Failed to parse" in ln or "Unknown section" in ln]
            assert bad == [], f"systemd rejects part of {name}:\n  " + "\n  ".join(bad)


# --- a proposal ---------------------------------------------------------------

class TestItIsAProposal:
    @pytest.mark.parametrize("path", [
        "scripts/systemd/runeclaw-status.sh", "scripts/launch_all.sh.template",
        "scripts/bot_status.py", "deploy.sh", "docker-compose.yml", "Dockerfile", "Makefile"])
    def test_nothing_in_the_repository_installs_or_starts_it(self, path):
        text = (ROOT / path).read_text(encoding="utf-8")
        assert "pattern-feed" not in text and "pattern_feed" not in text

    def test_both_files_say_so_and_name_the_document(self):
        for name in (SERVICE, TIMER):
            text = _text(name)
            assert "PROPOSAL, NOT INSTALLED" in text.splitlines()[2], name
            assert DOC in text, name
        assert "paper" in _unit(SERVICE)["Unit"]["Description"].lower()

    def test_the_document_has_the_install_steps_the_output_directory_and_the_rollback(self):
        doc = (ROOT / DOC).read_text(encoding="utf-8")
        start = doc.index("## Scheduling the producer")
        end = doc.index("\n## ", start + 1)
        section = doc[start:end]
        assert "PROPOSAL, NOT INSTALLED" in section
        for line in (
            f"sudo cp scripts/systemd/{SERVICE} /etc/systemd/system/",
            f"sudo cp scripts/systemd/{TIMER} /etc/systemd/system/",
            "sudo systemctl daemon-reload",
            f"sudo systemctl enable --now {TIMER}",
            f"sudo systemctl disable --now {TIMER}",
        ):
            assert line in section, line
        # The directory, as the unit spells it and as the reader does.
        assert "${RUNECLAW_STATE_DIR}/patterns" in section
        assert "${RUNECLAW_STATE_DIR:-data}/patterns" in section
        # What the unit says about itself is what the document says.
        unit = _unit(SERVICE)["Service"]
        assert unit["Environment"] in section
        assert _unit(TIMER)["Timer"]["OnCalendar"] in section
        assert "lab.feed.pattern_feed" in section
        assert "### Rollback" in section
