"""Chart-pattern signals (strategy-lab ``chart_ict``, pattern rulebook v3): a
paper-only feed this repository reads and shows.

The detector is not here. It runs in the strategy-lab repository and writes
two JSON files under ``${RUNECLAW_STATE_DIR:-data}/patterns/``; this package
validates them (``feed``), computes the paper scoreboard from the second one
(``scoreboard``), builds the one card model both surfaces draw (``view``) and
keeps the Telegram alert opt-ins (``alerts``).

PAPER ONLY. Nothing in this package places, routes or confirms an order, and
nothing in it can reach a module that does:
``tests/test_pattern_signals_never_reach_the_order_path.py`` walks its import
closure, asks a fresh interpreter, and scans its vocabulary. Behind
``PATTERN_SIGNALS_ENABLED`` (``flag``), off by default.
"""
