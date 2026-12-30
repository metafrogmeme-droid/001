```
 ____  _   _ _   _ _____ ____ _        ___        __
|  _ \| | | | \ | | ____/ ___| |      / \ \      / /
| |_) | | | |  \| |  _|| |   | |     / _ \ \ /\ / /
|  _ <| |_| | |\  | |__| |___| |___ / ___ \ V  V /
|_| \_\\___/|_| \_|_____\____|_____/_/   \_\_/\_/
```

<h3 align="center">AI Trading Command Core | Governed by Discipline.</h3>
<h4 align="center">by Humanoid Traders | for Bitget AI Base Camp</h4>
<h5 align="center">Built for Bitget AI Base Camp · Hackathon S1 — Strategy & Risk category</h5>

<p align="center">
  <a href="https://github.com/metafrogmeme-droid/001/tree/main/docs/gitbook"><img src="https://img.shields.io/badge/Full_Documentation-%E2%86%92_docs%2F_on_GitHub-blue?style=for-the-badge&logo=github&logoColor=white" alt="Full Documentation → docs/ on GitHub"></a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.11+-blue?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/license-BUSL--1.1-blue" alt="License BUSL-1.1">
  <a href="https://github.com/metafrogmeme-droid/001/actions/workflows/ci.yml"><img src="https://github.com/metafrogmeme-droid/001/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <img src="https://img.shields.io/badge/tests-full%20suite%20gated%20in%20CI-brightgreen" alt="Full test suite gated in CI">
  <img src="https://img.shields.io/badge/security%20tests-run%20in%20CI-blueviolet" alt="Security tests run in CI">
  <img src="https://img.shields.io/badge/red%20team-risk%20engine%20%2B%20custody%2C%20run%20in%20CI-critical" alt="Red team: risk engine and custody, run in CI">
  <img src="https://img.shields.io/badge/risk%20gate-fail--closed-red" alt="Fail-closed risk gate">
  <img src="https://img.shields.io/badge/mode-live%20trading-green" alt="Live Trading">
  <img src="https://img.shields.io/badge/exchange-Bitget-blue" alt="Bitget">
  <img src="https://img.shields.io/badge/bot-LIVE%20%40HTRUNECLAW__bot-26a5e4?logo=telegram" alt="Live Telegram Bot">
  <img src="https://img.shields.io/badge/hackathon-AI%20Base%20Camp%20S1-purple" alt="AI Base Camp Hackathon S1">
</p>

<p align="center">
  <a href="https://github.com/metafrogmeme-droid/001">GitHub</a> &middot;
  <a href="https://www.humanoid-traders.com/">Website</a> &middot;
  <a href="https://github.com/metafrogmeme-droid/001/tree/main/docs/gitbook">Documentation</a> &middot;
  <a href="https://t.me/HTRUNECLAW_bot">Live Bot</a> &middot;
  <a href="https://t.me/+VRNgsmkR5pszZTdk">Telegram</a> &middot;
  <a href="https://x.com/RUNECLAW_AI">X / Twitter</a>
</p>

<p align="center">
  <b>Try it live right now &rarr; <a href="https://t.me/HTRUNECLAW_bot">@HTRUNECLAW_bot</a></b>
</p>

<p align="center">
  <b>English</b> &middot; <a href="./README.zh-TW.md">繁體中文</a>
</p>

---

> **DISCLAIMER:** RUNECLAW began as an entry to the Bitget AI Base Camp · Hackathon S1 and is
> early-stage software. It trades live with small positions, and **no independent third-party
> security audit has been performed**. Running it with real funds is **at your own risk**: it has
> not had the stress testing, security review or regulatory review that production trading
> software needs. Strategy cards are backtests on frozen Bitget history and do not predict future
> performance; the live record is net negative to date. Past performance is not indicative of
> future results. This project is not financial advice.

---

## Verify it yourself

Every number this repository publishes can be re-derived without trusting us:

```bash
python3 scripts/verify_evidence.py            # offline: datasets, scorecards, pre-registered studies
python3 scripts/verify_evidence.py --online   # plus the published daily root and the newest sealed call
```

