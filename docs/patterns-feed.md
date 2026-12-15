# Pattern signals feed (paper only)

The strategy lab's `chart_ict` producer finds chart patterns from pattern
rulebook v3 on closed 4H candles. This repository **reads** what it writes
and shows each signal as a paper card: in Telegram (`/chartpatterns`) and in a
Patterns tab on the website. Nothing here places, confirms, copies or signs
anything, and nothing here reads a live flag.

> **What the lab measured.** Strategy-lab test #77 found no pattern that beat
> random entries after fees. That is why every surface says "paper", why the
> hit-rate tile reads "Hit rate: pending paper replay" until the lab's gate
> passes, and why the scoreboard is labelled "Paper results · not yet
> validated".

The detector is the lab's own BSL code and is **not** vendored here. This
repository holds the contract, a validator, two readers and the renderers.

## The flag

`PATTERN_SIGNALS_ENABLED`, off by default everywhere.

- Off unless the value is `1` or `true` (any case, surrounding space ignored).
  `yes`, `on`, empty, unset, and an environment that cannot be read are all
  off. The bot reads it in `bot/patterns/flag.py`, the website in
  `app/lib/pattern_signals_flag.js`. They are two switches: the bot reads its
  `.env`, the website its `web.env`.
- While off, everyone is told **"Pattern signals are not on yet"** and the
  store is not read for them. An admin sees an admin preview under the banner
  **"Admin preview. Not public."**: on the website an admin is
  `users.plan === 'admin'` (through `flag_on_for` in
  `app/lib/admin_preview.js`, `READERS.PATTERN_SIGNALS_ENABLED`); on Telegram
  it is an id in `config.telegram.admin_ids`.
- The alert job sends nothing while the flag is off, whoever opted in.

## The store

`${RUNECLAW_STATE_DIR:-data}/patterns/`, written atomically by the producer:

| file | holds | missing reads |
|---|---|---|
| `signals.json` | the gate's status, the last closed 4H candle, one entry per signal with its levels and its last closed candles (at most 40) | "no signals yet" |
| `results.json` | forward paper trades of those signals, and nothing else | "no results yet" |

The structure is `tests/fixtures/patterns/signals.schema.json` and
`results.schema.json`; `signals.valid.json` and `results.valid.json` beside
them are valid examples, and `build_fixtures.py` regenerates all of them. The
validator is `bot/patterns/feed.py`. Neither file is ever written here. This
repository writes one file of its own, beside that directory:
`${RUNECLAW_STATE_DIR:-data}/pattern_alerts.json`, each chat's alert choice and
what it was already sent.

### Three outcomes, not two

| reading | when | every surface says | cards |
|---|---|---|---|
| `absent` | the file does not exist | "no signals yet" / "no results yet" | none |
| `stale` | valid, but `generated_at` is more than 9 hours old | "feed stale" | **none** |
| `invalid` | the file breaks a rule | "feed unreadable (<rule>)" | none |
| `ok` | valid and fresh | the cards | yes |

A refused file is refused **whole**: no signal and no trade from it is shown.
A refusal names the rule (for example `forming_candle`, `wrong_side`,
`order_instruction`) and never a value from the file. A bridge that is down or
answers in a shape the page does not read is a sentence naming a class, never
an empty list. The reply's status decides the class before its body does:

| the website's request got | class | the page adds |
|---|---|---|
| no answer, or no answer in time | `BridgeOffline`, `BridgeTimeout` | nothing |
| a 404, whatever the body | `BridgeRouteMissing` | the server that answered has no `/chartpatterns` route (HTTP 404) |
| any other non-2xx status | the class the bridge named, or else `BridgeError` | the status, when it is one |
| a 2xx whose body is not a JSON object | `BadBridgeResponse` | the bridge answered, but not with a feed |

A 404 is about the route, not the feed. The tunnel's bridge rule matched
`^/(insight|patterns|lab|health)`, so `/chartpatterns` reached the tunnel's
catch-all, `http_status:404` with an empty body, which used to read as
`BadBridgeResponse` while the bridge was serving the feed fine.
`docs/DEPLOY_COMMANDS.md` shows the rule with `chartpatterns` added,
`app/test/the_tunnel_routes_every_bridge_path_the_site_asks.test.js` fails when
the website asks the bridge for a path that rule does not match, and
`scripts/verify_deploy.sh` asks `${BOT_API_URL}/chartpatterns/feed` through
the tunnel.

