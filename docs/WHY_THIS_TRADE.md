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
| no key in `KIMI_K3_API_KEYS` | no card |
| either price variable unset | no card (see below) |
| the day's cap would be passed | no call, no card |
| the three calls take longer than the timeout | no card |
| the model errors | no card |
| a sentence breaks a copy rule | no card |
| every reply is empty, too long or cut off | no card |
| a state file will not read or will not write | no call, no card |
| a prompt was edited without its hash | no call, no card |

**A reply that is not a sentence costs only that sentence.** The prompt asks
for one sentence of at most 18 words, and a reply is held to 130 characters
and 400 output tokens. A reply that is empty, longer than that, or stopped
by the token limit shows nothing for its role. The card still goes out with
the other sentences, and the role keeps its row with a dash, so a missing
Bear is seen to be missing. A long reply is never trimmed to the part that
fits. A reply that breaks a copy rule is different: that still costs the
whole card.

One signal is asked about once. A card that failed is not tried again, so a
signal costs three calls at most across re-offers, restarts and
`/latest_signal`.

## Settings

| variable | default | what |
|---|---|---|
| `WHY_THIS_TRADE` | off | the switch |
| `KIMI_K3_API_KEYS` | none | comma-separated keys, used in rotation, never logged |
| `WHY_THIS_TRADE_DAILY_CAP_USDT` | 2 | the most one UTC day may cost |
| `WHY_THIS_TRADE_TIMEOUT_SEC` | 8 | seconds for one signal's three calls together |
| `WHY_THIS_TRADE_PRICE_IN_PER_1M_USDT` | none | the model's input price |
| `WHY_THIS_TRADE_PRICE_OUT_PER_1M_USDT` | none | the model's output price |

The model is `kimi-k3` at `https://hackathon.bitgetops.com/v1`, temperature
0. The prompts and their SHA-256 hashes are in
`bot/why_this_trade/prompts.py`.

**The two prices have no default, on purpose.** A cap in USDT can only be
kept against a stated price, and this repository does not know what the
endpoint charges. Until both `WHY_THIS_TRADE_PRICE_IN_PER_1M_USDT` and
`WHY_THIS_TRADE_PRICE_OUT_PER_1M_USDT` are set, no card is written, with the
flag on or off. `0` is a stated price. `/costs` names the variable that is
missing.

The cap is reserved before the calls at the most they can cost (a token is
at least one byte of prompt, plus the output limit) and lowered to the
measured cost when every call reports its tokens. The spend is in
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

The model has not been called while this was built: every test uses a fake
client. Whether `kimi-k3` keeps to one short sentence, and whether 400
output tokens are enough for it, is not known. A first run against the real
endpoint is a supervised step that needs the owner's yes and a stated price.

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