It recomputes each frozen dataset's hashes from its candle files, checks every strategy card against its
dataset's manifest and the commit it was recorded at, and recomputes each study's sealed pre-registration.
It prints **MATCH**, **MISMATCH** (exit 1) or **CANNOT CHECK** (exit 3: a check that did not run is not a pass).
Each trading call is sealed with SHA-256 the moment it is published, before its outcome exists; the
payload format, the field order and the steps to check one call by hand are on
[/provable](https://www.humanoid-traders.com/provable), and each day's seals roll up into the Merkle root at
[/api/roots](https://www.humanoid-traders.com/api/roots), whose construction the response states.

**The live record, read 17 October 2026:** 249 strategy exits, win rate 37%, profit factor 0.61; the mean
result per trade is negative with its 95% interval below zero. 226 of the 249 were on markets no frozen
benchmark covers (the TradFi legs ran at a profit factor of 0.03 to 0.22), so live orders are now limited to
the measured universe (`LIVE_UNIVERSE`, `bot/risk/live_universe.py`). Under live's own fill and exit model
the six-fold walk-forward on the frozen data reads profit factor 0.85 over 263 positions
([`docs/FROZEN_BENCHMARK.md`](docs/FROZEN_BENCHMARK.md)): no edge measurable either way.

**Pattern signals are paper only and off by default** (`PATTERN_SIGNALS_ENABLED`). Chart patterns from the
strategy lab are shown as paper cards by `/chartpatterns` and the website's Patterns tab; the lab's test #77
found no pattern that beat random entries after fees. The feed's contract is
[`docs/patterns-feed.md`](docs/patterns-feed.md).

<!-- studies:start — generated by `python3 scripts/verify_evidence.py --readme` from benchmark/studies.json; tests/test_the_evidence_re_derives.py fails when they differ -->

**4 pre-registered studies, 14 tests, 2 passes.** Each question, its data, costs, windows and pass rule were written and sealed (SHA-256 and time recorded beside the file) before the result was computed; a failure is reported as a failure, with its numbers.

| study | sealed (UTC) | tests | passes | outcome | pre-registration |
|---|---|---|---|---|---|
| Five slow daily rules on Bitget USDT-M perps, 2021-06 → 2026-10 | 2026-10-17 05:34:49 | 5 | 0 | none of the five passes; H1a trend long/short came nearest at development 0.66 / holdout 0.24 | [`4e4011e27ec4…`](docs/research/prereg/bitget_slow_rules/PREREGISTRATION.md) |
| Three funding-rate rules on Bitget USDT-M perps, 2023-10 → 2026-10 | 2026-10-17 06:38:33 | 3 | 0 | none passes. Carry's funding leg is real (+4–10%/yr received every year), but weekly rebalancing costs about 5.3%/yr and the unhedged price leg decides the result; crowded funding kept going rather than reversing; the funding filter removed the trend rule's best days | [`75a1aaeb3ddc…`](docs/research/prereg/funding_rules/PREREGISTRATION.md) |
| The same five rules on Kraken's spot history, 2014 → 2026 | 2026-10-17 07:36:30 | 5 | 1 | H1b trend long-only passes every criterion (development 2.12, holdout 0.63, up in 8 of 13 years, bootstrap [1.05, 2.15], drawdown 10.1% against BTC's 76.7%); the other four fail on the holdout Sharpe | [`b54e4e859357…`](docs/research/prereg/kraken_spot_history/PREREGISTRATION.md) |
| The long-only trend sleeve re-costed with real perpetual funding, 2021-01 → 2026-06 | 2026-10-17 15:01:29 | 1 | 1 | passes on the pre-registered window (Sharpe 0.88, funding 14.5% of gross profit as read and 18.9% with the gaps filled, drawdown 12.0% against BTC's 76.7%); on the stricter 2021-06 → 2026-06 window the same runs read 0.54 and 0.49 | [`93450568c5a6…`](docs/research/prereg/funding_recost/PREREGISTRATION.md) |

<!-- studies:end -->

Every incident behind these numbers, and every fix, is in the engineering log
([`docs/lessons/INDEX.md`](docs/lessons/INDEX.md)).

---

## $RCLAW token

<!-- rclaw-record:start — every address, link and figure below is the token record's as the website publishes it (app/content/rclaw.mainnet.json, written from token/config/rclaw.mainnet.json), and tests/test_the_readme_states_the_token_record.py fails when they differ -->

The one official $RCLAW mint, on Solana: **`rupKpYsgk6em6xx4V9E4oGN9Bvo9FQWQd71qBK2CaNe`** ([Solscan](https://solscan.io/token/rupKpYsgk6em6xx4V9E4oGN9Bvo9FQWQd71qBK2CaNe)). Fixed supply of 1,000,000,000 (9 decimals); mint and freeze authority revoked. Any other address using the name is not ours.

**Locked allocations** (Smithii Token Vesting: no instruction to cancel or edit a lock; only the creating wallet can claim, on or after each date):

| Allocation | RCLAW | Unlocks (14:00 UTC) | Lock account | |
|---|---|---|---|---|
| Community & ecosystem | 250,000,000 | 2026-10-29 5% · 2027-07-29 20% · 2028-04-29 25% · 2029-01-29 25% · 2029-10-29 25% | [`2hJYD7Gjafs88vDnXG1MTgfCyf46CwhoAhTMd7YZnKcj`](https://solscan.io/account/2hJYD7Gjafs88vDnXG1MTgfCyf46CwhoAhTMd7YZnKcj) | [certificate](https://tools.smithii.io/vesting/solana/rclaw-community) |
| Team & contributors | 150,000,000 | 2028-04-29 25% · 2028-10-29 25% · 2029-04-29 25% · 2029-10-29 25% | [`2iXmFjKuVe25XMPMUAkrQCBDDRrx9Qk319SFTJ7Hucuz`](https://solscan.io/account/2iXmFjKuVe25XMPMUAkrQCBDDRrx9Qk319SFTJ7Hucuz) | [certificate](https://tools.smithii.io/vesting/solana/rclaw-team) |
| Advisors | 20,000,000 | 2027-10-29 33% · 2028-04-29 33% · 2028-10-29 34% | [`BkH2rAhRW8bx4qha8tkdDT9MiCfvu34vkQbdN616gPU8`](https://solscan.io/account/BkH2rAhRW8bx4qha8tkdDT9MiCfvu34vkQbdN616gPU8) | [certificate](https://tools.smithii.io/vesting/solana/rclaw-advisors) |

**Treasury multisig** (Squads v4; that program cannot be upgraded): the vault [`G3sr3bF9RTYa8AcZVb65M78fEEPzN9YCirNyGygFCC76`](https://solscan.io/account/G3sr3bF9RTYa8AcZVb65M78fEEPzN9YCirNyGygFCC76) holds 309,997,299 RCLAW (read 2026-10-14): Treasury / DAO 200,000,000 · Partnerships & market makers 80,000,000 · Reserve / insurance fund 29,997,299. Moving tokens out, or changing these rules, needs 2 of 3 members and then a 48-hour time lock. Multisig account [`3epS2jErLKXbxJXKnsn4ziK7VEMwVi9QcKMEZR9R21mQ`](https://solscan.io/account/3epS2jErLKXbxJXKnsn4ziK7VEMwVi9QcKMEZR9R21mQ). This is custody with a delay, not a lock.

Smithii's Token Vesting program, which holds these locks, was audited by [Halborn](https://www.halborn.com/audits/smithii/vesting-1ae001) (2025). That is an audit of Smithii's code, not of RUNECLAW: Smithii can upgrade the program, and it was last deployed before the audit's final report, so the code running is not shown to be the audited code. The findings Halborn's fixes closed (multi-recipient Merkle vesting splits, zero-amount locks) do not touch these locks. Each address above was read back from the chain (`npm run presale:locks-verify`, `npm run presale:multisig-verify` in `token/`). The live version is at **https://www.humanoid-traders.com/token** and in the bot (`/rclaw`). We never DM first and never ask for a seed phrase.

<!-- rclaw-record:end -->

---

## What is RUNECLAW?

**RUNECLAW** is an AI trading command system built by **Humanoid Traders** for the Bitget AI Base Camp · Hackathon S1. It merges multi-timeframe analysis, confluence scoring, regime detection, order-flow microstructure, and risk-first logic into a disciplined framework -- all controllable through a Telegram bot interface.

The system operates in **simulation-first mode by default**. Every trade idea must pass the full pre-trade risk gate — strict fail-closed rules, a fail-open liquidity guard, and advisory rules that skip when their data is unavailable (`config/risk_manifest.yaml` is the authoritative list) — a pre-trade critique of heuristic concerns, and receive explicit human confirmation before execution unless the operator enables auto-confirm (`AUTO_CONFIRM_LIVE_ENABLED` with `AUTO_CONFIRM_THRESHOLD`) — the live flag off in the code and in the shipped `.env.example`, the threshold `0.85` in the code and `1.0` in the example.

> **Shield risk engine available as MCP server -- any GetClaw agent can call it.** See `bot/mcp/server.py`.

**Key philosophy:** The bot suggests. The human decides. The risk engine enforces.
(The operator may delegate the deciding step to auto-confirm — `AUTO_CONFIRM_LIVE_ENABLED` —
which is off in the code and in the shipped `.env.example`.)

### AI Learning System (NEW)
RUNECLAW includes a full **self-improving AI learning system** with 8 integrated modules:
- **Experience Memory** -- every trade decision logged with full market context
- **Reflection Engine** -- post-trade analysis generates lessons and improvement proposals
- **Strategy Evaluator** -- risk-adjusted scoring with S/A/B/C/D tier rankings
- **Pattern Learner** -- detects recurring market patterns across regimes
- **Macro Learner** -- tracks crypto reactions to FOMC/CPI/NFP/PCE events
- **Model Comparer** -- side-by-side rule-based vs LLM accuracy tracking
- **Prompt Optimizer** -- version-tracks prompts with performance scoring
- **Feedback Collector** -- integrates human feedback into learning loop

All proposals pass through a **safety policy** with blocked-action lists, risk-increase keyword detection, and change classification. Patterns may NEVER override the risk engine (enforced via Pydantic validator).

### LLM Token Optimizer (NEW)
A 4-layer optimization pipeline reduces LLM API costs by up to 70%:
- **Semantic Cache** -- TTL-bucketed response cache keyed on market regime, RSI zone, MACD direction
- **Tiered Pipeline** -- Tier 1 (free rules) for clear signals, Tier 2 (mini model) for moderate, Tier 3 (full model) for high-potential
- **Smart Batching** -- combines up to 5 symbols per LLM call
- **Adaptive Frequency** -- skips LLM entirely in quiet/low-ADX markets

### Multi-Provider LLM Support (NEW)
RUNECLAW supports any OpenAI-compatible LLM provider via `LLM_BASE_URL`:
- **Google Gemini 2.5 Flash** -- default provider, zero-cost reasoning with free-tier API key
- **Alibaba Qwen** -- `qwen-max`, `qwen-plus`, `qwen-turbo` via DashScope (Hackathon S1 partner)
- **Groq** -- `llama-3.3-70b-versatile` with fastest inference (free tier)
- **OpenRouter** -- `qwen/qwen3.6-35b-a3b` at $0.15/M tokens (cheapest frontier model)
- **Together AI / Fireworks** -- open-source Qwen models with fast inference
- **Local (vLLM/Ollama)** -- self-hosted for zero API cost

> **Zero-cost setup:** Set `LLM_PROVIDER=gemini` and `LLM_MODEL=gemini-2.5-flash` with a free API key from [Google AI Studio](https://aistudio.google.com/apikey). No credit card required.

### Multi-Timeframe Scan Modes (NEW)
Three dedicated scan commands with rich dashboard-grade output:
- **`/scalp`** -- 5-minute candles, top 3 by volume, tight SL/TP for quick trades
- **`/intraday`** -- 15-minute candles, top 5 movers by price change
- **`/swing`** -- 4-hour candles, wide SL/TP, trend-following setups

Each scan produces 4 sections: **Account Status** (equity, positions, circuit breaker), **Live Tickers** (price, 24h change, volume table), **Regime Assessment** (per-asset narrative with RSI, VWAP, EMA20, support/resistance levels), and **Scan Verdict** (actionable trade ideas with entry/SL/TP/R:R and confidence bars).

### Multi-Asset Universe — Crypto + TradFi Perps (NEW)
Beyond crypto, RUNECLAW scans and trades **non-crypto USDT-M perpetuals on Bitget** — the same risk engine, AI analysis, and human-confirmation flow (subject to `AUTO_CONFIRM_LIVE_ENABLED`) apply to every class. Switch focus instantly with `/mode <universe>` (or `ASSET_UNIVERSE` in `.env`), no restart required:

| `/mode` | Universe | Instruments |
|---------|----------|-------------|
| `all_markets` | Everything | crypto + all TradFi perps below |
| `solana` | Solana ecosystem | 15 SOL-ecosystem tokens (see below) |
| `metals` | Precious + industrial metals | Gold (XAU), Silver (XAG), Platinum (XPT), Palladium (XPD), Copper, PAX Gold |
| `commodities` | Energy | WTI Crude (CL), Brent (BZ), Natural Gas |
| `stocks` | US equity perps | TSLA, AAPL, MSFT, GOOGL, AMZN, META, NVDA, AMD, COIN, MSTR, HOOD, PLTR, ARM, MRVL, INTC |
| `etfs` | Sector / region ETFs | XLK, DFEN, KWEB, SGOV, EWH, INDA |
| `pre_ipo` | Pre-IPO tokens | OpenAI, Anthropic |
| `tradfi` | All non-crypto | metals + commodities + stocks + ETFs + pre-IPO |
| `hybrid` | Mixed | crypto majors + selected TradFi |

**TradFi-aware risk:** metals and energy trade 24/7; US stock/ETF perps respect **DST-aware US market hours** (the engine distinguishes regular vs extended session). Stock positions use tighter SL/TP multipliers and a max-correlated-stock cap (it won't stack 5 tech names at once), and metals carry sector tags (Precious / Industrial) for correlation-aware concentration limits.

### Solana Ecosystem Mode (NEW)
Set `ASSET_UNIVERSE=solana` in `.env` or use `/mode solana` to prioritize 15 Solana ecosystem tokens. All trade on Bitget with full USDT pair support.

**Tokens:** SOL, JUP, JTO, BONK, WIF, PYTH, RAY, ORCA, RENDER, HNT, MOBILE, W, JITO, TENSOR, DRIFT

**Solana-specific risk tweaks:**
- **Meme-coin volatility guard**: BONK and WIF use a tighter 4% ATR threshold (vs 6% default) to prevent entries during extreme volatility spikes
- **Ecosystem correlation group**: Non-meme Solana tokens (JUP, JTO, PYTH, RAY, etc.) are grouped as `SOLANA_ECO` -- the risk engine limits concentrated bets across correlated assets
- **Live mode switching**: `/mode solana` and `/mode all` switch scanner focus without restart

### Advanced Elliott Wave Analysis (NEW)
Multi-degree Elliott Wave with ZigZag detection, wave-position awareness, Fibonacci targets, and MTF alignment. Enabled by default (#236, #237). Features:
- **Multi-degree waves** -- detects impulse (1-5) and corrective (A-B-C) patterns at multiple degrees simultaneously
- **Wave-position aware** -- identifies current wave position for entry timing (e.g., Wave 3 extensions, Wave 5 termination)
- **Fibonacci targets** -- auto-computed extension targets (1.618, 2.618) for active impulse waves
- **ZigZag filtering** -- noise-robust swing detection via configurable threshold

### Advanced VWAP Analysis (NEW)
Session-anchored VWAP with band-reversion and slope-aware voting (#238):
- **Band reversion** -- mean-reversion signals from VWAP ±1σ/±2σ bands
- **Slope-aware votes** -- VWAP slope direction strengthens/weakens directional thesis
- **Anchored VWAP (AVWAP)** -- setup-anchored VWAP from significant swing points
- **Session anchoring** -- VWAP resets at session boundaries for intraday accuracy

### Portfolio Backtester (NEW)
Multi-symbol shared-risk backtests with realistic portfolio constraints (#248):
- **Shared capital** -- multiple symbols compete for the same equity pool
- **Cross-position risk** -- portfolio-level drawdown and exposure limits applied during backtest
- **Breaker reset bars** -- configurable circuit breaker auto-reset prevents long backtests from halting permanently (#245)

### Level-Aware SL/TP (NEW)
Stop-loss and take-profit placement that respects market structure (#251):
- **Support/resistance awareness** -- SL placed beyond the nearest support/resistance level, not at a fixed ATR multiple
- **Swing-level snapping** -- TP snaps to nearest Fibonacci extension or swing target
- **Detector math fixes** -- corrected calculation errors in anomaly detector scoring (#251)

### Ops Hardening (NEW)
Production operations improvements (#240, #241, #246):
- **Reconcile-close lock** -- prevents double-close race conditions during position reconciliation
- **Dead-man's-switch ping** -- periodic health pings to detect silent failures
- **Deep-history Bitget fetch** -- paginate past the per-call candle cap for longer backtests (#244)
- **Proxy env support** -- honors HTTP_PROXY/HTTPS_PROXY in all ccxt Bitget clients (#242)
- **Live hardening defaults** -- stage-1/2 hardening flags enabled by default (#241)
- **External sentiment default** -- Fear & Greed index enabled by default (#247)

### Learning Readiness Automation (NEW)
Automated learning module readiness tracking with chart regime ribbon and trade annotations (#255):
- **Readiness dashboard** -- shows which learners have enough data to activate
- **Chart regime ribbon** -- visual regime overlay on equity curve
- **Trade annotations** -- marks entry/exit points with win/loss coloring on charts
- **OI warm-start** -- open interest data pre-fetched at startup for immediate derivative analysis


Talk to RUNECLAW in plain English instead of memorizing commands:
- **Intent routing**: "how's Bitcoin?" dispatches to `/analyze BTC`, "what's moving?" triggers `/scan`
- **Symbol extraction**: understands tickers (`$ETH`), names (`Solana`), and pairs (`BTC/USDT`)
- **LLM fallback**: when rule-based patterns don't match, optional LLM classification routes to the right skill
- **AI chat**: unmatched messages get a contextual response from the LLM (never invents trades)

### Fourteen-language Interface (NEW)
The entire Telegram interface is **localized in the same fourteen languages as the website** — English, Español, 繁體中文, Português, Français, Deutsch, Nederlands, 日本語, 한국어, Русский, Türkçe, Italiano, हिन्दी and العربية:
- **Per-user language preference** -- each user picks their language with `/lang` (a keyboard, or `/lang fr`, `/lang français`, `/lang french`); a new user's Telegram client language seeds it automatically. The choice is stored per user, so messages, `/help`, the "/" command menu, alerts, and risk explanations all render in the selected language.
- **Full coverage** -- every key exists in every language: English and Traditional Chinese inline in `bot/utils/i18n.py`, the other twelve one file each under `bot/utils/locales/`, and `/help` plus the command menu under `bot/skills/command_catalog_locales/`. `tests/test_i18n_locales.py` pins the bot's language list to the website's, every key in every language, and placeholder/HTML parity with English.
- **Safe fallback** -- any untranslated key falls back to English rather than failing; a language the model can answer in but the dictionary does not carry reads English chrome around a localized answer.

### Proactive Alert Monitor (NEW)
Background coroutine that pushes unsolicited alerts without waiting for commands:
- **Circuit breaker** trips and clears
- **Volume spikes** on scanned assets
- **Black-swan** anomaly detections
- **Engine state changes** (halt, cooldown)
- **New trade signals** pending confirmation

Toggle with `/watch on|off` per chat. Read-only -- the monitor never creates trades or modifies risk.

### Red Team Stress Tester (NEW)
An adversarial engine that attacks the risk engine with 30 scenarios across 11 categories:
flash crashes, liquidity drains, correlated selloffs, stale data injection, confidence manipulation,
R:R gaming, circuit breaker evasion, zero/negative values, direction inversion, max position flooding,
and malformed input. Red-team testing framework included -- CI runs all 30 adversarial scenarios
(`scripts/red_team.py`) to verify risk gate behavior. Includes ATR=0 bad-data test.

### Pre-Trade Critique (heuristic concerns)
Rule-based concerns asked on every confirmed trade before execution (`bot/core/critique.py`):
- Heuristic checks: a confidence score above 90, R:R under 1.5, 4+ open positions on the book, a macro REDUCE state, a stop under 1% from entry
- **HALT** verdict at 4+ concerns blocks execution, a trade a person confirmed included; none of the rules has been backtested, and `scripts/critique_replay.py` measures what the halt would remove on a frozen benchmark
- **WARN** verdict logs concerns but allows trade to proceed
- A critique error proceeds with a warning in paper and refuses the trade in live

### Portfolio Value at Risk (NEW)
Parametric VaR as risk check #21:
- 95% confidence interval using historical per-trade return volatility
- Rejects trades pushing portfolio VaR above 15% of equity (configurable via `MAX_PORTFOLIO_VAR_PCT`)
- Gracefully skips with fewer than 5 closed trades (insufficient history)

### Cryptographic Attestation (NEW)
Ed25519 digital signatures for audit chain non-repudiation:
- Merkle root computed over batch of audit entry hashes
- Signed with Ed25519 private key (generated on first run, stored at `data/attestation_key.bin`)
- Verify any batch against the public key to prove entries were created by this bot instance
- Graceful fallback: if `cryptography` package is missing, SHA-256 hash chain still operates

### Black Swan Detector (NEW)
Statistical anomaly detection that pre-empts the circuit breaker. Monitors 5 anomaly types:
correlation breakdown, volume collapse, price acceleration (flash crash), volatility explosion (ATR spike),
and bid-ask spread widening. Triggers pre-emptive halts BEFORE the circuit breaker's 5% daily loss threshold fires.

### Sentiment Proxy Engine (Price/Volume-Based) (NEW)
Price-derived sentiment proxy as the 11th confluence voter. Combines:
- **Fear & Greed Index** (0-100) from price momentum (40%), volume trend (30%), volatility (30%)
- **Contrarian logic**: extreme fear -> bullish vote [+0.3, +0.6], extreme greed -> bearish vote [-0.6, -0.3]
- **Funding-rate contrarian**: extreme positive funding adds bearish offset, extreme negative adds bullish

### Multi-Agent Swarm (optional, off by default)
An in-process asyncio bus in `bot/core/swarm.py`: bounded per-role priority queues and one worker task each for Scanner, Analyst, Risk, Executor and Sentinel, plus a coordinator that watches heartbeats. The engine starts it in `run()` and stops it in `stop()` only when `SWARM_ENABLED=true` (default off). What it does in the running bot today: it observes every FSM transition through an observer on `_transition` (it holds no second FSM), mirrors a halt both ways, and lets a critical black-swan anomaly halt new entries through the engine's existing `/halt` path. A queue overflow, a missed heartbeat or a worker exception also halts (fail closed). The Risk worker calls `RiskEngine.evaluate`; the Executor worker only enqueues a ticket into the pending book, where a person confirms it through `confirm_trade` (the auto-confirm batch never takes it), and calls no executor. The engine does not yet feed scan signals into the Scanner, so the Scanner, Analyst, Risk and Executor chain runs only for signals handed to the coordinator with stated levels. It is not a production MCP deployment.

### "Why this trade" card (optional, off by default)
After a signal a strategy made, the Telegram bot can send a second message in which a Bull, a Bear and a Risk desk each explain it in one sentence written by a language model (`bot/why_this_trade/`, `WHY_THIS_TRADE`, default off). It is display only: the strategy's rules made the signal, and the card cannot open, skip, size or change a trade, order, stop or target. **The model's price has no built-in default.** No card is written until both `WHY_THIS_TRADE_PRICE_IN_PER_1M_USDT` and `WHY_THIS_TRADE_PRICE_OUT_PER_1M_USDT` are set, because the daily cap is in USDT and cannot be kept against a price nobody stated. Its spend is kept in its own ledger and shown to the operator on its own line of `/costs`. The default provider is `kimi-k3`; `WHY_THIS_TRADE_PROVIDER=anthropic` sends the same prompts to the Anthropic Messages API with the card's own key instead, and a provider that fails is never replaced by the other. Details: [docs/WHY_THIS_TRADE.md](docs/WHY_THIS_TRADE.md).

### Multi-User Live Trading (NEW)
RUNECLAW supports **multiple users trading live on their own Bitget accounts**, each isolated from the others. Default OFF — set `PER_USER_LIVE_ENABLED=true` to enable. Every layer is gated and the operator path is byte-identical until enabled:
- **Own-account execution** -- each user links their own keys via `/connect` (Fernet-encrypted at rest); their confirmed trades execute on **their** account, never the operator's. A user with no linked keys is rejected, never silently routed.
- **Per-user risk isolation** -- each user gets their own circuit breaker, loss streak, daily-loss, and drawdown state; one user's halt never stops anyone else.
- **Own-equity sizing** -- positions are sized against the user's own balance, not the operator's.
- **Per-user margin caps** -- admins cap a user's per-trade margin with `/setcap` (tighten-only, never above the global live cap).
- **Global kill-switch** -- the emergency stop / `/closeall` flattens **every** account (operator + all per-user) and halts all risk engines at once; `/reset` resumes.
- **Per-user observability** -- `/accounts` shows each account's live equity, open positions, exposure, breaker state, governor throttling, and configured caps.
- **Dedicated access allowlist** -- onboard regular live users via `LIVE_TRADER_TELEGRAM_IDS` (grants live-trade permission **without** operator/admin privileges), then `/approve` + `/grant_live`.

> Live enablement, hardening order, and a first-live-user pre-flight checklist are documented in `docs/MULTI_USER_LIVE_SETUP.md`, `docs/LIVE_HARDENING_RUNBOOK.md`, and `docs/FIRST_LIVE_USER_PREFLIGHT.md`.

### Realized-Performance Governor (NEW)
A closed-loop backstop on top of the pre-trade checks (gated `LIVE_PERFORMANCE_GOVERNOR_ENABLED`). It scores the realized win rate and net PnL of recent **closed** trades per account and automatically **reduces** position size when results degrade — or **pauses** trading when an account is both losing often and net-negative. Tighten-only; surfaced in `/accounts`.

---

## Architecture

```
 Telegram Bot        API Bridge (8000)      Bitget Exchange
      |                    |                      |
      v                    v                      v
 +-----------+    +---------------+   +-----------+
 |  Skill    |--->|  RuneClaw     |-->|  Market   |
 |  Registry |    |  Engine       |   |  Scanner  |
 +-----------+    +-------+-------+   +-----------+
                          |                 |
                   +------+------+    OHLCV / Tickers
                   |             |
              +----v----+  +----v-----+
              |   AI    |  |  Risk    |
              | Analyzer|  |  Engine  |
              +---------+  +----+-----+
                   |            |
              Trade Idea   Risk Check
                   |            |
                   v            v
              +----+------------+----+
              | Human Confirmation   |   <-- skipped when auto-confirm is on (AUTO_CONFIRM_LIVE_ENABLED)
              | (Telegram Keyboard)  |
              +----------+-----------+
                         |
                    +----v----+
                    |Portfolio|
                    | Tracker |
                    +---------+
```

**Runtime services:**
- **Telegram Bot** (port 8080 internal) -- command interface, human-in-the-loop confirmation (subject to `AUTO_CONFIRM_LIVE_ENABLED`)
- **API Bridge** (port 8000) -- FastAPI REST API exposing engine endpoints (`/health`, `/scan`, `/portfolio`, `/risk/status`, `/confirm`)
- **Redis** (port 6379 internal, not host-exposed) -- LLM cache, rate limiting, session state
- **Dashboard** (served via API Bridge) -- War Room, Live Signals, portfolio views

**Pipeline:** SCAN --> ANALYZE --> RISK GATE --> HUMAN CONFIRM --> EXECUTE (paper or live; live is gated and human-confirmed, with admin-only auto-execution)

> The HUMAN CONFIRM step is skipped when the operator enables auto-confirm
> (`AUTO_CONFIRM_LIVE_ENABLED` with `AUTO_CONFIRM_THRESHOLD`). The live flag is
> off in the code and in the shipped `.env.example`. The threshold is `0.85`
> in the code and `1.0` in the example.
> `AUTO_CONFIRM_THRESHOLD=1.0`, or `/autoconfirm off`, disables it outright.
> In LIVE mode an order with no human confirm also needs an eligibility record
> for the running strategy (`benchmark/eligibility/`), and none ships, so the
> live step stays human-confirmed until a reviewed commit adds one.

### Runtime Services

| Service | Port | Description |
|---------|------|-------------|
| **bot** | 8080 (internal) | Telegram bot + dashboard server. Socket healthcheck on 8080. |
| **api_bridge** | 8000 | FastAPI REST API for external integrations (War Room, live signals, MCP). Healthcheck on `/health`. |
| **redis** | 6379 (internal) | Session state, LLM cache, rate limiting. AOF persistence. Password-protected, not host-exposed. |
| **nginx** | 80/443 | TLS reverse proxy (optional). Serves static website, proxies `/api/*` to api_bridge. |

> **Note:** The bot service runs an HTTP server on port 8080 for the dashboard even in `--mode telegram`. The healthcheck depends on this. Redis is internal to the Docker network only.

---

## Features

### Market Intelligence
- Real-time scanning of the liquid Bitget USDT-perp market (how many pairs
  qualify depends on the 24h-volume floor in `bot/config.py` and on what the
  venue lists that day, so no fixed count is quoted)
- **Multi-asset:** crypto plus non-crypto USDT-M perps — metals (gold/silver/platinum/palladium/copper), energy (WTI/Brent/NatGas), US stock perps (TSLA, NVDA, AAPL, …), ETFs, and pre-IPO tokens — switchable via `/mode` (see Multi-Asset Universe)
- Volume spike detection (2x rolling average)
- Momentum scoring with configurable thresholds
- Top N mover ranking with structured signal output

### AI Analysis Engine
- Technical indicators: RSI-14, MACD (12/26/9), Bollinger Bands (20/2), ATR-14, ADX-14, VWAP, SMA-50 trend alignment, On-Balance Volume (OBV), Rolling VWAP (20-bar and 50-bar)
- Candlestick pattern detection: 14 patterns (detected, contributed to pattern scoring) including doji, hammer, shooting star, engulfing, harami, tweezer top/bottom, morning/evening star, three white soldiers, three black crows
- Fibonacci retracement levels: swing high/low detection over 50-bar lookback, standard levels (23.6%, 38.2%, 50%, 61.8%, 78.6%) with zone classification
- 30+ voter confluence scoring model (expanded from the original 6; some voters derived from overlapping data sources): momentum (RSI, MACD, Stochastic), trend (ADX, EMA ribbon, VWAP), volume (spike, OBV, volume profile/POC), structure (Bollinger %B, Donchian, Keltner squeeze, Fibonacci), pattern (chart patterns, Elliott, Wyckoff, harmonics, liquidity sweep), order-flow (CVD, book imbalance, whale prints, funding), plus multi-timeframe, smart-money, and sentiment voters, blended with the thesis confidence. Optional family-cap de-correlation and learned per-voter weights.
- The rule engine decides each trade's direction and confidence, the reading the frozen backtests measure. The LLM (Gemini 2.5 Flash default, GPT-4o / Anthropic / Groq compatible) is asked beside each decision: its read rides on the idea marked as not used to decide, and its call is logged for measurement. `LLM_DECIDES=on` lets the LLM's thesis decide, as it did before 11 October 2026
- Structured `TradeIdea` output with entry, SL, TP, confidence, reasoning

### Smart Money Engine (NEW)
- **Liquidation cascade detection** -- funding rate extremes + OI changes + CVD divergence signal crowded-trade liquidation risk
- **Funding rate squeeze** -- contrarian positioning detector with rolling momentum tracking
- **Whale flow tracking** -- rolling buy/sell history with stealth accumulation detection and consistency amplifier
- **Composite scoring** -- weighted blend (institutional 35%, contrarian 20%, whale 25%, cascade 20%) normalized to [-1, 1]
- Thread-safe rolling state with bounded memory

### Multi-Timeframe Analysis (NEW)
- **HTF trend alignment** across 1H/4H/1D using EMA20 vs EMA50
- **Market structure detection** -- swing highs/lows, HH/HL (bullish), LH/LL (bearish)
- **Break of Structure (BOS)** -- price beyond last swing point
- **Change of Character (CHoCH)** -- structural reversal detection
- Alignment scoring with conflicting timeframe penalty
- Graceful fallback when HTF data unavailable

### Adaptive Strategy Modes (NEW)
- **5 strategy modes** selected based on regime + context:
  - TREND_CONTINUATION: wide TP (R:R 2.0), HTF alignment required
  - BREAKOUT: high confidence bar (0.65), requires BOS + volume
  - MEAN_REVERSION: tight SL/TP, RSI/BB extremes, CVD divergence
  - LIQUIDITY_SWEEP: highest confidence bar (0.68), cascade + whale confirmation
  - CONSERVATIVE: default/uncertain, standard parameters
- Per-mode SL/TP multipliers, minimum confidence, and confluence boosts
- Mode selection is audited and explained

### Explainability Engine (NEW)
- **Structured reasoning chains** -- step-by-step logic from data collection to risk assessment
- **Factor attribution** -- per-indicator contribution percentages with top bullish/bearish factors
- **Compliance scoring** -- explainability, data sufficiency, risk documentation, audit trail
- **Natural language narratives** -- one-line summary for Telegram, detailed multi-paragraph for audit
- Designed to support MiCA-style decision auditability

### Risk Engine (Fail-Closed)
- **Fail-closed risk gate** -- strict rules where one failure rejects the trade, a fail-open liquidity guard (no order-book data = pass), and advisory rules that skip when their data is unavailable. How many run depends on the trade, so no total is quoted here; `config/risk_manifest.yaml` is the authoritative list and `checks_passed` on each decision record reports what actually ran.
- Circuit breaker halts trading on daily loss or drawdown breach
- Fixed-fractional position sizing: the per-strategy risk budget (1-2% of equity) is the loss at the stop. Divided by the stop distance AND the leverage the order is sized at (`SIZING_LEVERAGE`, 5x, never above the venue's `DEFAULT_LEVERAGE` of 10x or the `/leverage` override under `MAX_LEVERAGE`) it gives the margin at that leverage, capped at the per-strategy margin cap (8-15% of equity); the venue locks the same notional's margin at its own leverage, half of it at 10x. A stop-out costs at most the budget, and less where the cap binds a tight stop; the frozen benchmark under `--honest` fills the same figure at the live leverage it is sized at (see CLAUDE.md, "the frozen benchmark fills at 5x")
- Max open positions limit
- Risk/reward ratio minimum (1.2x)
- Confidence threshold gate (≥60%)
- Per-symbol exposure limit (20% max per asset)
- Correlation group concentration guard (max 2 positions per group, e.g., ALT_L1, SOLANA_ECO)
- Consecutive loss streak detection + cooldown
- Stale data guard (rejects ideas >5min old)
- Volatility guard (ATR-based)
- Re-check on confirmation (market may have moved)

### Paper Trading
- Full portfolio tracking with PnL, win rate, and drawdown
- Automatic stop-loss and take-profit monitoring
- Trade history ledger for post-mortem analysis
- $10,000 default paper balance (configurable)

### Telegram Bot Interface
- Slash commands for every operation
- Inline keyboard for trade confirmation/rejection
- Per-user rate limiting (20 req/min)
- Real-time status and risk dashboard

### Audit Trail
- Structured JSON logging (JSONL format)
- Three channels: `trade.jsonl`, `risk.jsonl`, `system.jsonl`
- Every decision, confirmation, and rejection is recorded
- Machine-readable for post-hackathon analysis

### Backtesting

RUNECLAW provides two backtest modes:

| Mode | Script | Data Source | LLM | Purpose |
|------|--------|-------------|-----|---------|
| **Synthetic** | `backtest_audit.py` | GBM+GARCH random walks | Off | Risk gate sanity checks on noise |
| **Real-data** | `backtest_realdata.py` | Bitget historical OHLCV | Configurable | Strategy performance validation |

```bash
# Synthetic backtest (validates risk engine behavior)
python backtest_audit.py

# Real-data backtest with buy-and-hold benchmark
python backtest_realdata.py --symbols default

# Real-data with LLM analysis enabled
python backtest_realdata.py --symbols all --llm
```

**Methodology transparency:**
- Synthetic backtests use random-walk data and **cannot** validate alpha-generating modules (Smart Money, order flow, sentiment, liquidation cascade). They demonstrate the risk gate and rule-based fallback behave correctly under various noise regimes.
- Real-data backtests use actual Bitget OHLCV with commission (0.10%) and slippage (0.05%) modeling, and include a buy-and-hold benchmark for comparison.
- Results with `--llm` flag reflect the full AI analysis pipeline; without it, only the rule-based fallback runs.

---

## Quick Start

```bash
# 1. Clone the repo
git clone https://github.com/metafrogmeme-droid/001.git RUNECLAW
cd RUNECLAW

# 2. Create virtual environment
python -m venv .venv
source .venv/bin/activate

# 3. Install dependencies
pip install --require-hashes -r requirements.lock

# 4. Configure environment
cp .env.example .env
# Edit .env with your API keys

# 5. Run in CLI mode (no Telegram token needed)
python -m bot.main --mode cli

# 6. Run with Telegram bot
python -m bot.main --mode telegram

# 7. One-shot market scan
python -m bot.main --mode scan
```

---

## Telegram Commands

<!-- BEGIN generated: telegram commands (scripts/render_readme_commands.py) -->

Every registered command, grouped the way `/help` groups them. Generated from `bot/skills/command_catalog.py`, which a test pins to the handler's registration list — edit the catalogue, not this section. Groups marked *operator only* are hidden from `/help` for everyone else, who could not run them anyway.

### 🚀 Start here

| Command | Description |
|---|---|
| `/start` | register and see where things stand |
| `/help` | this reference |
| `/duel` | call the market before the agent does — free, no stake |
| `/leaderboard` | the verified board — ratios and counts, re-derivable |
| `/arena` | paper arena — season standings and the live tape |
| `/strategies` | canonical Top-10 strategy register — status cards from register.json |
| `/dashboard` | open the web dashboard |
| `/link` | link this Telegram to your website account — /link <token> |
| `/unlink` | disconnect this Telegram from your website account |
| `/me` | your account: email, plan and settings |
| `/tier` | your tier and what each tier includes |
| `/upgrade` | get Pro or Elite: what each adds here, and how |
| `/sync` | why the dashboard needs no push — it reads your account when it loads |
| `/connect` | link your own exchange account |
| `/exchange` | your linked-account status (never shows keys) |
| `/livebalance` | your real exchange balance (your own account, read-only) |
| `/disconnect` | remove your linked credentials |
| `/linkwallet` | link a Solana wallet (read-only) for $RCLAW tier access |
| `/rclaw` | the $RCLAW token: mint address, supply, locks and multisig |
| `/lang` | switch language |
| `/version` | bot version and mode |
| `/health` | system health |
| `/status` | engine status right now |

### 📈 Trading

| Command | Description |
|---|---|
| `/trade` | place a trade — /trade buy SOL 71.42 sl 70.05 tp 76.42 |
| `/paper` | practise risk-free with virtual funds |
| `/paper_reset` | clear a paper drawdown lock — moves YOUR flat practice book's high-water mark to its balance; nothing live is touched |
| `/mystrategy` | choose which strategy preset YOUR confirms run through |
| `/venues` | choose which of your connected venues actually trade |
| `/arbpair` | size a delta-neutral funding pair over your linked venues — /arbpair BTC [usd]; a proposal that places nothing |
| `/open_positions` | your open positions |
| `/positions` | your open positions — same as /open_positions |
| `/livepositions` | live exchange positions and pending orders |
| `/orders` | your open/pending orders |
| `/latest_signal` | pending signals with action buttons |
| `/v21open` | open a v2.1 signal on paper — /v21open BTC draws a card; Confirm fills your own practice book through the bot's own confirm and checks (a LIVE card is an admin's alone, while /golive is armed); off by default |
| `/v21trade` | v2.1 trade — /v21trade BTC draws a paper card for your own practice book, the same one /v21open draws (the Bitget desk and its kill, resume and close are an admin's alone); off by default |
| `/emergency_stop` | stop everything (asks to confirm) |
| `/pause` | pause trading (circuit breaker on) |
| `/resume` | resume trading |
| `/halt` | halt the engine |
| `/reset` | reset the circuit breaker |
| `/buy` | legacy — use /trade buy |
| `/sell` | legacy — use /trade sell |

### 🔎 Scan & analyse

| Command | Description |
|---|---|
| `/scan` | scan the market for setups — /scan hyperliquid reads one venue's own list |
| `/fullscan` | full scan of the whole universe |
| `/v21` | live v2.1 signals now — the board, /v21 BTC one market, /v21 recipe the rules; places nothing |
| `/deepscan` | deep scan with chart + candle patterns |
| `/chartpatterns` | chart-pattern signals as paper cards — /chartpatterns <symbol>, /chartpatterns alerts on; places nothing, off by default |
| `/analyze` | deep-dive one coin — /analyze SOL |
| `/quant` | statistical read — regime, volatility, Hurst, edge gate — /quant SOL 4h |
| `/alpha` | daily alpha insight card |
| `/research` | cited research dossier for a symbol |
| `/token` | contract detective — /token 0x… [chain] |
| `/approvals` | allowance X-ray — what can spend your tokens |
| `/xray` | decode calldata before signing (read-only) |
| `/memeplan` | meme-buy preflight (never trades) — /memeplan <mint> [usd] |
| `/whynot` | why a trade was rejected |
| `/squeeze` | volatility squeeze status |
| `/sweep` | liquidity sweep detection |
| `/pocretest` | 4h volume-profile POC retest — /pocretest SOL |
| `/pocshadow` | what the recorded POC-retest setups paid |
| `/zones` | supply/demand zones |
| `/momentum` | momentum scan |
| `/dip` | dip scan |
| `/scalp` | 5m scalp scan |
| `/limitscan` | Limit Entry Scanner now — its board and the limit it would rest, places nothing |
| `/multitrend` | Multi-Symbol Momentum Trend now — each market's signal, places nothing |
| `/altsweep` | ALT Sweep now — each alt's moving-average side, places nothing |
| `/ethma` | ETH Moving-Average Trend now — its moving-average side, places nothing |
| `/volrotation` | daily rotation now — the market it would hold, places nothing |
| `/dailytrend` | daily trend sleeve now — the markets it would hold and their weights, places nothing |
| `/intraday` | 15m intraday scan |
| `/swing` | 4h swing scan |
| `/stockscan` | tokenized US stock perps |
| `/mode` | switch universe — solana / all / stocks |
| `/session` | current trading session and its risk settings |

### 🌍 Market context

| Command | Description |
|---|---|
| `/macro` | macro backdrop and the next big event — /macro brief for the gate's posture |
| `/eventrisk` | macro-event risk for one symbol — /eventrisk BTC |
| `/news` | headline radar + alerts on your positions |
| `/funding` | live funding rates across venues |
| `/fundingscan` | annualized funding, multi-venue |
| `/arb` | funding-arb paper tracker |
| `/rwa` | tokenized real-world-asset radar |
| `/fvb` | session-aware risk price for one tokenized equity — public signals, not advice |
| `/etf` | US spot crypto ETF flows this week, as a picture, read-only |
| `/spot` | spot pairs across venues and the spot/perp basis, read-only |
| `/nft` | NFT collections by real 7-day volume, floor and volume, read-only |
| `/airdrops` | airdrop and testnet radar — guided only, never farmed for you |
| `/venue_router` | cheapest venue to hold a position by funding cost — /venue_router [BASE] |
| `/meme_radar` | on-chain meme and AI-token snapshot with a safety read, read-only |

### 💼 Portfolio & record

| Command | Description |
|---|---|
| `/portfolio` | equity, positions and win rate |
| `/performance` | your PnL and trade stats |
| `/postmortem` | post-mortem of one closed trade — /postmortem [SYMBOL or trade id] |
| `/networth` | cross-venue net worth snapshot |
| `/exposure` | net per-asset exposure |
| `/wallet` | your linked on-chain wallet, mirrored read-only — /wallet [chain] |
| `/defi` | your Aave, Lido and Uniswap positions with liquidation risk, read-only |
| `/replay` | what-if replay of every recorded agent trade at your stake — /replay [stake] |
| `/letter` | the agent's letter for the last completed week, from the recorded data |
| `/risk` | risk status and circuit breaker |
| `/enforcing` | which controls would refuse a trade right now |
| `/signals` | per-pair signal stats |
| `/rejected` | signals risk turned down |
| `/daily_report` | daily trading report |
| `/classpf` | performance by asset class |
| `/holdtime` | hold-time analytics |

### 🔔 Alerts & notes

| Command | Description |
|---|---|
| `/watch` | proactive alerts for this chat |
| `/alerts` | anomaly alert scope and how often |
| `/price_alert` | a price alert armed here and delivered here when it trips |
| `/share` | save a note your agent can use |
| `/mynotes` | the notes you've shared |
| `/agent` | your agent's posture, in plain language |

### 🧪 Research & tuning

| Command | Description |
|---|---|
| `/backtest` | run a backtest |
| `/walkforward` | walk-forward validation |
| `/learn` | what the engine has learned |
| `/optimize` | parameter optimization |
| `/proposals` | pending tuning proposals |
| `/playbook` | full system playbook briefing |
| `/run` | run a named strategy preset |

### 🧪 Research & tuning (operator) — *operator only*

| Command | Description |
|---|---|
| `/montecarlo` | Monte Carlo risk simulation (operator book) |
| `/calibration` | learning overlays and calibration — refit mutates them |
| `/patterns` | the learning store's closes by regime, with win rates and intervals |
| `/sleeve` | xsmom + BTC regime paper sleeve — regime, weights, index vs BTC in percent, drawdowns, skipped rebalances; places nothing |

### 🛡 Guardian (operator) — *operator only*

| Command | Description |
|---|---|
| `/guardian` | the Guardian console |
| `/twin` | portfolio digital twin — stress tests |
| `/sentinel` | systemic risk sentinel |
| `/escape` | emergency exit PLAN (read-only) |
| `/policy` | intent compiler — authority envelope |
| `/anchor` | ERC-8004 identity anchoring |
| `/vault` | secret-protection status (names only) |
| `/compliance` | restricted jurisdictions and the global consent ledger |
| `/backup` | verifiable backups of critical state |
| `/readiness` | is the learning loop validated enough to apply |
| `/srb` | shadow restitution signals — a public signal, nothing is paid |
| `/clawheuristics` | Claw Watch heuristics for your addresses, public signals, testnet, admin |
| `/quarantine` | hidden tokens and NFTs the bot will not approve, transfer, or burn, plus a lookalike warning |
| `/incidentpack` | read-only incident pack for one address and a time window, testnet, admin |
| `/sigdecode` | decode a signature request into public signals, not a verdict |

### 🚦 Engine ops (operator) — *operator only*

| Command | Description |
|---|---|
| `/golive` | enable live trading (double confirmation) |
| `/liveclose` | close one live position — /liveclose <id> |
| `/autoconfirm` | view or set the auto-confirm threshold |
| `/forcescan` | scan now, bypassing cooldown |
| `/equitycurve` | equity-curve breaker status |
| `/journal` | weekly trade journal (operator account) |
| `/strategy` | active strategy and regime routing |
| `/crossasset` | cross-asset correlation context |
| `/gates` | per-gate pass/fail telemetry |
| `/flags` | deep-audit opt-in flags |
| `/t2c` | wstETH exit-duration cap and LTV signal |
| `/cgc` | conservation-brake windows, testnet, read-only |
| `/rxb` | recursion look-through for an admin, ratios only |
| `/shadow` | counterfactual shadow book — /shadow ladder and /shadow bounds for what the size controls would have done |
| `/audit` | nightly self-audit report |
| `/parity` | live ↔ backtest parity |
| `/duplicates` | closes booked twice across the operator's books |
| `/attribution` | which indicators drive wins |
| `/slippage` | slippage statistics |
| `/accounts` | risk snapshot per account |
| `/closeall` | flatten every open position |
| `/drawdownlimit` | override the drawdown limit |
| `/leverage` | the standard leverage |
| `/venue` | show or switch the trading venue |

### 👥 Users & access (operator) — *operator only*

| Command | Description |
|---|---|
| `/users` | list registered users |
| `/approve` | approve a user |
| `/revoke` | revoke a user |
| `/grant_live` | allow a user to trade live |
| `/revoke_live` | restrict a user to paper |
| `/set_tier` | change a user's tier |
| `/setcap` | cap a user's margin |
| `/weblive` | web live-trading readiness |
| `/broadcast` | message all marketing channels |
| `/channel` | manage channel auto-posting |

### 🧠 LLM & yield (operator) — *operator only*

| Command | Description |
|---|---|
| `/llmstatus` | current LLM provider and key fingerprint |
| `/llmtiers` | multi-tier routing configuration |
| `/llmab` | LLM shadow A/B report |
| `/llmreset` | revert to .env LLM settings |
| `/setllm` | switch LLM provider at runtime |
| `/settier` | per-tier LLM routing |
| `/ultra` | ULTRA admin routing |
| `/setexchange` | set the operator's exchange keys, vault-only — bitget, bybit, bingx |
| `/setgateway` | repair the web gateway secret |
| `/setsigner` | set the on-chain signing key (encrypted) |
| `/yield` | idle-asset yield radar (read-only) |
| `/idleyield` | cross-source best-rate scan |
| `/stake` | put your linked Bitget's idle stables into flexible Earn — nothing moves until Confirm |
| `/unstake` | redeem your flexible Earn back to trading margin — button-confirmed |
| `/hrc` | Hyperliquid USDC borrow-rate caps — utilization and rate, admin |
| `/clawwatch` | Claw Watch — register an address, advisory alerts, unsigned revokes, admin |
| `/fees` | builder caps and fees paid on one Hyperliquid address, read-only |
| `/hlwatch` | Hyperliquid account watch for Claw Watch — agents, builder fees, withdrawals and sudden position changes, advisory, read-only |
| `/costs` | today's model and API spend against the daily budget |

<!-- END generated: telegram commands -->

## Project Structure

```
runeclaw/
|-- bot/
|   |-- main.py                 # Entry point (telegram / cli / scan / backtest)
|   |-- config.py               # All settings from env, fail-closed defaults
|   |-- core/
|   |   |-- engine.py           # Central orchestrator (9-state FSM)
|   |   |-- market_scanner.py   # Bitget market scanner, volume spike detection
|   |   |-- analyzer.py         # AI + technical analysis, 30+ voter confluence
|   |   |-- order_flow.py       # Exchange microstructure: CVD, book imbalance, whales
|   |   |-- smart_money.py      # Liquidation cascade, funding squeeze, whale tracking
|   |   |-- multi_timeframe.py  # HTF alignment, market structure, BOS/CHoCH
|   |   |-- strategy_modes.py   # 5 adaptive strategy modes with per-mode configs
|   |   |-- red_team.py         # 30-scenario adversarial stress tester
|   |   |-- black_swan.py       # Statistical anomaly detection (5 anomaly types)
|   |   |-- sentiment.py        # Sentiment proxy engine (price/volume-based, 11th confluence voter)
|   |   |-- swarm.py            # Async multi-agent swarm (optional, SWARM_ENABLED, off by default)
|   |   |-- explainability.py   # Reasoning chains, factor attribution, compliance
|   |   |-- ta_utils.py         # Shared TA utilities (EMA, ADX, Regime)
|   |   |-- metrics.py          # Sharpe/Sortino/Calmar from per-trade returns
|   |   |-- llm_cache.py        # Semantic LLM response cache with TTL
|   |   |-- token_optimizer.py  # Tiered pipeline, smart batching, adaptive frequency
|   |-- risk/
|   |   |-- risk_engine.py      # fail-closed risk gate, circuit breaker
|   |   |-- portfolio.py        # Paper trading ledger, PnL tracking, mark-to-market
|   |-- learning/
|   |   |-- orchestrator.py     # 10-step learning workflow coordinator
|   |   |-- experience.py       # Decision memory and trade history
|   |   |-- reflection.py       # Post-trade reflection and lesson extraction
|   |   |-- strategy_eval.py    # Risk-adjusted strategy scoring (S/A/B/C/D tiers)
|   |   |-- patterns.py         # Recurring pattern detection
|   |   |-- macro_learner.py    # Macro event reaction tracking
|   |   |-- model_compare.py    # Rule-based vs LLM accuracy comparison
|   |   |-- prompt_opt.py       # Prompt version tracking and optimization
|   |   |-- feedback.py         # Human feedback collection
|   |   |-- safety_policy.py    # Immutable safety rules, blocked actions
|   |   |-- store.py            # JSON-based learning data persistence
|   |   |-- models.py           # Pydantic models for all learning records
|   |-- macro/
|   |   |-- calendar.py         # 2026 FOMC/CPI/NFP/PCE event calendar
|   |   |-- models.py           # Macro event and risk state models
|   |-- skills/
|   |   |-- skill_registry.py   # Modular skill system, built-in skills
|   |   |-- telegram_handler.py # Telegram bot commands, inline keyboards
|   |-- backtest/
|   |   |-- engine.py           # Backtest engine with intrabar SL/TP + walk-forward
|   |   |-- data_loader.py      # Synthetic data (GBM + GARCH), CSV, Bitget fetch
|   |   |-- models.py           # Backtest data models
|   |-- utils/
|   |   |-- models.py           # Pydantic schemas (TradeIdea, RiskCheck, etc.)
|   |   |-- trailing.py         # Shared trailing-stop logic
|   |   |-- logger.py           # Structured JSON audit logging
|   |-- prompts/
|   |   |-- system_prompt.md    # Agent persona and capabilities
|   |   |-- skill_definitions.yaml
|   |-- requirements.txt
|-- tests/
|   |-- test_core.py            # 383 core engine tests
|   |-- test_quant_skill.py     # 95 quant skill tests
|   |-- test_learning.py        # 77 learning system tests
|   |-- test_intent_and_monitor.py  # 47 intent routing + monitor tests
|   |-- test_learning_cannot_override_risk.py  # 45 safety policy tests
|   |-- test_ux_upgrades.py     # 39 UX upgrade tests
|   |-- test_token_optimizer.py # 36 token optimizer tests
|   |-- test_risk_upgrades.py   # 31 risk upgrade tests
|   |-- test_quant_upgrades.py  # 31 quant upgrade tests
|   |-- test_intelligence_upgrades.py  # 30 intelligence tests
|   |-- test_security.py        # 29 security tests
|   |-- test_macro.py           # 27 macro calendar tests
|   |-- test_var_critique_attestation.py  # 25 VaR/critique/attestation tests
|   |-- test_execution_upgrades.py  # 25 execution upgrade tests
|   |-- test_logic_bugs.py      # 24 logic regression tests
|   |-- test_exchange_and_compliance.py  # 20 exchange/compliance tests
|   |-- test_manifest_and_whynot.py  # 10 manifest tests
|   |-- test_live_executor.py   # 7 live executor tests
|   |-- test_telegram_commands.py  # Telegram command tests
|   |-- selftest_upgrade.py     # Self-test upgrade harness
|   |-- (2644 total test functions across 227 files)
|-- docs/
|   |-- gitbook/                # Full documentation (read it on GitHub)
|   |-- SUBMISSION.md           # Hackathon submission document
|-- demo/
|   |-- sample_output.json      # Example trade idea
|   |-- sample_risk_check.json  # Example risk check
|   |-- sample_portfolio.json   # Example portfolio state
|-- website/
|   |-- index.html              # Gateway landing page (platform lives in app/)
|   |-- submission.html         # Hackathon submission (archive)
|-- .github/
|   |-- workflows/
|       |-- ci.yml                 # CI/CD: planned (not yet active)
|-- .env.example
|-- pyproject.toml
|-- Dockerfile
|-- backtest_audit.py              # Synthetic data sanity check
|-- run_deep_backtest.py           # 500-run robustness sweep
|-- run_realdata_backtest.py       # Real-data backtest with benchmarks
|-- LICENSE
|-- README.md
```

---

## Safety and Risk

RUNECLAW is designed with a **fail-closed** philosophy:

- **Simulation by default.** Live trading requires two explicit environment flags.
- **Every trade passes the full gate.** Strict fail-closed rules, a fail-open liquidity guard, advisory rules that skip without data. The number that ran is on the decision record; see `config/risk_manifest.yaml`.
- **Circuit breaker.** Auto-halts on daily loss (5%) or max drawdown (10%).
- **Human-in-the-loop.** No trade executes without explicit confirmation, unless the operator enables auto-confirm (`AUTO_CONFIRM_LIVE_ENABLED` with `AUTO_CONFIRM_THRESHOLD`) — the live flag off in the code and in the shipped `.env.example`, the threshold `0.85` in the code and `1.0` in the example.
- **Re-check on confirm.** Risk is re-evaluated at confirmation time because market conditions change.
- **Full audit trail.** Every decision is logged as structured JSON for review.
- **No silent failures.** Unhandled errors abort the pipeline, never proceed.

> **This system is built for hackathon demonstration and paper trading.
> It is NOT financial advice and should NOT be used with real funds without
> extensive additional safeguards, testing, and regulatory review.**

---

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Language | Python 3.11+ |
| Exchange | Bitget via [ccxt](https://github.com/ccxt/ccxt) |
| AI / LLM | Gemini 2.5 Flash default (GPT-4o, Anthropic, Groq configurable) |
| Technical Analysis | NumPy + custom indicators |
| Data Models | Pydantic v2 (strict validation) |
| Bot Interface | python-telegram-bot 20.x |
| Logging | Structured JSON (JSONL) |
| Config | python-dotenv + dataclass defaults |

---

## Security

- **Never commit `.env` files.** The `.env` file contains API keys and secrets. It is listed in `.gitignore`.
- **Rotate API keys regularly.** If you suspect a key has been exposed, revoke it immediately on the Bitget and OpenAI dashboards.
- **Use read-only API keys** for market data operations. Only enable trade permissions if you explicitly intend to go live (not recommended for this prototype).
- **Telegram bot token** grants full control of the bot. Keep it secret. Restrict `TELEGRAM_CHAT_ID` to your own chat ID.
- **LLM API costs:** Each `/analyze` call consumes LLM tokens. Default is Gemini 2.5 Flash (free tier available). GPT-4o costs approximately $0.01-0.03 per analysis. Set `LLM_API_KEY=` (blank) to use the free rule-based fallback instead.
- **No secrets in code.** All credentials load from environment variables with safe defaults. Run `gitleaks` or `trufflehog` over full history to verify.

### Security Hardening (Audit v3.0)

| Fix | Category | Description |
|-----|----------|-------------|
| C1 | Critical | Replaced `object.__setattr__` on frozen CONFIG with thread-safe `RuntimeState` wrapper |
| C3 | Critical | Added log redaction layer -- API keys, secrets, tokens stripped from all log output and tracebacks |
| C5 | Critical | MCP server requires bearer token authentication when `MCP_AUTH_TOKEN` is set |
| W1 | Warning | CostTracker now resets daily at UTC boundary; separate `snapshot_lifetime()` for cumulative stats |
| W5 | Warning | Cache keys use full 64-char SHA-256 hex (was truncated to 16) |
| W6 | Warning | Walk-forward backtest cleans up temp directories after each fold |
| Input | Hardening | `/approve` validates numeric Telegram IDs; `/analyze` rejects non-alphanumeric symbols |
| Encapsulation | Hardening | Risk engine uses `portfolio.get_position_value()` public API instead of private `_last_prices` |
| BUSL | Compliance | `/start` and `/help` include source repository link and financial disclaimer |
| Corruption | Hardening | Portfolio logs CRITICAL alert on corrupted state files instead of silent fallback |

**29 dedicated security tests** in `tests/test_security.py` covering: log redaction, MCP auth, runtime state, cache keys, cost reset, portfolio corruption, input validation, and injection prevention. Note: security audit was AI-assisted and internal; no independent third-party audit has been performed.

---

## Live Trading Records

RUNECLAW is **live trading on Bitget futures** with micro-size positions. All trades are executed via the Telegram bot interface with human confirmation, unless the operator enables auto-confirm (`AUTO_CONFIRM_LIVE_ENABLED` with `AUTO_CONFIRM_THRESHOLD`) — the live flag off in the code and in the shipped `.env.example`, the threshold `0.85` in the code and `1.0` in the example.

The record of those trades is the one read at the top of this page ("The live record, read 17 October
2026"): net negative to date. An earlier three-day snapshot that stood here (June 2026) was removed on
30 October 2026: it contradicted that record and pointed at log files this repository does not track.

### Order Execution Features

- **POST_ONLY limit orders** -- guarantees maker-only execution, exchange rejects if would cross the book
- **Limit order price validation** -- conditional recalculation only when limit price would instant-fill
- **Price-drift cancellation** -- stale pending limits auto-cancelled when market moves >2% away
- **4-hour time expiry** -- unfilled limits cancelled after configurable timeout
- **Exchange-reported PnL** -- uses Bitget's actual `profit` field, not estimated calculations
- **Trade deduplication** -- prevents double-counting from reconciliation + manual close paths

---

## Limitations and Maturity

This is a **hackathon prototype** (maturity: early-stage). Known limitations:

- **Solo developer project** -- limited peer review beyond automated audits
- **Live trading active** -- RUNECLAW is live on Bitget futures with micro-size positions (sized at 5x; the venue is set to 10x since 11 October 2026 and locks half the margin for the same notional). The record is the live-record paragraph near the top of this page.
- **Backtest methodology caveat** -- the strategy cards are backtests on frozen Bitget history (`benchmark/`, hash-checked by `scripts/verify_evidence.py`), six-fold walk-forward, with the rule engine deciding and the LLM off; they measure no edge after costs (see *Verify it yourself*). Two older harnesses still use synthetic GBM+GARCH price data: they validate risk gate behavior and position sizing on random walks, but do **not** validate the alpha-generating modules (Smart Money, order flow, sentiment fusion, liquidation cascade) which require real market microstructure data. Backtest results should be interpreted as **engine sanity checks**, not evidence of profitability. Real-data, LLM-enabled, out-of-sample validation is needed to evaluate strategy performance.
- **API latency and slippage** -- real exchange conditions differ from simulation
- **Security audit conducted** -- AI-assisted deep audit (v3.0) with all 5 critical issues fixed, 29 security tests added. No independent third-party audit has been performed.
- **LLM dependency** -- AI analysis quality depends on model availability and cost
- **No guaranteed uptime** -- no monitoring, alerting, or failover infrastructure
- **Scalability:** Single-instance today -- the optional swarm (`SWARM_ENABLED`, off by default) is an in-process asyncio bus (not a production MCP deployment)
- **Correlation guard** -- currently implemented as a per-group count cap (max 2 positions per correlation group), not a full pairwise correlation matrix. `MAX_CORRELATION` (default 0.85) is read by the risk engine's `CORRELATION_V2` check, a pairwise return correlation between the proposed and open positions that runs only when the engine holds a price history for both and is not handed a live book (`bot/risk/risk_engine.py`), so it is not unimplemented; it is a different quantity from the voter-level threshold below.
- **Confluence voters** -- the expanded 30+ voter model includes many indicators derived from the same price-volume series (RSI, MACD, OBV, VWAP, Bollinger Bands), which are not statistically independent. Naive summation may double-count momentum signals. Weighted scoring -- plus an optional family-cap de-correlation pass (`CONFLUENCE_FAMILY_CAP_ENABLED`) and learned per-voter weights -- mitigates this but does not eliminate it. A measured pass (`bot/core/voter_correlation.py`, under the same flag) also keeps a rolling per-voter vote history per symbol and timeframe, computes a pairwise Pearson matrix, and scales back the later of two actively-voting voters whose history correlation exceeds `CONFLUENCE_VOTER_MAX_CORRELATION` (default 0.70) and which echo each other again on the bar. It is reduce-only, a pair that cannot be measured (short, constant or missing history) is never penalised, and it needs `analyze()` history: the backtest and `/scan` paths score without it.

### Backtest Methodology

Four backtest harnesses, each with a different purpose:

| Script | Data Source | LLM | Purpose |
|--------|-----------|-----|---------|
| `python3 -m bot.backtest.runner --dataset benchmark/majors_1h --honest --walk-forward 6` (`--as-live` for live's fill and exit model) | **Frozen Bitget history**, hash-checked (`benchmark/`) | Off | The strategy cards and the benchmark on record; `scripts/verify_evidence.py` re-derives their inputs |
| `backtest_audit.py` | Synthetic (GBM+GARCH) | Off | Engine sanity check -- risk gate behavior on noise |
| `run_realdata_backtest.py` | **Real Binance OHLCV** | Configurable | Strategy validation with buy-and-hold benchmarks |
| `run_deep_backtest.py` | Synthetic (GBM+GARCH) | Off | 500-run robustness sweep (5 regimes x 20 symbols x 5 seeds) |

Synthetic backtests validate the **risk engine and rule-based fallback only** -- they do not exercise the AI or market microstructure modules. The real-data backtest uses walk-forward out-of-sample validation (70/30 split) and is the appropriate instrument for evaluating strategy edge.

```bash
# Real-data backtest (no API key needed):
python run_realdata_backtest.py

# With LLM enabled:
python run_realdata_backtest.py --llm --output results.json
```

---

## Team

| Role | Name |
|------|------|
| Lead Developer | *P.Baur* |
| AI / Strategy | *Claude + MuleRun + RUNECLAW* |
| Risk / Backend | *OPEN POSITION* |

---

## RUNECLAW vs Typical Trading Bots

| Capability | RUNECLAW | Typical Hackathon Bot |
|------------|:--------:|:---------------------:|
| Pre-trade risk gate | **Fail-closed, manifest-driven** | A few basic checks, if any |
| Fail-closed design | **Yes** -- any failure = rejection | Fail-open (errors skip checks) |
| Circuit breaker | **Auto-halt** on daily loss / drawdown | None or manual only |
| Human confirmation | **Required** via Telegram keyboard, unless the operator enables auto-confirm | Auto-execute or no gate |

> Auto-confirm is `AUTO_CONFIRM_LIVE_ENABLED` with `AUTO_CONFIRM_THRESHOLD`: the live flag
> off in the code and in the shipped `.env.example`, the threshold `0.85` in the code and
> `1.0` in the example. With the live flag on, this row
> reads like the right-hand column.
| Regime detection | **ADX-14 regime filter** blocks counter-trend | Not considered |
| Confluence scoring | **30+ voter model** (with optional family-cap de-correlation) | 1-2 indicators |
| Audit trail | **Full JSONL** -- every decision logged | Minimal or none |
| Simulation-first | **Default mode** -- live requires 2 explicit flags | Often live by default |
| Position sizing | **Fixed-fractional** with exposure caps | Fixed lot or % of balance |
| Re-check on confirm | **Yes** -- market may have moved | No re-validation |
| Backtest engine | **Built-in** with commission + slippage modeling | External or none |
| Live market connectivity | **Live Bitget market data** (read-only), volume-filtered scan universe | Mock data only |

> Safety and transparency are first-class design goals, not afterthoughts.

---

## Fork & Win With Us

RUNECLAW is open for collaboration. If you're building for the Bitget AI Base Camp and want a risk engine, scanner, or analysis pipeline -- fork it, extend it, and submit your own entry.

**How to contribute:**

1. **Fork** this repo
2. **Build** your strategy module, UI, or integration on top
3. **Submit** to the hackathon with credit to RUNECLAW as your risk/analysis layer
4. **Open a PR** back with improvements -- we'll merge strong contributions

### Extension Roadmap

| Extension | Description | Difficulty |
|-----------|-------------|------------|
| **Multi-Exchange Connectors** | Add OKX, Bybit, Binance adapters -- same risk engine, more markets | Medium |
| **Web Dashboard** | Real-time charts, portfolio tracker, risk heatmap in browser | Medium |
| **New Analysis Strategies** | Custom indicator combinations, ML-based pattern detection, orderbook imbalance | Easy-Hard |
| **More Languages** | Fourteen ship today via `/lang` (the website's list); a fifteenth is a `SUPPORTED_LANGS` entry, a web `LANGS` entry and two locale files — the suite names every missing key | Easy |
| **On-Chain Data Feeds** | Integrate whale wallet tracking, DEX flows, funding rates from on-chain sources | Medium |
| **Sentiment Feeds** | Twitter/X sentiment, Fear & Greed index, news NLP scoring | Medium |
| **Portfolio Optimization** | Kelly criterion sizing, correlation-aware allocation, Markowitz frontier | Hard |
| **Alerting System** | Push notifications for regime changes, anomaly detection, circuit breaker events | Easy |
| **Backtesting UI** | Visual backtest results with equity curves, trade markers, drawdown charts | Medium |
| **Multi-Agent Orchestration** | Widen the async swarm (`SWARM_ENABLED`) -- feed it scan signals and add specialist agents for different market regimes | Hard |

We believe the best hackathon projects are built on strong foundations. RUNECLAW provides the risk engine and market intelligence -- you bring the alpha.

```bash
# Get started in 60 seconds
git clone https://github.com/metafrogmeme-droid/001.git RUNECLAW
cd RUNECLAW && cp .env.example .env
pip install --require-hashes -r requirements.lock
python -m bot.main --mode scan
```

> **Want to co-submit?** Open an issue titled "Co-submission: [Your Project Name]" and we'll coordinate.

---

## Daily Duel bot

A separate Telegram bot for the existing Daily Duel at
[humanoid-traders.com/doge](https://humanoid-traders.com/doge). One up or down call per
duel day, sealed before the move by the same seal the website uses
(`app/lib/callseal.js`, reached through `app/lib/daily_duel_gate.js`). The
cutoff and the entry are that module's. This bot does not sign, does not hold
keys, and does not open a Mini App. The player anchors the day's root from
their own wallet on the web page.

The process is `python3 -m bot.daily_duel_bot`. It is not `bot.duel_bot`
(that one is the card, chips, and Mini App, on `DUEL_BOT_TOKEN`).

### BotFather

Name: **Daily Duel**

Profile picture: `bot/assets/daily_duel_logo_640.png`

About (`/setabouttext`, 120 characters):

```
Call the daily market duel: up or down, sealed before the move. Part of RUNECLAW Arena.
```

Description (`/setdescription`):

```
Daily Duel by RUNECLAW Arena.

Every day, one market call: up or down. Your call is sealed before the market moves, so it can't be changed afterwards. Each day's seals roll into one root you can anchor on the DogeOS testnet from your own wallet. We never hold your keys.

Play daily, build your streak and climb the Arena Season 1 leaderboard.

Tap Start to play.
```

Commands (`/setcommands`):

```
start - Start playing Daily Duel
duel - Make today's call: up or down
result - See the latest result
streak - Your streak and score
leaderboard - Arena Season 1 standings
help - How Daily Duel works
watch - Opt in a wallet for the weekly approval digest
digest - Send the approval digest now
stop - Delete watched addresses and the digest schedule
```

`/start` replies with:

```
👋 Welcome to Daily Duel by RUNECLAW Arena.

Each day you make one call: will the market go up or down?
🔒 Your call is sealed before the move, so it can't be changed.
🏆 Build your streak and climb the Season 1 leaderboard.

Tap /duel to make today's call.
Also on the web: humanoid-traders.com/doge
```

### Run

In the bot's `.env` (never committed):

```
DAILY_DUEL_BOT_TOKEN=
DAILY_DUEL_ID_SALT=
```

The salt is `openssl rand -hex 32`. The Telegram user id is HMAC-SHA256'd
with it and is never stored or sealed. `node` must be on `PATH`: the receipt
is made by `node app/lib/daily_duel_gate.js`.

### Approval hygiene digest

Free, opt-in, and read-only. It runs in this same process. No new token and
no new unit.

`/watch 0x…` stores that address (up to 5) under the salted chat id.
`/digest` reads it now. Once a week the process sends the same note: how many
open approvals are unlimited, how many were last updated more than 180 days
ago, and how many spenders are on the public exploit list, with a link to
revoke.cash. The user revokes in their own wallet. This bot never signs and
never asks for a seed phrase or a key. `/stop` deletes every stored address
and the schedule.

Chains: Ethereum, Base, Avalanche C-Chain, Arbitrum. Reads use
`ETHERSCAN_API_KEY` when it is set (Etherscan V2, one key). When it is empty,
the same calls go to the public Routescan explorer. Spender addresses are
checked against Revoke.cash's public approval-exploit-list. "Unlimited"
follows revoke.cash: an ERC-20 or Permit2 allowance counts only when it is
greater than that token's total supply, and an ERC-721 operator approval
counts as unlimited.

`APPROVAL_DIGEST_INTERVAL_SEC` defaults to 604800 (7 days).
`APPROVAL_DIGEST_POLL_SEC` defaults to 3600. The chat id used to deliver a
digest is kept in memory only. After a restart, the next message from that
chat binds it again and a digest that came due in the meantime is sent then.

`/panic <address>` is separate from the digest. It is off unless
`PANIC_BUTTON` is `1` or `true`, and while it is off the reply is
`not available yet`. When it is on, it lists what can still move that
wallet, worst first, and links `https://www.humanoid-traders.com/panic`
(or `PANIC_PAGE_URL`) where the unsigned revokes are prepared. It does not
add the address to the watch list and it does not store the address.
Chains are the digest's: Ethereum, Base, Avalanche C-Chain, Arbitrum.

The digest itself is `bot.approval_digest.ApprovalDigest`. This process
constructs that object and registers `/watch`, `/digest` and `/stop`. A later
wiring into the main bot constructs the same object with a salt and its own
sqlite file, then points free command names at `on_watch`, `on_digest` and
`on_stop`, and calls `bind` plus `dispatch_due` on inbound updates and on a
timer of `poll_sec`. `/watch` on the main bot is the price-alert command, so
that wiring uses other names.

```bash
python3 -m bot.daily_duel_bot
```

Health is `http://127.0.0.1:8082/health` and answers 200 only while the bot
is polling. A missing token, a missing salt, or a token equal to
`TELEGRAM_BOT_TOKEN` or `DUEL_BOT_TOKEN` exits 78.

**systemd** (the supervisor to use on the bot box): copy
`scripts/systemd/runeclaw-daily-duel.service`, then
`systemctl enable --now runeclaw-daily-duel`. See
`scripts/systemd/README.md`.

**Launcher:** `scripts/launch_all.sh.template` starts this process only when
both values are present in the environment or `.env`, and it never prints
them. It probes `:8082/health` before `DEPLOY_DONE`.

**Compose:** the repo's `docker-compose.yml` has a `daily_duel` service behind
the profile `daily-duel`:

```bash
docker compose --profile daily-duel up -d daily_duel
```

Set the token and the salt before starting that profile. `restart:
unless-stopped` will loop on exit 78 if either is empty. The production image
does not include Node, so this container can poll and cannot seal. Sealing
runs on the host checkout, where the website's Node is already installed.

### What v0 does, and what it says is coming soon

Working: `/start`, `/help` (cutoff, horizon, privacy line), `/duel` with a
confirm step, one call per hashed id per duel day, a repeat that shows the
sealed call, `/streak` as consecutive call-days, `/result` showing the sealed
call and whether it is due, and the opt-in approval digest (`/watch`,
`/digest`, `/stop`). Anchoring is the link to humanoid-traders.com/doge.

Coming soon, and said so in the chat: scoring a due call, a score on
`/streak`, the Arena Season 1 leaderboard, linking an Arena handle with a
one-time code from the website, and folding the local seal into the day's
public root. The market is the first direction round the card builder deals
with no agent signals, because this process does not open the website
database.

### Rotating the token

On any exposure, and every 90 days:

1. In BotFather, `/revoke` on this bot. The old token stops working.
2. Put the new token in `DAILY_DUEL_BOT_TOKEN` on the bot box (the `.env` the
   unit reads). Do not commit it and do not paste it into a chat.
3. Restart `runeclaw-daily-duel` (or the process `launch_all` started).
4. `curl -sf http://127.0.0.1:8082/health` should answer 200.

## License

**BUSL-1.1** -- Business Source License 1.1 (source-available). See [LICENSE](./LICENSE) and [NOTICE](./NOTICE) for details.

You may view, study, fork, and modify this code, and make non-production use of it, including reading, evaluating and testing. Any production use of the Licensed Work or any derivative of it, including personal or internal-business use and trading your own or your organization's funds, requires a separate paid commercial license from Humanoid Traders. On the Change Date (2030-07-21), each version converts to the GNU General Public License, version 2.0 or later.

## Commercial licensing

Production use of the Licensed Work, or of any derivative of it, is allowed only under a paid commercial license from Humanoid Traders. Contact Humanoid Traders at [info@humanoid-traders.com](mailto:info@humanoid-traders.com).

---

<p align="center"><b>RUNECLAW</b> -- Discipline over prediction. Transparency over hype.</p>
<p align="center"><i>Built for Bitget AI Base Camp · Hackathon S1</i></p>
