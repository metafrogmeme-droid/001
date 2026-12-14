# Fonts the bot's image cards draw with

`Inter-Regular.otf`, `Inter-Medium.otf`, `Inter-SemiBold.otf`, `Inter-Bold.otf`:
Inter 4, © 2016–2023 The Inter Project Authors (https://github.com/rsms/inter),
SIL Open Font License 1.1 (`LICENSE.OFL.txt`). Vendored so a card looks the
same on every box the bot runs on; the card renderer falls back to DejaVu Sans
when a file here cannot be opened, and to a CJK face for translated labels.

The RUNECLAW signal card (`bot/formatters/rc_card_kit.py`, first used by the
v2.1 90m card) draws with three more families, vendored unchanged from
Marketing's locked design bundle, each under the SIL Open Font License 1.1
with its own licence text beside it:

| file | family | licence |
|---|---|---|
| `Orbitron-VariableFont_wght.ttf` | Orbitron (variable, weight 400–900), © 2018 The Orbitron Project Authors, Reserved Font Name "Orbitron" | `OFL-Orbitron.txt` |
| `ChakraPetch-Regular.ttf`, `ChakraPetch-Medium.ttf`, `ChakraPetch-SemiBold.ttf` | Chakra Petch, © 2018 The Chakra Petch Project Authors | `OFL-ChakraPetch.txt` |
| `JetBrainsMono-VariableFont_wght.ttf` | JetBrains Mono (variable, weight 100–800), © 2020 The JetBrains Mono Project Authors | `OFL-JetBrainsMono.txt` |

The files are not modified (no subsetting, no conversion), so the Reserved
Font Name terms are met as they stand. A copy of the same files serves the
website's card under `app/public/fonts/`.
