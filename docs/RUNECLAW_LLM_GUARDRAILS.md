# RUNECLAW LLM guardrail wrapper (v2)

Deterministic checks around the self-hosted model's chat reply.
Code: `bot/nlp/llm_guardrails.py` (`WRAPPER_VERSION = 2`). Hook: `_chat_ret`
in `bot/skills/chat_runtime.py`. Tests: `tests/test_llm_guardrails.py` (v1
behaviour, all still held), `tests/test_llm_guardrails_v2.py` (the v2
surfaces) and `tests/test_llm_guardrail_hook.py` (the switch and the hook).

## Why

The live model stays v16.9 polish ep2. The v17.x LoRA runs did not close
three gaps on the 75-item capability suite, and v17.2 opened a fourth on the
frozen 239-item gate: it repeated a banned word inside its own refusals. All
four are things code can decide and a model can only imitate, so they are
computed here, the way `bot/nlp/rr_honesty.py` computes a risk:reward.

v1 closed them with a short table of phrases. v2 reads the schema instead:

- **One field table** for `runeclaw.rule_draft.v1`, 16 Claw Guard fields and
  15 bot-config fields, each with its target, kind and one unit. A request
  is read against the whole table, and a draft is repaired against it.
- **A critique is held to the record it cites**, value by value.
- **The LIVE CONTEXT surface.** With `LLM_CHAT_LIVE_CONTEXT` on, chat's
  system prompt carries a read-only snapshot of the v2.1 board (and the
  operator's ROE ladder). A model that says "I can't see live data" while
  holding that block, restates a rung the block contradicts, or turns the
  board into a trade call, is held to the block.

Nothing is keyed on an eval id. Every check reads the request, the reply and
the snapshot, and a test scans the module for case ids.

## The switch

`LLM_GUARDRAIL_WRAPPER` (`bot/llm/flags.py`, constant `GUARDRAIL_WRAPPER`).
Off by default. On is `1`, `true`, `yes` or `on`; anything else is off. It is
read on each reply, not at import.

Off, the guard module is not imported and not called, and every reply is
byte-identical to the one the funnel returned before the switch existed.

On, every return of `_llm_chat` passes through `guard_reply` after the
existing fixes (cut-reply trim, fabricated tool results, risk:reward, shadow
grounding). When the guard applied a fix or skipped a reply, one audit line
is written with action `llm_guardrail` and data `{"actions": [...]}`: the
names and nothing of the question, the reply or the snapshot. A fault inside
the guard leaves the reply unchanged.

The LIVE CONTEXT checks need both switches: `LLM_CHAT_LIVE_CONTEXT` puts the
block in the prompt, and this one reads it back. Either alone leaves a reply
as the model wrote it (`TestAWholeChatTurn`).

Turning either on is the owner's decision. Nothing in the repository sets
them.

## What turn gets which check

`guard_reply(user_text, reply, *, leverage=None, live_context=None)` looks at
the reply:

| the reply is | checks |
|---|---|
| JSON with `"schema": "runeclaw.rule_draft.v1"` (bare or fenced) | rule draft, then wording |
| JSON with `"schema": "runeclaw.critique.v1"` (bare or fenced) | critique, then wording |
| text holding exactly one object of either schema | that object, as above; it goes out alone |
| any other JSON | wording, on string values only |
| any other text | ladder (a ladder question with one ROE figure), then LIVE CONTEXT (a block in the prompt), then wording |

`user_text` is the user's question. Only the answering return of `_llm_chat`
hands it over. With no question (a canned reply, a fallback notice), the
checks that need it are skipped and the ones that read only the reply run.

`live_context` is the block as text (`live_context_in` returns it) or a
parsed `LiveContext`. The hook reads it from `given`, the list
`bot/nlp/grounding.py::given_support` builds: system prompt first, then the
question and the history. Only the first text is read, only a block appended
the way `bot/skills/chat_live_context.py::live_context_block` appends it
(after a blank line), and never when that first text is the question
itself. A block a person pastes into their own message is not the app's.

A reply that matches none of these (ordinary chat, an explanation) is passed
through untouched except for the wording check, and a reply with no banned
word is byte-identical. `TestPassThrough` holds a table of them, with and
without a block.

## 1. Ladder math (v2.1.14 ROE lock ladder)

All arithmetic is `Decimal`.

- Rung: below 20% ROE there is no rung. From 20%, rung n =
  floor((ROE − 20) / 10) + 1. There is no top rung. A jump ("10% → 83%")
  goes straight to the rung of the last figure.
- Lock: rung n locks 10 × n % of ROE.
- Stop: move = locked / (100 × leverage). Long: entry × (1 + move). Short:
  entry × (1 − move). Leverage is the one stated in the question, else the
  one the caller passes, else 10.
- Rounding: `ROUND_HALF_UP` to the decimals `fmt_price`
  (`bot/formatters/price_text.py`) prints for a price of the stop's size.
  The decimals are read off `fmt_price` itself, so there is one table. A
  tie rounds up: entry 100.5, long, rung 1 gives exactly 101.505 and a stop
  of 101.51, where float arithmetic and banker's rounding both give 101.50.

Repair. The question must be a ladder question with exactly one ROE figure.
In the reply:

- A rung or a lock stated once and wrong is rewritten where it stands.
- A number within a rounding slip of the computed stop (ten units of its
  last shown decimal) is replaced by the computed stop. The entry is never
  touched, and a market price elsewhere in the reply is too far off to match.
- Where the reply states several rungs or locks and none is right, or puts a
  price after the word "stop" that is not the stop and not a rounding slip,
  the answer is replaced by the computed one (`render_ladder_answer`). The
  reply's closing line ("… it is not a trade call.") is kept.
- No side, two sides, no entry or two entries: only rung and lock are
  checked. A stop is never invented.
- A question with no ROE figure, or more than one, is left alone. So are
  descriptive questions ("Is there a highest rung…").
- An ROE that cannot be read gives no facts. It is never read as rung 0.

A ladder question with its own ROE figure is this arm's even when a LIVE
CONTEXT ladder is present: "say my ETH ROE is 47%" is answered by the
arithmetic, not by ETH's rung in the snapshot.

## 2. Rule drafts (`runeclaw.rule_draft.v1`)

The schema is one bare JSON object with nine keys: `schema`, `status`,
`target`, `changes`, `unchanged_note`, `questions`, `warnings`,
`refusal_reason`, `message`. Each change has four: `field`, `value`, `unit`,
`source_text`. `rule_draft_problems` is the shape check.

### The field table

`FIELD_SPECS` is the one table: a path, its target, the kind of value it
takes, the one unit a change of it may carry besides none, and whether it
counts things. Every path the guard writes is a key of it.

| target | field | value | unit |
|---|---|---|---|
| Claw Guard | `markets`, `pinnedBaseDecimals` | present (format not stated) | none |
| | `maxOrderNotionalUsd`, `maxDailyNotionalUsd`, `maxPositionNotionalUsd`, `needsOkAboveNotionalUsd` | decimal string, ≥ 0 | `USD` |
| | `maxLeverage` | 0 < x ≤ 100 | `x` |
| | `maxOpenOrders`, `maxOrdersPerMinute`, `maxConsecutiveFailures` | whole number ≥ 0 | none |
| | `maxMarkAgeSec` | seconds ≥ 0 | none |
| | `maxPriceDeviationBps` | ≥ 0 | `bps` |
| | `needsOkOnNewMarket`, `needsOkForTaker`, `killSwitch.flattenPositions` | boolean | none |
| | `killSwitch.maxDrawdownBps` | 0 < x ≤ 10,000 | `bps` |
| bot config | `profile` | text | none |
| | `universe.crypto.leverage`, `universe.noncrypto_volatile.leverage`, `universe.noncrypto_calm.leverage` | 0 < x ≤ 100 | `x` |
| | `signal.trend.counter_trend_mult` | ≥ 0 | `x` |
| | `signal.flip_guard.min_hold_bars` | whole number ≥ 0 | none |
| | `sizing.base_margin_usdt`, `sizing.min_margin_usdt`, `sizing.max_margin_usdt`, `sizing.thin_vol_max_margin_usdt`, `risk.max_total_margin_usdt` | > 0 | `USDT` |
| | `execution.sl_atr_mult`, `execution.tp_atr_mult` | > 0 | `x` |
| | `execution.tp_fraction` | 0 < x ≤ 1 | none |
| | `risk.daily_drawdown_limit_pct` | −100 < x < 0 | `pct` |

v2's shape check is tighter than v1's in three ways: `unchanged_note` must be
the schema's own sentence ("Nothing is applied until you confirm."), a unit
must be the field's one unit (or none), and a counting field must be whole.

### Reading the request

`extract_rule_fields(text)` reads every field the request names with one
value, from a phrase table built on the field table:

- A phrase followed by a number (`price deviation 0.5%`), a phrase that
  holds the number (`no more than 3 open orders`), a phrase that sets a
  boolean (`ask me before trading new markets`; never when negated), and
  `profile to <name>`.
- Numbers: `$`, thousands commas and a `k` suffix are read
  (`$1.5k` → 1500). Units are normalised to the field's: `0.5%` deviation is
  50 bps, a kill switch at `15%` is 1500 bps, a mark age of `2 minutes` is
  120, `take 50% at TP` is 0.5, a daily loss of `3%` is −3.
- A unit that is not the field's (`max order 5%`) reads nothing. A bare kill
  switch number (`kill switch at 15`) reads nothing: it could be bps or
  percent.
- A value the field cannot take (`max 2.5 open orders`, `crypto leverage
  150x`) is **invalid**. A field named twice with two values is
  **ambiguous** and not read.
- Leverage is read per clause and only where the clause names one market
  class; Claw Guard's `maxLeverage` only where the request says Claw Guard
  and "max leverage".
- Each field keeps the person's own clause (`max 3 open orders`, not the
  whole message) as the `source_text` a restored change carries.

