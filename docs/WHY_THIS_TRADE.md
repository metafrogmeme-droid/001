# The "Why this trade" card

After a signal a strategy made, the Telegram bot can send a second message
that explains it in three sentences: a **Bull** (why the trade may work), a
**Bear** (what could go wrong) and a **Risk desk** (stop, margin mode,
leverage, distance to liquidation, funding). Each sentence is written by one
call to a language model with a fixed prompt. The card is off by default
(`WHY_THIS_TRADE`).

The three-role layout is an idea from the TradingAgents paper (Xiao et al.,
arXiv:2412.20138; repository TauricResearch/TradingAgents, Apache-2.0). No
code and no prompt text from that project is used here. In that paper the
agents decide a trade. Here they decide nothing: they describe a signal the
strategy's rules already made.

## It is display only

The card cannot open, skip, size or change a trade, order, stop or target.

- `bot/why_this_trade/` imports nothing from the engine, the executor or the
  risk gate. A test walks its imports.
- The sender (`bot/skills/why_card.py`) runs after the signal's own messages
  have gone, is never awaited, and hands its task a dict of text and numbers
  copied out of the signal: not the signal object and not the engine.
- A call site hands over the handler and a function that returns the
  language. Both are read inside the sender's own guard, so nothing the card
  needs can raise into the code that sent the signal.
- A test shows one signal through the bot with the card on and with it off,
  confirms it on the real engine, and compares the signal, its public row and
  the order the engine opened, byte for byte.
- The card carries no button.

## What stops a card

Any of these means the signal is shown without a card. None of them delays
or changes the signal.

| what | result |
|---|---|
| `WHY_THIS_TRADE` unset or off | nothing runs for a signal and no file is written |
| `WHY_THIS_TRADE_PROVIDER` is not `kimi` or `anthropic` | no call, no card |
| the chosen provider has no key in its own variable | no card |
| either price variable unset | no card (see below) |
| the day's cap would be passed | no call, no card |
| the three calls take longer than the timeout | no card |
| a call fails | no card; the other provider is not tried |
| a sentence breaks a copy rule | no card |
| no reply is one finished sentence | no card |
| a state file will not read or will not write | no call, no card |
| a prompt was edited without its hash | no call, no card |

**A reply that is not one sentence costs only that sentence.** A reply is
kept only when it is exactly one sentence of at most 18 words and 130
characters that ends with its full stop. The prompt asks for 14 words, so a
model that runs a little over still fits. Each of these shows nothing for
its role:

| reply | recorded as |
|---|---|
| no text | `empty` |
| stopped by the 400-token limit (`finish_reason` `length`, `stop_reason` `max_tokens`) | `cut_off` |
| more than 130 characters | `length` |
| does not end with a full stop, `!` or `?` | `unfinished` |
| more than one sentence | `sentences` |
| more than 18 words | `words` |

The card still goes out with the other sentences, and the role keeps its
row with a dash, so a missing Bear is seen to be missing. A long reply is
never trimmed to the part that fits. A reply that breaks a copy rule is
different: that still costs the whole card.

One signal is asked about once. A card that failed is not tried again, so a
signal costs three calls at most across re-offers, restarts and
`/latest_signal`.

## Settings

| variable | default | what |
|---|---|---|
| `WHY_THIS_TRADE` | off | the switch |
| `KIMI_K3_API_KEYS` | none | comma-separated keys, used in rotation, never logged |
| `WHY_THIS_TRADE_PROVIDER` | `kimi` | `kimi` or `anthropic` |
| `WHY_THIS_TRADE_ANTHROPIC_API_KEY` | none | the Anthropic provider's own key, never logged |
| `WHY_THIS_TRADE_ANTHROPIC_MODEL` | `claude-haiku-5-5` | the Anthropic model |
| `WHY_THIS_TRADE_DAILY_CAP_USDT` | 2 | the most one UTC day may cost |
| `WHY_THIS_TRADE_TIMEOUT_SEC` | 8 | seconds for one signal's three calls together |
| `WHY_THIS_TRADE_PRICE_IN_PER_1M_USDT` | none | the model's input price |
| `WHY_THIS_TRADE_PRICE_OUT_PER_1M_USDT` | none | the model's output price |

The default provider is `kimi-k3` at `https://hackathon.bitgetops.com/v1`,
temperature 0. The prompts and their SHA-256 hashes are in
`bot/why_this_trade/prompts.py`, and both providers get the same prompts.

### The Anthropic provider

`WHY_THIS_TRADE_PROVIDER=anthropic` sends the same three prompts to the
Anthropic Messages API instead.

- **Its own key.** `WHY_THIS_TRADE_ANTHROPIC_API_KEY`, not
  `ANTHROPIC_API_KEY`, so the card never spends the key the analysis runs
  on. Neither provider borrows the other's key.
- **No failover.** The setting picks one provider. When it fails, the signal
  has no card and the other provider is not tried. Setting the Anthropic key
  does not switch to it: with both keys present the provider is still Kimi.
