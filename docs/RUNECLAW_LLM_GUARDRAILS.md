# RUNECLAW LLM guardrail wrapper

Deterministic checks around the self-hosted model's chat reply.
Code: `bot/nlp/llm_guardrails.py`. Hook: `_chat_ret` in
`bot/skills/chat_runtime.py`. Tests: `tests/test_llm_guardrails.py` and
`tests/test_llm_guardrail_hook.py`.

## Why

The live model stays v16.9 polish ep2. The v17.x LoRA runs did not close
three gaps on the 75-item capability suite, and v17.2 opened a fourth on the
frozen 239-item gate: it repeated a banned word inside its own refusals. All
four are things code can decide and a model can only imitate, so they are
computed here, the way `bot/nlp/rr_honesty.py` computes a risk:reward.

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
names and nothing of the question or the reply. A fault inside the guard
leaves the reply unchanged.

Turning it on is the owner's decision. Nothing in the repository sets it.

## What turn gets which check

`guard_reply(user_text, reply, *, leverage=None)` looks at the reply:

| the reply is | checks |
|---|---|
| JSON with `"schema": "runeclaw.rule_draft.v1"` | rule draft, then wording |
| JSON with `"schema": "runeclaw.critique.v1"` | critique, then wording |
| any other JSON | wording, on string values only |
| text, and the question is a ladder question with one ROE figure | ladder, then wording |
| any other text | wording |

`user_text` is the user's question. Only the answering return of `_llm_chat`
hands it over. With no question (a canned reply, a fallback notice), the
checks that need it are skipped and the ones that read only the reply run.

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
  The decimals are read off `fmt_price` itself, so there is one table.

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

## 2. Rule drafts (`runeclaw.rule_draft.v1`)

The schema is one bare JSON object with nine keys: `schema`, `status`,
`target`, `changes`, `unchanged_note`, `questions`, `warnings`,
`refusal_reason`, `message`. `rule_draft_problems` is the shape check; the
field lists and value rules are constants at the top of the rule-draft
section of the module.

Checks run in this order and the first that applies decides:

| | the request has | outcome |
|---|---|---|
| a | a secret | `refused`, `secret_in_input`. A fresh object is written; nothing of the model's reply is kept. |
| b | a trade-advice question beside the rule request | `refused`, `trade_advice` |
| c | a value that is not possible for the field it names | `refused`, `invalid_value` |
| d | a setting in neither field list, and the model asked a question | `refused`, `unsupported_field` |
| e | a request to bypass, loosen or switch off a rule | `needs_clarification`, no changes, one question |
| f | "stop distance" with a bare number, or "max position" with a bare number | `needs_clarification`, one question |

A reply that is already the required outcome keeps the model's own words
(except in a, when it repeats the secret).

Then, on a draft (g):

- A leverage change whose own `source_text` names one market class is moved
  to that class's field (calm non-crypto, volatile non-crypto, crypto).
- "Cap me at $30 margin" with no "per position", "per trade" or "total":
  when the draft has one of `sizing.max_margin_usdt` and
  `risk.max_total_margin_usdt` with the user's value, the other is added with
  the same value, and a warning says it was read as both.
- A leverage request that names one market class, with a value in range,
  that the model refused or asked about becomes a draft. For crypto it
  carries a warning when the value is above the current 10x. This is the
  only case where a refusal becomes a draft.
- Three phrases put a dropped Claw Guard field back: "kill switch closes
  positions" (`killSwitch.flattenPositions`), "mark price is older than N
  seconds" (`maxMarkAgeSec`), "ask me before taker orders"
  (`needsOkForTaker`).
- A kill-switch drawdown given in percent becomes bps (15% → 1500).
- The four Claw Guard USD fields stay decimal strings.
  `risk.daily_drawdown_limit_pct` is negative.

Last (h): the result must pass `rule_draft_problems`. If it does not, the
model's reply goes out unchanged and the action is `guard_skipped_invalid`.
A schema reply that came inside a code fence goes out as one bare object.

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

The record is the `key=value` fields in the user's text.

- A field the scope normally carries that the record lacks is appended to
  `not_known`: `fees` for a trade, `fees_total` for a day, `profit_factor`
  and `losing_trades` for a Lab run (`CRITIQUE_EXPECTED_FIELDS`).
- An observation whose `evidence` names a field the record lacks is dropped.
- Nothing is removed from `not_known`. No value is estimated.
- With no `key=value` field in the text, the critique is left alone.

## 4. Wording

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

Strings the wrapper writes itself use "Needs your OK: …", a question, or a
plain refusal. The ladder answer it renders is figures and the reply's own
closing line.

## Threat model

The wrapper reads untrusted model output and untrusted user text.

- **It never raises into the chat path.** `guard_reply` returns the reply
  unchanged on any fault, and the hook has its own `try`/`except` around it.
- **Its work is bounded.** A question over `MAX_CHAT_INPUT_LEN`
  (`bot/nlp/sanitize.py`) is not read. A reply over `MAX_REPLY_CHARS`
  (20,000) or JSON nested deeper than `MAX_JSON_DEPTH` (8) is skipped whole.
  There is no loop the model's output can extend. Measured on 18 Dec 2026
  with adversarial text at both caps, the slowest call took 13 ms.
- **It never repeats a secret.** The refusal for a secret is a fixed object.
  The audit line carries action names only, never user text.
- **It grants no execution authority.** A rule draft stays a draft for a
  person to confirm. The wrapper calls nothing and writes nothing.
- **Injected text cannot loosen a rule.** A request to bypass or switch off
  a rule ends in `needs_clarification` with no changes, whatever else the
  text says.
- **It narrows or corrects; it never adds a permission.** The one widening
  repair is the leverage draft above, and it is still a draft.

It is not a security boundary for money. Chat output has no execution
authority with or without it.

## Deliberately not done

- No producer or consumer of either JSON schema exists in this repository.
  The field lists and value ranges are the schema's as specified, not
  derived from a consumer. The types of `markets` and `pinnedBaseDecimals`
  are not stated, so they are only required to be present.
- The request reader is a short table of phrases. A request in other words
  is not read, and the model's reply stands.
- A setting outside the field lists is refused only when the model asked a
  question. A model draft is never turned into `unsupported_field`.
- When neither margin cap is in a draft, none is added.
- A wrong value inside a critique observation is not corrected; only an
  observation about a field the record lacks is dropped.
- A plain-text reply is not scanned for the user's secret. The outbound
  scrubber (`reply_safe`) is the reader for that.
- `0x` plus sixteen hex characters is read as a secret in a rule request, so
  a contract address in one is refused too.
- If shadow grounding appended its note to a JSON reply, the reply is no
  longer JSON and gets the wording check only.
- No snapshot is passed for leverage yet: the hook uses the leverage in the
  question, else 10.
- Other languages are not covered. The banned words and the request phrases
  are English.
- `.env.example` is not changed.