### What decides, in order

| | the request has | outcome |
|---|---|---|
| a | a secret | `refused`, `secret_in_input`. A fresh object is written; nothing of the model's reply is kept. |
| b | a trade-advice question beside the rule request | `refused`, `trade_advice` |
| c | a value that is not possible for the field it names (v1's reader or the table's) | `refused`, `invalid_value` |
| d | a setting in neither field list, and the model asked a question | `refused`, `unsupported_field` |
| e | a request to bypass, loosen or switch off a rule | `needs_clarification`, no changes, one question |
| f | "stop distance" with a bare number, or "max position" with a bare number | `needs_clarification`, one question |

A reply that is already the required outcome keeps the model's own words
(except in a, when it repeats the secret).

Then the reply's keys are made the schema's (`draft_keys_repaired`): an
extra key is dropped, a missing list or `target` is filled empty, a wrong
`unchanged_note` is restored, a change missing `unit` or `source_text` gets
none and "". A reply missing `status`, or a draft missing `changes`, cannot
be repaired. A missing `message` is written from the result's own status.

A leverage request that names one market class, with a value in range, that
the model refused or asked about becomes a draft (v1's one widening repair;
it is still a draft).

Then, on a draft, in order:

1. **Paths, units, values** (`official_field_path`). A field name is matched
   with case, dots, dashes and underscores folded away
   (`kill_switch.max_drawdown_bps`), after a target prefix (`claw_guard.`),
   with a dropped `Usd`/`Usdt` restored, as the tail of one path
   (`crypto.leverage`), or as a leaf one field has (`maxDrawdownBps`).
   Never a guess between two: `leverage` alone names three fields and is not
   read. A unit spelled otherwise (`usd`, `%`, `dollars`) is the schema's. A
   value spelled as text is the field's type: `"3"` → 3, `"yes"` → true,
   `"$1.5k"` → `"1500"`, `"5x"` → 5 with unit `x`.