### What a schema cannot say, and the validator checks

- Every candle it reads had closed when the file was written: no forming
  candle, every close on a 4H boundary in UTC, none in the future.
- The stop and the targets are on the right side of the entry; `targets_r`
  are three increasing positives that agree with the prices to within 0.05R.
- Ids are unique; a pattern is one of the rulebook's twelve families
  (`bot/patterns/families.py`) in a direction the rulebook defines;
  `rules_sha256` is rulebook v3's.
- **No key anywhere names an order instruction**: a size, a side to send, a
  leverage, a venue, an amount, a key, a secret or a wallet refuses the whole
  file (`order_instruction`). The feed carries levels to draw, nothing to send.
- A paper trade was opened after the forward run began, so a backtest replay
  or a test #77 row cannot be counted as one.

## Scheduling the producer

**PROPOSAL, NOT INSTALLED.** Nothing in this repository installs, enables or
starts the two files below, and no server was changed to write them.

The producer is the strategy lab's `python -m lab.feed.pattern_feed --out DIR`
(`metafrogmeme-droid/runeclaw-strategy-lab`, `lab/feed/pattern_feed.py`). It
reads closed public candles, runs `chart_ict`, and writes `signals.json`,
`results.json` and its own `producer_state.json` into `DIR`, beside an empty
`.producer.lock` it holds while a pass writes. The reader opens the first two
and nothing else in the directory. It needs no key and places no order. It runs from a checkout of the lab, with the lab's venv, on
the box where the bridge runs, because the bridge reads the files from disk.

| file | what it is |
|---|---|
| `scripts/systemd/runeclaw-pattern-feed.service` | one pass: `Type=oneshot`, `User=runeclaw`, `NoNewPrivileges=true`, `PrivateTmp=true`, no `Restart=`, no `EnvironmentFile=` |
| `scripts/systemd/runeclaw-pattern-feed.timer` | `OnCalendar=*-*-* 00/4:02:00 UTC`: two minutes after each 4H close. `Persistent=true`, so a pass missed while the box was off runs once at the next boot |

### The output directory

The service passes `--out ${RUNECLAW_STATE_DIR}/patterns` and sets, as
shipped:

```text
Environment=RUNECLAW_STATE_DIR=/home/runeclaw/runeclaw/data
```

That value must be the bot's state directory as an absolute path, because
the bridge reads `${RUNECLAW_STATE_DIR:-data}/patterns`
(`bot/patterns/feed.py`, `store_dir`): the value in the bot's `.env` where
one is set, and otherwise `<bot checkout>/data`. A producer that writes
anywhere else leaves the tab on "no signals yet". The directory must exist
and be writable by the unit's user; the producer writes a temporary file
there and renames it, so a reader never sees a partial file.

### What the producer needs on the box

Read from the lab's `main` at `3f0ae8e` (15 Dec 2026), where the producer
landed as `metafrogmeme-droid/runeclaw-strategy-lab#78`. None of it was run
on a host from here.

- **The lab's venv.** `uv sync --locked` in the lab checkout (Python 3.13)
  makes the `.venv` whose `python` the unit's `ExecStart` names.
- **A candle cache it can write.** `data/lab/cache` under the unit's
  `WorkingDirectory` unless `--cache-dir` says otherwise. With an empty
  cache the first pass downloads each market's whole 1h history (the lab's
  doc says a few hundred requests); later passes fetch one page per market.
  Whether that first pass fits inside the unit's `TimeoutStartSec=600` was
  not measured. If systemd stops it, run the same command once by hand as
  the unit's user, then start the unit.
- **Outbound HTTPS to the venue's public candle endpoint.** No key.
- **Funding files, or no filled paper trade is ever booked.** The unit as
  shipped passes neither `--funding-dir` nor `--funding-manifest`. Without
  both, the producer writes a `results.json` row only for a plan that
  expired unfilled; a signal whose trade filled and finished reads `closed`
  and has no row. To book those, add the two arguments to `ExecStart`,
  pointing at the lab's funding archive and its manifest on the box. Rows
  then still trail by about a month, because the archive the lab's locked
  rules name is published a month late. Which of these the box runs is the
  owner's choice, and the unit does not make it.

| producer exit | meaning | files |
|---|---|---|
| 0 | written | new |
| 2 | bad command line | unchanged |
| 3 | the venue could not be read | unchanged |
| 4 | refused: rules not the locked ones, stale candles, a contract rule, a damaged state file, another pass still running | unchanged |

