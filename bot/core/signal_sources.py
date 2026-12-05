"""Which strategy a signal came from, in the words every surface prints.

Two strategies speak on the same channels: the confluence scan, whose ideas
the engine can queue for a confirm, and v2.1, which is published as signals
only. A card says which one it is, and it says it with these words, so the
label on a Telegram card and the label on a scan reply cannot drift apart.
"""
from __future__ import annotations

#: The confluence scan: `/fullscan`, the engine's NEW SIGNAL cards.
CONFLUENCE_LABEL = "Deep scan (confluence)"