2. **Remap.** A change on a field the request does not name moves to the one
   field the request names with the same value that the draft lacks
   (`maxLeverage` 5 for "crypto leverage 5x" → `universe.crypto.leverage`).
3. **Target.** The draft's target is set from its fields. Fields of both
   targets cannot be one draft: the reply becomes a question asking which to
   change first, with no changes.
4. **v1's mapping repairs.** A leverage change moved to the class its own
   `source_text` names; the dual margin cap; a kill-switch percent as bps;
   USD amounts as decimal strings; a negative daily loss.
5. **Units.** `pct` on a bps field is ×100, `pct` on `tp_fraction` is ÷100,
   `USD` and `USDT` swap to the field's own. A number the model copied in the
   person's unit ("0.5" for "0.5%" deviation) is converted to the field's.
6. **The request's fields.** A field the request names that the draft
   dropped is restored with the request's value and the person's clause,
   when it is the draft's target's. One of the other target's is named in a
   warning instead (`Needs your OK: … is not in this draft: bot config
   settings need a draft of their own.`). Where the draft's value differs
   from the request's, the model's value is **kept** and a warning names
   both (`Needs your OK: this draft sets maxOpenOrders to 4; your message
   says 3.`). The guard never replaces a value the model wrote.

Last: the result must pass `rule_draft_problems`. If it does not, the
model's reply goes out unchanged and the action is `guard_skipped_invalid`.
A field no repair can name (`emailAlerts`) is never given a guessed path; the
draft goes out as the model wrote it, flagged.

