"""The live v2.1 strategy, as a shared read-only signal module.

One module for the Telegram bot and the website: it reads public candles and
returns a snapshot (a side, prices, a ratio, times) and the cards drawn from
it. It builds no order, holds no key and imports nothing from the order path;
``tests/test_v21_places_nothing.py`` holds it to that.

Ported from ``metafrogmeme-droid/runeclaw-bitget-bot`` at ``93d6c5dd``
(proprietary, same owner): ``src/runeclaw_bitget/indicators.py``,
``strategy.py`` and ``stale_flip.py``, with the two entry rules its engine
applies around them. The numbers are the recipe that runs live (2 Dec 2026),
written once in ``recipe.py``; that repository's README and locked profile
still describe 90-minute bars and a take-profit at 4 ATR.

``tests/test_v21_parity.py`` compares this port with those functions on
frozen public candles.
"""