Any exit but 0 leaves the unit `failed` in `systemctl status` until the next
pass, and the last good files in place. A feed nobody rewrites goes stale
nine hours after its `generated_at`.

### Installing

Adjust `User=`, `WorkingDirectory=`, the `ExecStart` path and
`RUNECLAW_STATE_DIR` in the service to match the box first. Then one pass by
hand, before the timer exists:

```bash
sudo cp scripts/systemd/runeclaw-pattern-feed.service /etc/systemd/system/
```

```bash
sudo systemctl daemon-reload
```

```bash
sudo systemctl start runeclaw-pattern-feed.service
```

```bash
journalctl -u runeclaw-pattern-feed -n 50
```

A pass that wrote exits 0; the table above says what the other exits mean.
Check that the bridge reads what was written (run on the bot box;
`state` should be `ok`, and `absent` means the two processes disagree about
the directory):

```bash
curl -s http://127.0.0.1:8000/chartpatterns/feed | head -c 300
```

Only then the timer:

```bash
sudo cp scripts/systemd/runeclaw-pattern-feed.timer /etc/systemd/system/
```

```bash
sudo systemctl daemon-reload
```

```bash
sudo systemctl enable --now runeclaw-pattern-feed.timer
```

```bash
systemctl list-timers runeclaw-pattern-feed.timer
```

Installing the timer turns nothing on for the public:
`PATTERN_SIGNALS_ENABLED` stays off, and an admin sees the cards in the admin
preview. The gate in `signals.json` stays `pending` until the lab's own gate
report says otherwise, so every hit-rate tile reads "pending paper replay".

### Rollback

```bash
sudo systemctl disable --now runeclaw-pattern-feed.timer
```

The files already written stay. With no new pass, the reader calls the feed
stale nine hours after the last `generated_at` and shows no cards. To go back
to "no signals yet" at once, move `signals.json` and `results.json` out of
the directory (the reader reads a missing file as absent). Move
`producer_state.json` with them, and put all three back together if the
forward paper record is to continue later: the producer refuses to run
beside a `results.json` that holds trades when its state file is missing,
so that it cannot rewrite a booked row.

To remove the two unit files as well:

```bash
sudo rm /etc/systemd/system/runeclaw-pattern-feed.timer /etc/systemd/system/runeclaw-pattern-feed.service
```

```bash
sudo systemctl daemon-reload
```

## The card

The locked RUNECLAW signal-card design: layout A is portrait 1080×1350, layout
B square 1080×1080. Levels are in R: targets `+R`, stop `−1.0R`, entry `E`. No
coin price is drawn. The badge is "PAPER SIGNAL — not a trade call"; the footer
reads "RUNECLAW · PAPER SIGNAL · 4H CLOSE <UTC time>" and "Paper test · not
financial advice"; the caption reads "DETECTED · <PATTERN> · <PAIR> <TF>". The
chart is the signal's last closed candles (at most 40). A pivot label that would be
drawn across the volume caption moves sideways until it clears it, the same way
in both renderers.

The hit-rate tile, from `results.json` only (`bot/patterns/scoreboard.py`):

| gate | trades for the pattern | tile |
|---|---|---|
| pending | any | "Hit rate: pending paper replay" |
| failed | any | "Hit rate: paper replay did not pass" |
| passed | fewer than 30 filled | "Hit rate: too few trades to judge · n=<n> paper trades" |
| passed | 30 or more filled | "<pct>% · n=<n> paper trades" |

A hit is TP1 or better. An `expired` signal never filled: it is counted beside
the scoreboard, never inside a rate or a mean.

Telegram draws the card with Pillow (`bot/formatters/pattern_card.py`); the
website draws it with HTML and SVG (`app/public/js/pattern-cards.js`,
`app/public/css/pattern-card.css`), layout A under 720 px and B above.
`tests/test_pattern_card_parity.py` renders both from one fixture and asserts
they show the same strings. The fonts (Orbitron, Chakra Petch, JetBrains Mono,
Inter) are vendored under the SIL Open Font License from google/fonts, with
the licence texts beside them in `bot/formatters/fonts/` and
`app/public/fonts/patterns/`.

### Screenshots

Rendered from the test fixtures (`tests/fixtures/patterns/`), not from a live
feed: the pairs, levels and times are fixture values. The web shots are the
Patterns tab against the bridge's recorded answers for that fixture; in the
full-page phone shot the fixed bottom bar and chat button are hidden, because a
full-page capture paints them mid-page.

