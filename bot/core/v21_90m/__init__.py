"""The v2.1 strategy on 90m bars, as a read-only view beside the 4h board.

The live v2.1 bot moved its crypto signal from 4h bars to 90m bars with a
chop gate on 13 Dec 2026 (08:27 CET). This package reads public candles and
returns what that strategy's signal says, pair by pair: a side, the 4h trend
and its multiplier, the chop gate, and whether a flip is still inside its
entry window. It never says what an account did with the signal: no size, no
leverage, no position, no price.

It is a port of the live signal checker (``rcbot_check.py``, mode
``90m_ib``), held to that checker's own answers by
``tests/test_v21_90m_parity.py``. It reuses the pure primitives of
``bot.core.v21`` (candles, buckets, Wilder ATR, the UT Bot trail, the EMA) and
adds the parts where the 90m recipe differs. It does not change the 4h
package or its snapshot, which the admin live desk prices from.

Nothing here builds an order, holds a key or imports the order path;
``tests/test_v21_90m_places_nothing.py`` holds it to that.
"""
