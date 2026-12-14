# Fonts the bot's image cards draw with

`Inter-Regular.otf`, `Inter-Medium.otf`, `Inter-SemiBold.otf`, `Inter-Bold.otf`:
Inter 4, © 2016–2023 The Inter Project Authors (https://github.com/rsms/inter),
SIL Open Font License 1.1 (`LICENSE.OFL.txt`). Vendored so a card looks the
same on every box the bot runs on; the card renderer falls back to DejaVu Sans
when a file here cannot be opened, and to a CJK face for translated labels.

## The pattern signal card (`bot/formatters/pattern_card.py`)

Three more families, for the chart-pattern card only, each under the SIL Open
Font License 1.1 with its own licence text beside it. Each file is the
unmodified binary from the `google/fonts` repository (`main`, fetched
13 Dec 2026): no subsetting, no conversion, no rename of the font itself.
Orbitron carries the Reserved Font Name "Orbitron", which is one reason the
file is shipped exactly as published. The same files are served to the
website from `app/public/fonts/patterns/` so both surfaces draw the same glyphs
(`tests/test_pattern_card_parity.py` checks they are byte-identical).

| file | family, version | upstream path | licence | sha256 |
|---|---|---|---|---|
| `Orbitron-VariableFont_wght.ttf` | Orbitron 2.001, wght 400–900 | `ofl/orbitron/Orbitron[wght].ttf` | `OFL-Orbitron.txt` | `f42db2dd16e642258e35782916eceb1dcdbea06fb958d77ad71dc5963587e8fd` |
| `ChakraPetch-Regular.ttf` | Chakra Petch 1.000 | `ofl/chakrapetch/ChakraPetch-Regular.ttf` | `OFL-ChakraPetch.txt` | `98fcd638baa5c81ff0316b7538ce330ee3b23b1302726de3526d5933a8ecf986` |
| `ChakraPetch-Medium.ttf` | Chakra Petch 1.000 | `ofl/chakrapetch/ChakraPetch-Medium.ttf` | `OFL-ChakraPetch.txt` | `d480f4f97405fac3600652e2e14fd0b14339031c0af4da11582994878f04d919` |
| `ChakraPetch-SemiBold.ttf` | Chakra Petch 1.000 | `ofl/chakrapetch/ChakraPetch-SemiBold.ttf` | `OFL-ChakraPetch.txt` | `45264de3204ddbd5fb3e14a2402acd5c630d16650ae5fc221d2c52da46a6734b` |
| `JetBrainsMono-VariableFont_wght.ttf` | JetBrains Mono 2.211, wght 100–800 | `ofl/jetbrainsmono/JetBrainsMono[wght].ttf` | `OFL-JetBrainsMono.txt` | `48715a42ec242c21e9f02692891e147d022299a52e48d5e413e1a942193ffeda` |

The licence texts are the `OFL.txt` files from the same upstream folders.
`tests/test_pattern_card_telegram.py` checks that every font file here has its
licence text beside it.

The v2.1 90m strategy card (`bot/formatters/v21_strategy_card.py`, drawn
with `bot/formatters/rc_card_kit.py`) uses the same five files and ships no
copy of its own; the website's 90m view loads them from
`app/public/fonts/patterns/` too.