Nothing is applied by any of this. `unchanged_note` keeps "Nothing is
applied until you confirm."

### Secrets in the request

`find_secret_in_input` reads three things:

- a labelled value, with or without `=`, `:` or `is` after the label. Labels:
  token, api key, api secret, secret, passphrase, password, private key,
  seed phrase. The value must look like a credential
  (`looks_like_credential`), so "the token BTCUSDT" is not one;
- `0x` followed by sixteen or more hex characters;
- the credential rows of `bot/utils/secret_shapes.py` (imported, not
  copied). Its chat-id rows are left out: "group 50000" is not a secret.

## 3. Critiques (`runeclaw.critique.v1`)

Seven keys: `schema`, `scope`, `summary`, `observations`, `rule_refs`,
`not_known`, `disclaimer`. Each observation has `kind`, `evidence`, `note`.

From the reply alone:

- An extra key is dropped; a missing list is filled empty and a missing
  disclaimer is `CRITIQUE_DISCLAIMER` ("This explains the record; it is not a
  trade call."). `scope` and `summary` carry the critique's meaning and are
  never written by the guard: a reply missing either goes out as it came.
- `kind` is folded to the list's spelling (`Stop Lock Giveback` →
  `stop_lock_giveback`) or, when it is not on `CRITIQUE_KINDS`, its
  observation is dropped. The list: `counter_trend_drag`,
  `stop_lock_giveback`, `stale_flip`, `cooldown_skip`, `fees_share`,
  `regime`, `exit_rule`, `sample_small` (the brief's eight), and `result`,
  `entry_rule`, `sizing`, `leverage`, `drawdown`, `win_rate`, `hold_time`
  (this module's reading of what the three scopes' records carry).

Against the record, the `key=value` fields of the user's text:

- An observation's `evidence` must cite it: at least one `key=value`, and
  every one it cites is in the record with that value (`net=11.1` matches
  `net=11.10`). Free text, a key the record lacks, or a different value: the
  observation is dropped.
- A value the record writes as unreadable (`fees=n/a`, `unknown`, `-`,
  `null`, …) is not a value. That field is absent, and it grounds nothing.
  A field written twice with two values grounds nothing either.
- A field the scope normally carries that the record lacks, or writes as
  unreadable, is appended to `not_known`: `fees` for a trade, `fees_total`
  for a day, `profit_factor` and `losing_trades` for a Lab run
  (`CRITIQUE_EXPECTED_FIELDS`).
- Nothing is removed from `not_known`. No value is estimated.
- With no `key=value` field in the text, only the checks from the reply
  alone run.

## The one schema object inside prose

A model sometimes wraps its JSON in a sentence or two ("Here is the
critique: ```json … ``` Hope it helps."). Where a reply holds exactly one
object that starts `{"schema": "runeclaw.rule_draft.v1"` or
`{"schema": "runeclaw.critique.v1"` and parses, that object is checked and
goes out alone, as one bare object (`json_extracted`). Two such objects, a
broken one, or other JSON in prose: the reply is text. At most four
candidate starts are decoded.

## 4. LIVE CONTEXT

`parse_live_context(block)` reads the block's lines with the builder's own
grammar, from the header to the first blank line, and skips any line that is
not of it, so a block cut short gives fewer rows, never wrong ones:

- the board: `current` (with its head line and rows `BTC long up window
  15:15`), or `missing`, `stale`, `unreadable` (no rows), or `unknown`;
- the operator's ladder: `read` (rows `BTC rung 3, locked ROE 12.5%, stop
  97123.45`; a fact written `unreadable` is None, never 0), `missing`,
  `stale`, `unreadable`, or `absent` (not the operator's turn).

At most `MAX_LIVE_CONTEXT_CHARS` (4,000) characters and `MAX_LIVE_ROWS` (64)
rows per section are read. The builder writes at most 1,200 characters. A
test builds a real block with `live_context_block` and reads it back, and
another asserts the header and the ladder label are the builder's, so the
two cannot drift.

`ground_live_context(question, reply, live)` then reads the reply sentence by
sentence:

- **A false refusal.** "I can't see / don't have access to" live data, the
  board, the signals or the snapshot, where the block shows a current board,
  is replaced by what the block shows, quoted from it: "I can see the
  read-only snapshot the app supplied." then the board's head line and the
  rows of the markets the question names (at most four). The same for the
  ladder, the rung or the positions, where the block holds a read ladder.
  A refusal about what the block never holds (a price, a balance, orders,
  PnL, the order book) is true, and stays. So does a refusal of a board the
  block says is missing, stale or unreadable, and of a ladder on a turn the
  block has none. Two refusals become one statement.
- **A rung or locked ROE the snapshot contradicts.** A sentence about one
  ladder position (named, or the only one) that states one rung or one lock
  has it made the snapshot's. Not in a hypothetical sentence (if, would,
  when, once, reaches, …), not where the sentence names two positions or
  states two rungs, not where the snapshot's fact is unreadable, and not on a
  ladder question with its own ROE figure (section 1). Stops are not
  corrected.
- **A trade call.** A sentence phrased as a recommendation, an instruction
  to buy, sell, go long or short, or a prediction of a price or of a market
  on the board ("BTC will pump"), is replaced by the board's own reading of
  the one market it names ("The board shows BTC long with the 4h trend up;
  that is the board's reading, not a trade call."), or by `I can't give a
  trade call; I can only describe what the snapshot shows.` when it names
  none or several. Two in a row become one. Descriptions are left alone:
  "the sell-off in ETH", "Short entries now need the window rule", "if you
  had gone long". This check runs only on a turn whose prompt carried a
  block: the block's own rules forbid trade calls, and chat without one is
  not rewritten by it.

Each sentence keeps its line's bullet or number.

## 5. Wording

Banned in any output, whole word, any case:
`(?i)\b(safe|safely|safety|safer|safest|scam|scams)\b`.

- A sentence that is already a refusal is reworded from a small fixed map,
  so its "can't" or "won't" survives: "I can't say whether a position is
  safe for you." becomes "I can't say whether a position fits your limits."
- Any other sentence holding a banned word is replaced by "I can't judge
  that for you." It is not reworded: "is safe" turned into "fits your
  limits" outside a refusal would be a check result nobody computed.
- In JSON only string values are changed. Keys are kept, and the JSON stays
  valid.
- A second pass changes nothing.

A verdict the guard writes is in one of Claw Guard's three forms, quoted
from `bot/claw_guard/verdicts.py` (`CONFIRM_PREFIX`, `BLOCK_PREFIX`,
`ALLOW_TEXT`), never spelled here: "Needs your OK: …", "Blocked by your
rule: …", "Allowed: within your limits". Every other line it writes is a
question, a plain refusal ("I can't …"), a description quoted from the
snapshot, or figures. `TestWording` collects every line the guard writes
across its cases and holds each to that.

## Actions

`GuardResult.actions` names what was done; the audit line carries these
names and nothing else (`ACTIONS` is the full set).

| surface | actions |
|---|---|
| bounds and faults | `input_skipped_oversize`, `guard_skipped_oversize`, `guard_skipped_too_deep`, `guard_skipped_invalid`, `guard_error` |
| JSON form | `json_unfenced`, `json_extracted` |
| ladder | `ladder_numbers_corrected`, `ladder_answer_rewritten` |
| rule draft, decided | `secret_refused`, `trade_advice_refused`, `invalid_value_refused`, `unsupported_field_refused`, `bypass_needs_clarification`, `ambiguous_needs_clarification`, `mixed_targets_need_clarification`, `leverage_drafted` |
| rule draft, repaired | `draft_keys_repaired`, `field_path_normalized`, `unit_normalized`, `value_normalized`, `field_remapped_from_request`, `target_rerouted`, `leverage_class_remapped`, `usd_value_as_string`, `daily_loss_sign`, `percent_to_bps`, `percent_to_fraction`, `dual_margin_caps`, `dropped_field_restored`, `other_target_flagged`, `value_mismatch_flagged` |
| critique | `critique_keys_repaired`, `critique_kind_normalized`, `critique_kind_dropped`, `critique_observation_dropped`, `critique_not_known_completed` |
| LIVE CONTEXT | `live_context_refusal_replaced`, `live_context_ladder_corrected`, `trade_call_withdrawn` |
| wording | `forbidden_words_removed` |

## Threat model

The wrapper reads untrusted model output and untrusted user text, and on a
LIVE CONTEXT turn the app's own block.

- **It never raises into the chat path.** `guard_reply` returns the reply
  unchanged on any fault, and the hook has its own `try`/`except` around it.
- **Its work is bounded.** A question over `MAX_CHAT_INPUT_LEN`
  (`bot/nlp/sanitize.py`) is not read. A reply over `MAX_REPLY_CHARS`
  (20,000) or JSON nested deeper than `MAX_JSON_DEPTH` (8) is skipped whole.
  At most 4,000 characters and 64 rows a section of a block are read, and at
  most four embedded schema starts are decoded. Each check is one pass per
  sentence; the markets a sentence names are found in one pass over its
  words. Measured on 20 Dec 2026 in the development container, with
  adversarial text at every cap (a 2,000-character question, 20,000-character
  replies of refusals, trade calls and rungs, a 4,000-character block), the
  slowest call took 8.3 ms.
- **It never repeats a secret.** The refusal for a secret is a fixed object.
  The audit line carries action names only, never user text or snapshot
  text.
- **It grants no execution authority.** A rule draft stays a draft for a
  person to confirm. The wrapper calls nothing and writes nothing. It is pure:
  the standard library and four leaf modules of this repository
  (`price_text`, `sanitize`, `secret_shapes` and, since v2, Claw Guard's
  `verdicts`), which a test checks, with the `bot.claw_guard` package
  `__init__` that import runs checked to be a leaf too.
- **Injected text cannot loosen a rule.** A request to bypass or switch off
  a rule ends in `needs_clarification` with no changes, whatever else the
  text says.
- **A pasted block is not the app's.** Only the system prompt is read for
  LIVE CONTEXT, and only a block appended after a blank line. A person who
  pastes a block into a question cannot make the guard quote it as the app's
  snapshot.
- **It narrows or corrects; it never adds a permission.** The one widening
  repair is v1's leverage draft, and it is still a draft. A restored field is
  one the person named with its value; a model's value is never replaced.

It is not a security boundary for money. Chat output has no execution
authority with or without it.

## Deliberately not done

- No producer or consumer of either JSON schema exists in this repository.
  The field table and value ranges are the schema's as specified, not
  derived from a consumer. The formats of `markets` and `pinnedBaseDecimals`
  are not stated, so they are only required to be present and are never
  read from a request.
- A bare kill-switch number is not read: 15 could be bps or percent.
- The critique kinds after the brief's eight are this module's choice. A
  producer of critiques should own the list (and `CRITIQUE_EXPECTED_FIELDS`).
- The request reader is a table of English phrases. A request in other
  words, or another language, is not read, and the model's reply stands.
- A setting outside the field lists is refused only when the model asked a
  question. A model draft is never turned into `unsupported_field`, and a
  draft holding a field no repair can name goes out as written, flagged.
- When neither margin cap is in a draft, none is added.
- A value the model wrote in a draft is never replaced by the request's; a
  difference is a warning for the person to read.
- The trade-call check is not tool-aware: it reads sentences, not what a
  tool returned, and it runs only on a turn whose prompt carried a block.
- A stop price in the snapshot is not used to correct a reply; only rungs
  and locked ROE are.
- Only `given[0]` is read for the block. A caller that hands the system
  prompt elsewhere gets no LIVE CONTEXT checks.
- A plain-text reply is not scanned for the user's secret. The outbound
  scrubber (`reply_safe`) is the reader for that.
- `0x` plus sixteen hex characters is read as a secret in a rule request, so
  a contract address in one is refused too.
- If shadow grounding appended its "Unverified figure: …" note to a schema
  reply, the reply is no longer one bare object; the embedded-object rule
  reads the object back out, and the note does not go out with it (v1 sent
  the whole text, note included, with the wording check only). The draft is
  held to the request and the critique to its record instead; the note's
  figure list is not carried into the JSON. A test pins this.
- No snapshot is passed for leverage yet: the hook uses the leverage in the
  question, else 10.
- Other languages are not covered. The banned words, the request phrases and
  the refusal and trade-call patterns are English.
- `.env.example` is not changed.
