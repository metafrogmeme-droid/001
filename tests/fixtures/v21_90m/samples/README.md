# Review samples (not a record)

Rendered for the pull request from the contract snapshot
(`tests/fixtures/v21_90m/web_snapshot.json`) at its own `now_ms`. No test
reads these files.

- `card-{A,B}-*.png`: `bot/formatters/v21_strategy_card.py`, layouts A
  (1080×1350) and B (1080×1080), for a fresh long, a fresh short, a long held by
  the chop gate and a short waiting for the next bar.
- `*-record-measured-fixture.png`: the shadow record tile drawn from the
  **fixture** record (`stats.measured.fixture.json`). Its figures are a fixture,
  not a measurement of the live strategy, and they appear nowhere outside
  `tests/fixtures`.
- `*-record-pending.png`: the same card with no stats file: "Shadow record:
  pending", no figure.
- `web-phone-390.png`, `web-desktop-1280.png`: the website's panel
  (`app/public/js/v21-90m-view.js`, `app/public/v21-90m.css`) for a member, at
  390 px and 1280 px, with the SOL/USDT card open. Colours quantized to keep the
  files small.

They can be deleted before merge without changing anything else.