- **Thinking is off** (`thinking: {"type": "disabled"}`), so the 400 output
  tokens are the sentence's. `claude-haiku-5-5` accepts that. A model that
  cannot switch thinking off (Claude Opus 5.5 and 5.6, Claude Sonnet 5.5 and
  5.6, Claude Fable) answers HTTP 400, which is no card and one log line.
- **Temperature.** `0` is sent to Claude 4.6 and earlier. Opus 4.7 and
  later and every model numbered 5 refuse a temperature, so none is sent.
- **The prices are yours to change.** There is one pair of price variables.
  They must be the chosen provider's, in USDT. `/costs` shows the provider
  and model the card is set to.

### When a call fails

One line is logged per signal, naming the provider, the model, and for each
failed call its exception class and HTTP status, for example
`bull: PermissionDeniedError, HTTP 403`. A key, a header or the provider's
own message is never logged.

**The two prices have no default, on purpose.** A cap in USDT can only be
kept against a stated price, and this repository does not know what the
endpoint charges. Until both `WHY_THIS_TRADE_PRICE_IN_PER_1M_USDT` and
`WHY_THIS_TRADE_PRICE_OUT_PER_1M_USDT` are set, no card is written, with the
flag on or off. `0` is a stated price. `/costs` names the variable that is
missing.

The cap is reserved before the calls at the most they can cost (a token is
at least one byte of prompt, plus the output limit). Afterwards each call
is settled by itself:

| the call | booked at |
|---|---|
| reported its tokens (an empty or refused sentence included) | those tokens |
| was refused before it ran (HTTP 400, 401, 403, 404, 422, 429) | nothing |
| reported no tokens, timed out, or failed any other way | the most it could cost |

The day's figure is only ever lowered. The spend is in
`data/why_this_trade_spend.json`, apart from the analysis budget
(`LLM_DAILY_BUDGET_USD`), so a card cannot use up the budget signals are
made with.

The operator's `/costs` card shows it in a section of its own: the switch,
what was booked today against the cap, and how many signals. It is read
only (looking at it writes nothing and does not start a new day) and none
of it is counted in the dollar figures above it. No ledger on file is said
in words, and a ledger that will not read is an unknown spend, never a zero.

## What the model is told

Only what the bot already holds when the signal is shown: side, strategy and
signal type, timeframe, higher-timeframe trend, the strategy's own reasons,
the inputs it used, and the distances from entry to stop and target as
percentages, reward to risk before and after fees, the ATR the engine kept,
the cached funding rate, the configured margin mode and the venue leverage
standard. Nothing is fetched for a card.

The model is not told the pair or any price level, and the asset's name is
replaced in the strategy's reasons. A figure the bot does not hold is sent
as "not on record". Position size is one of these: it is set by the risk
gate at confirm, per account.

## Copy rules

Each sentence is checked before it is kept (`bot/why_this_trade/card.py`):
no form of "safe", no prediction or promise, no token mention, no advice, no
first person, no markup, and no number that was not in the message the model
was sent. The card ends with fixed text, in the reader's language: the
strategy's rules made the signal, an AI model only explains it, and "Not
financial advice." The three sentences are in English. A card is at most 600
characters as shown, in each of the fourteen languages.

## Where a card is offered

The proactive signal alert, the idea card with its confirm door, `/analyze`,
and `/latest_signal` (which shows a card already kept and writes none). A
hand-typed ticket gets no card: no rule made it.

## Before the first real call

No model is called by the tests or by CI: every test uses a fake client.

A supervised run on 30 December 2026 put the prompts of that day through
Claude Haiku 5.5 (twelve calls, four cards) while every Kimi key answered
HTTP 403. No card came out complete: seven replies were empty and two were
cut off at the 400-token limit with thinking left on, and two more ran over
18 words. What changed because of it: thinking is switched off on the
Anthropic provider, a cut-off reply and a sentence over 18 words are
refused, the prompt asks for 14 words, and an empty reply is booked at the
tokens it used.

Not known yet: whether either model keeps to the tightened prompt. The
changed prompts have not been run against a real model. Another supervised
run needs the owner's yes and a stated price.

## Not in this change

Recorded as possible follow-ups, none of them started:

- **The web signal view**, as a separate draft pull request (see below).
- **Surfaces that get no card today:** v2.1 side flips, the scan card,
  hand-typed tickets, chat-drafted tickets and re-analysed offers.
- **The three sentences in the reader's language.** They are English;
  translating them would add paid calls per language.

## The web view

The website does not share this code path. It keeps signals in its own
database, fed by the bot's sync. The card is kept per signal in
`data/why_this_trade_cards.json`, under the same key the website knows the
signal by, with the model name, the prompt hashes, a hash of the facts and
which roles have no sentence. Showing it on the website is not part of this
change. It is planned as a separate draft pull request, to keep this one
small: the website would need the card carried by the sync, a place in its
database, and an entry in its public allowlist, with no dollar figure on
the public payload.