| Telegram, layout A | Telegram, layout B |
|---|---|
| ![layout A, long](assets/patterns/telegram-A-long.png) | ![layout B, long](assets/patterns/telegram-B-long.png) |
| ![layout A, short](assets/patterns/telegram-A-short.png) | ![layout B, short](assets/patterns/telegram-B-short.png) |

Web: [desktop](assets/patterns/web-desktop.jpg), [phone](assets/patterns/web-phone.jpg).

## Telegram: `/chartpatterns`

Not `/patterns`: that name was already the operator's learning-store view, and
it still is.

- `/chartpatterns`: the three newest open signals as cards.
- `/chartpatterns <symbol>`: only that symbol's pairs.
- `/chartpatterns all`: up to ten one-line summaries.
- `/chartpatterns alerts on|off`, `/chartpatterns help`.
- Buttons: **"Alerts: on/off"** and **"Open on the web"**, and nothing else.
- Alerts are opt-in per chat, checked every 5 minutes, at most 5 a day, and a
  signal is sent to a chat once (the record survives a restart).
- `/chartpatterns trade`, or a free-text ask such as "copy the bull flag
  signal", is answered **"Blocked by your rule: pattern signals are paper
  only."**

The command is listed in `ADMIN_EXTRA_MENU`, not the public menu; moving it is
part of turning the flag on.

## Website: the Patterns tab

The dashboard's Patterns tab: header "Pattern signals · PAPER ONLY", filters
for pattern, symbol and direction, the cards, and a paper scoreboard with `n`
beside every figure, "no results yet" when there is nothing, "too few trades to
judge" under 30, and "Paper results · not yet validated" until the gate
passes.

| route | served by | auth |
|---|---|---|
| `GET /api/chartpatterns/feed` | `app/routes/chart_patterns.js` | `optionalAuth`, 60 a minute per IP |
| `GET /api/chartpatterns/scoreboard` | `app/routes/chart_patterns.js` | `optionalAuth`, 60 a minute per IP |
| `GET /chartpatterns/feed`, `/chartpatterns/scoreboard` | the bridge, `bot/api/patterns.py` | asked by the website at `BOT_API_URL` |

Not `/api/patterns`: that is Deep Scan's live read for one symbol. There is no
POST, PUT, PATCH or DELETE, the route forwards nothing the caller sends, and
the tab has no button, link or form on a card.

The flag and the admin preview are applied by the website, not by the bridge.
The bridge binds `127.0.0.1` unless `API_BRIDGE_HOST` says otherwise, and its
two routes are recorded as reasoned exemptions in the `fastapi-route-auth` rule
of `scripts/guard_lint.py`, the same way Deep Scan's `/patterns/{symbol}` is.
A caller who reaches the bridge's port directly reads the paper feed whatever
the flag says. That feed has levels in R, no account, no dollar amount and no
caller input.

## What holds it

| test | holds |
|---|---|
| `tests/test_pattern_feed_contract.py` | the validator, rule by rule |
| `tests/test_pattern_scoreboard.py` | the scoreboard and tile maths; no hard-coded result |
| `tests/test_pattern_card_telegram.py` | the Pillow card's geometry and strings |
| `tests/test_pattern_card_parity.py` | web card and Telegram card show the same strings |
| `tests/test_pattern_command.py` | the flag, the admin preview, the command, its buttons |
| `tests/test_pattern_alerts.py` | opt-in, daily cap, dedupe, nothing while off |
| `tests/test_pattern_bridge.py` | the bridge's GET answers in each state |
| `tests/test_pattern_signals_never_reach_the_order_path.py` | static import closure, a fresh interpreter, the package's vocabulary |
| `tests/test_pattern_signals_leave_live_arming_alone.py` | every door driven under a recording environment; no live name in the code |
| `tests/test_pattern_signals_wording.py` | every string added and every string shown keeps the wording rules |
| `app/test/pattern_signals.test.js` | the flag, the admin preview, GET only, class-name failures, no live switch |
| `app/test/pattern_cards.test.js` | no door in the markup, the states, no result written into the page |
| `app/test/pattern_tab.smoke.test.js` | the tab in Chromium at phone and desktop widths |
| `tests/test_the_pattern_feed_units_are_a_proposal.py` | the producer's unit and timer: one paper pass, no key, the reader's directory, the 4H schedule, nothing installs them |
