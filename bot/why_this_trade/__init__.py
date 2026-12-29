"""The "Why this trade" card: three short explanations beside a signal.

A signal the bot shows was made by a strategy's rules. While
``WHY_THIS_TRADE`` is on, three small prompts each write one plain sentence
about it: a Bull (why the trade may work), a Bear (what could go wrong) and
a Risk desk (the stop, the margin mode, the distance to liquidation, the
funding). The card is sent after the signal, as its own message.

DISPLAY ONLY. Nothing in this package is handed the signal, the order or the
engine. It is handed a dict of text and numbers that
``bot.why_this_trade.facts.signal_facts`` copied out of the signal, and it
returns text. It imports nothing from the order path
(``tests/test_why_this_trade.py`` walks the imports), and its spend is kept
in a ledger of its own, so it cannot use up the budget the analysis reads.

WHAT STOPS A CARD. The flag off, no key, no price for the model, the day's
cap reached, a slow or failed call, a sentence that breaks the copy rules, a
file that will not read: each one means the signal is shown as it always was,
with no card.

The modules:

* ``prompts``  the three fixed prompts and their hashes, the model and its
               endpoint. One file.
* ``facts``    what a prompt is told about a signal: text and numbers copied
               from what the bot already holds at signal time.
* ``client``   the OpenAI-compatible call, with the keys in rotation.
* ``ledger``   the day's spend against its cap, and the card kept per signal.
* ``card``     the copy rules a sentence must pass, and the card's text.
* ``service``  the settings, and the one door: a card for a signal, or None.
"""
