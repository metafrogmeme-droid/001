# Fonts for the pattern signal card (Patterns tab)

Orbitron, Chakra Petch and JetBrains Mono, each under the SIL Open Font
License 1.1 with its licence text beside it (`OFL-*.txt`). These are the
unmodified `google/fonts` binaries the Telegram card draws with; their
upstream paths, versions and sha256 are listed in
`bot/formatters/fonts/README.md`, and `tests/test_pattern_card_parity.py`
checks the two copies are byte-identical. `css/pattern-card.css` loads them,
and so does `v21-90m.css` (the v2.1 90m view) at the same URLs; nothing is
fetched from another host.
