"""Every Telegram command, grouped and described — the source of /help.

The bot registers 126 commands. /help documented FIVE of them, and the "/"
menu shows a curated 15, so ~110 working features were discoverable only by
word of mouth. That is the whole of the operator's report: "too many
commands, some don't work or it's not clear what they do."

Nothing here is cosmetic: a test asserts this catalogue and the handler's
registered command list match EXACTLY, so a command can never again ship
undocumented, and a retired command can never linger in the docs.

Each entry is (command, description). Groups carry an audience:
  "user"  — everyone sees it
  "admin" — operator-only; hidden from normal users, who cannot run it
            anyway (showing it is what makes commands feel "broken").
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

Group = Tuple[str, str, List[Tuple[str, str]]]   # (title, audience, entries)

GROUPS: List[Group] = [
    ("🚀 Start here", "user", [
        ("start", "register and see where things stand"),
        ("help", "this reference"),
        ("duel", "call the market before the agent does — free, no stake"),
        ("leaderboard", "the verified board — ratios and counts, re-derivable"),
        ("arena", "paper arena — season standings and the live tape"),
        ("strategies", "canonical Top-10 strategy register — status cards from register.json"),
        ("dashboard", "open the web dashboard"),
        # Registered as module-level functions from user_middleware, which the
        # catalogue check could not see for as long as it required `self.` —
        # four working commands, undocumented and outside "exact, forever".
        ("link", "link this Telegram to your website account — /link <token>"),
        ("unlink", "disconnect this Telegram from your website account"),
        ("me", "your account: email, plan and settings"),
        ("tier", "your tier and what each tier includes"),
        ("upgrade", "get Pro or Elite: what each adds here, and how"),
        ("sync", "why the dashboard needs no push — it reads your account when it loads"),
        ("connect", "link your own exchange account"),
        ("exchange", "your linked-account status (never shows keys)"),
        ("livebalance", "your real exchange balance (your own account, read-only)"),
        ("disconnect", "remove your linked credentials"),
        ("linkwallet", "link a Solana wallet (read-only) for $RCLAW tier access"),
        ("rclaw", "the $RCLAW token: mint address, supply, locks and multisig"),
        ("lang", "switch language"),
        ("version", "bot version and mode"),
        ("health", "system health"),
        ("status", "engine status right now"),
    ]),
    ("📈 Trading", "user", [
        ("trade", "place a trade — /trade buy SOL 71.42 sl 70.05 tp 76.42"),
        ("paper", "practise risk-free with virtual funds"),
        # The caller's own practice book only, and only while it is flat
        # (`bot/core/practice_reset.py`). Not `/reset`, which is the operator's.
        ("paper_reset", "clear a paper drawdown lock — moves YOUR flat practice book's "
                        "high-water mark to its balance; nothing live is touched"),
        ("mystrategy", "choose which strategy preset YOUR confirms run through"),
        ("venues", "choose which of your connected venues actually trade"),
        ("arbpair", "size a delta-neutral funding pair over your linked venues — "
                    "/arbpair BTC [usd]; a proposal that places nothing"),
        ("open_positions", "your open positions"),
        ("positions", "your open positions — same as /open_positions"),
        ("livepositions", "live exchange positions and pending orders"),
        ("orders", "your open/pending orders"),
        ("latest_signal", "pending signals with action buttons"),
        # The engine's own confirm and checks, from a card its owner confirms.
        # A member's card is PAPER and fills their own practice book; a LIVE
        # card is drawn for an admin alone. Off unless V21_OPEN_ENABLED is set
        # (`bot/core/v21_open.py`).
        ("v21open", "open a v2.1 signal on paper — /v21open BTC draws a card; Confirm fills "
                    "your own practice book through the bot's own confirm and checks (a "
                    "LIVE card is an admin's alone, while /golive is armed); off by default"),
        # A member's /v21trade <market> draws the same PAPER card as /v21open.
        # The desk behind it (each admin's OWN Bitget key and book, off
        # unless ADMIN_V21_TRADE_ENABLED is set, `bot/core/v21_trade/flags.py`)
        # and its kill, resume and close are an admin's alone.
        ("v21trade", "v2.1 trade — /v21trade BTC draws a paper card for your own practice "
                     "book, the same one /v21open draws (the Bitget desk and its kill, "
                     "resume and close are an admin's alone); off by default"),
        ("emergency_stop", "stop everything (asks to confirm)"),
        ("pause", "pause trading (circuit breaker on)"),
        ("resume", "resume trading"),
        ("halt", "halt the engine"),
        ("reset", "reset the circuit breaker"),
        ("buy", "legacy — use /trade buy"),
        ("sell", "legacy — use /trade sell"),
    ]),
    ("🔎 Scan & analyse", "user", [
        ("scan", "scan the market for setups — /scan hyperliquid reads one venue's own list"),
        ("fullscan", "full scan of the whole universe"),
        ("v21", "live v2.1 signals now — the board, /v21 BTC one market, /v21 recipe the rules; "
                "places nothing"),
        ("deepscan", "deep scan with chart + candle patterns"),
        # Paper cards from the strategy lab's pattern feed. Off unless
        # PATTERN_SIGNALS_ENABLED is set; until then an admin preview.
        ("chartpatterns", "chart-pattern signals as paper cards — /chartpatterns <symbol>, "
                          "/chartpatterns alerts on; places nothing, off by default"),
        ("analyze", "deep-dive one coin — /analyze SOL"),
        ("quant", "statistical read — regime, volatility, Hurst, edge gate — /quant SOL 4h"),
        ("alpha", "daily alpha insight card"),
        ("research", "cited research dossier for a symbol"),
        ("token", "contract detective — /token 0x… [chain]"),
        # The two X-ray tools sat under "Guardian (operator)" while nothing at
        # all gated them; they read public chain data for any address and are
        # @guard("token") now, the contract detective's audience.
        ("approvals", "allowance X-ray — what can spend your tokens"),
        ("xray", "decode calldata before signing (read-only)"),
        ("memeplan", "meme-buy preflight (never trades) — /memeplan <mint> [usd]"),
        ("whynot", "why a trade was rejected"),
        ("squeeze", "volatility squeeze status"),
        ("sweep", "liquidity sweep detection"),
        ("pocretest", "4h volume-profile POC retest — /pocretest SOL"),
        ("pocshadow", "what the recorded POC-retest setups paid"),
        ("zones", "supply/demand zones"),
        ("momentum", "momentum scan"),
        ("dip", "dip scan"),
        ("scalp", "5m scalp scan"),
        ("limitscan", "Limit Entry Scanner now — its board and the limit it would rest, places nothing"),
        ("multitrend", "Multi-Symbol Momentum Trend now — each market's signal, places nothing"),
        ("altsweep", "ALT Sweep now — each alt's moving-average side, places nothing"),
        ("ethma", "ETH Moving-Average Trend now — its moving-average side, places nothing"),
        ("volrotation", "daily rotation now — the market it would hold, places nothing"),
        ("dailytrend", "daily trend sleeve now — the markets it would hold and their weights, places nothing"),
        ("intraday", "15m intraday scan"),
        ("swing", "4h swing scan"),
        ("stockscan", "tokenized US stock perps"),
        ("mode", "switch universe — solana / all / stocks"),
        ("session", "current trading session and its risk settings"),
    ]),
    ("🌍 Market context", "user", [
        ("macro", "macro backdrop and the next big event — /macro brief for the gate's posture"),
        ("eventrisk", "macro-event risk for one symbol — /eventrisk BTC"),
        ("news", "headline radar + alerts on your positions"),
        ("funding", "live funding rates across venues"),
        ("fundingscan", "annualized funding, multi-venue"),
        ("arb", "funding-arb paper tracker"),
        ("rwa", "tokenized real-world-asset radar"),
        ("fvb", "session-aware risk price for one tokenized equity — public signals, not advice"),
        ("etf", "US spot crypto ETF flows this week, as a picture, read-only"),
        ("spot", "spot pairs across venues and the spot/perp basis, read-only"),
        ("nft", "NFT collections by real 7-day volume, floor and volume, read-only"),
        ("airdrops", "airdrop and testnet radar — guided only, never farmed for you"),
        ("venue_router", "cheapest venue to hold a position by funding cost — /venue_router [BASE]"),
        ("meme_radar", "on-chain meme and AI-token snapshot with a safety read, read-only"),
    ]),
    ("💼 Portfolio & record", "user", [
        ("portfolio", "equity, positions and win rate"),
        ("performance", "your PnL and trade stats"),
        ("postmortem", "post-mortem of one closed trade — /postmortem [SYMBOL or trade id]"),
        ("networth", "cross-venue net worth snapshot"),
        ("exposure", "net per-asset exposure"),
        ("wallet", "your linked on-chain wallet, mirrored read-only — /wallet [chain]"),
        ("defi", "your Aave, Lido and Uniswap positions with liquidation risk, read-only"),
        ("replay", "what-if replay of every recorded agent trade at your stake — /replay [stake]"),
        ("letter", "the agent's letter for the last completed week, from the recorded data"),
        ("risk", "risk status and circuit breaker"),
        ("enforcing", "which controls would refuse a trade right now"),
        ("signals", "per-pair signal stats"),
        ("rejected", "signals risk turned down"),
        ("daily_report", "daily trading report"),
        ("classpf", "performance by asset class"),
        ("holdtime", "hold-time analytics"),
    ]),
    ("🔔 Alerts & notes", "user", [
        ("watch", "proactive alerts for this chat"),
        ("alerts", "anomaly alert scope and how often"),
        ("price_alert", "a price alert armed here and delivered here when it trips"),
        ("share", "save a note your agent can use"),
        ("mynotes", "the notes you've shared"),
        ("agent", "your agent's posture, in plain language"),
    ]),
    ("🧪 Research & tuning", "user", [
        ("backtest", "run a backtest"),
        ("walkforward", "walk-forward validation"),
        ("learn", "what the engine has learned"),
        ("optimize", "parameter optimization"),
        ("proposals", "pending tuning proposals"),
        ("playbook", "full system playbook briefing"),
        ("run", "run a named strategy preset"),
    ]),
    ("🧪 Research & tuning (operator)", "admin", [
        # Both were documented for everyone and admin-only in fact. /calibration
        # REFITS the confidence overlays every trade decision then uses, and
        # /montecarlo runs over engine.portfolio._history — the shared operator
        # book, not the caller's.
        ("montecarlo", "Monte Carlo risk simulation (operator book)"),
        ("calibration", "learning overlays and calibration — refit mutates them"),
        # It was "chart patterns the engine sees" under Scan, for everyone.
        # It is neither: it reads the learning store, every account's closes.
        ("patterns", "the learning store's closes by regime, with win rates and intervals"),
        ("sleeve", "xsmom + BTC regime paper sleeve — regime, weights, index vs BTC in percent, "
                   "drawdowns, skipped rebalances; places nothing"),
    ]),
    ("🛡 Guardian (operator)", "admin", [
        ("guardian", "the Guardian console"),
        ("twin", "portfolio digital twin — stress tests"),
        ("sentinel", "systemic risk sentinel"),
        ("escape", "emergency exit PLAN (read-only)"),
        ("policy", "intent compiler — authority envelope"),
        ("anchor", "ERC-8004 identity anchoring"),
        ("vault", "secret-protection status (names only)"),
        ("compliance", "restricted jurisdictions and the global consent ledger"),
        ("backup", "verifiable backups of critical state"),
        ("readiness", "is the learning loop validated enough to apply"),
        ("srb", "shadow restitution signals — a public signal, nothing is paid"),
        ("clawheuristics", "Claw Watch heuristics for your addresses, public signals, testnet, admin"),
        ("quarantine", "hidden tokens and NFTs the bot will not approve, transfer, or burn, plus a lookalike warning"),
        # --- Incident pack begin ---
        ("incidentpack", "read-only incident pack for one address and a time window, testnet, admin"),
        # --- Incident pack end ---
        ("sigdecode", "decode a signature request into public signals, not a verdict"),
    ]),
    ("🚦 Engine ops (operator)", "admin", [
        # MOVED FROM USER GROUPS. Each of these was documented for everyone
        # while its handler refused every non-admin — the catalogue was the
        # error, not the guard, because each one reads or mutates the SHARED
        # operator engine rather than the caller's own account:
        #   golive       flips RUNTIME.live_mode + the global compliance profile
        #   liveclose    closes on the operator executor when per-user live is off
        #   autoconfirm  sets the global auto-confirm threshold
        #   forcescan    clears the shared pending ideas and bypasses cooldown
        #   equitycurve  the shared risk engine's breaker state
        #   journal      engine.journal — the operator account's trades
        #   strategy     the global router's regime + vol state
        #   crossasset   admin-gated in the handler; market-wide, but widening
        #                access is a product call, not an audit fix
        ("golive", "enable live trading (double confirmation)"),
        ("liveclose", "close one live position — /liveclose <id>"),
        ("autoconfirm", "view or set the auto-confirm threshold"),
        ("forcescan", "scan now, bypassing cooldown"),
        ("equitycurve", "equity-curve breaker status"),
        ("journal", "weekly trade journal (operator account)"),
        ("strategy", "active strategy and regime routing"),
        ("crossasset", "cross-asset correlation context"),
        ("gates", "per-gate pass/fail telemetry"),
        ("flags", "deep-audit opt-in flags"),
        ("t2c", "wstETH exit-duration cap and LTV signal"),
        ("cgc", "conservation-brake windows, testnet, read-only"),
        ("rxb", "recursion look-through for an admin, ratios only"),
        ("shadow", "counterfactual shadow book — /shadow ladder and /shadow bounds for what "
                   "the size controls would have done"),
        ("audit", "nightly self-audit report"),
        ("parity", "live ↔ backtest parity"),
        ("duplicates", "closes booked twice across the operator's books"),
        ("attribution", "which indicators drive wins"),
        ("slippage", "slippage statistics"),
        ("accounts", "risk snapshot per account"),
        ("closeall", "flatten every open position"),
        ("drawdownlimit", "override the drawdown limit"),
        ("leverage", "the standard leverage"),
        ("venue", "show or switch the trading venue"),
    ]),
    ("👥 Users & access (operator)", "admin", [
        ("users", "list registered users"),
        ("approve", "approve a user"),
        ("revoke", "revoke a user"),
        ("grant_live", "allow a user to trade live"),
        ("revoke_live", "restrict a user to paper"),
        ("set_tier", "change a user's tier"),
        ("setcap", "cap a user's margin"),
        ("weblive", "web live-trading readiness"),
        ("broadcast", "message all marketing channels"),
        ("channel", "manage channel auto-posting"),
    ]),
    ("🧠 LLM & yield (operator)", "admin", [
        ("llmstatus", "current LLM provider and key fingerprint"),
        ("llmtiers", "multi-tier routing configuration"),
        ("llmab", "LLM shadow A/B report"),
        ("llmreset", "revert to .env LLM settings"),
        ("setllm", "switch LLM provider at runtime"),
        ("settier", "per-tier LLM routing"),
        ("ultra", "ULTRA admin routing"),
        ("setexchange", "set the operator's exchange keys, vault-only — bitget, bybit, bingx"),
        ("setgateway", "repair the web gateway secret"),
        ("setsigner", "set the on-chain signing key (encrypted)"),
        ("yield", "idle-asset yield radar (read-only)"),
        ("idleyield", "cross-source best-rate scan"),
        # /stake and /unstake move real money on a linked Bitget Earn account
        # and there is no paper Earn, so under the owner's rule (ordinary
        # users paper trade) they are admin-only and listed for admins only.
        ("stake", "put your linked Bitget's idle stables into flexible Earn — nothing moves until Confirm"),
        ("unstake", "redeem your flexible Earn back to trading margin — button-confirmed"),
        ("hrc", "Hyperliquid USDC borrow-rate caps — utilization and rate, admin"),
        ("clawwatch", "Claw Watch — register an address, advisory alerts, unsigned revokes, admin"),
        ("fees", "builder caps and fees paid on one Hyperliquid address, read-only"),
        ("hlwatch", "Hyperliquid account watch for Claw Watch — agents, builder fees, "
                    "withdrawals and sudden position changes, advisory, read-only"),
        # It was "trading costs breakdown" under Portfolio, for everyone. It
        # is neither: the deployment's model and API spend, the operator's.
        ("costs", "today's model and API spend against the daily budget"),
    ]),
]


def all_entries() -> Dict[str, Tuple[str, str, str]]:
    """command -> (group title, audience, description)."""
    out: Dict[str, Tuple[str, str, str]] = {}
    for title, audience, entries in GROUPS:
        for name, desc in entries:
            out[name] = (title, audience, desc)
    return out


def help_sections(is_admin: bool = False) -> List[Tuple[str, List[Tuple[str, str]]]]:
    """The groups this caller can actually use.

    Operator-only groups are hidden from normal users on purpose: a command
    you are refused is indistinguishable from a command that is broken, and
    that confusion is most of why the surface felt untrustworthy.
    """
    return [(title, entries) for title, audience, entries in GROUPS
            if is_admin or audience == "user"]


#: The ten commands /help opens on, in the order a newcomer reaches them: the
#: three taps of the first minute (/start, /v21, /watch), the everyday reads
#: and the one trade command, then the dashboard and the language. Everything
#: else is one tap away behind More (`render_help`), so /help stopped being a
#: wall of 116 lines without hiding any of them.
#:
#: Each row carries the permission its command's own gate asks (None: no
#: gate), so a caller is never offered a command their role refuses -- a
#: viewer does not hold `trade` or `analyze`. The column is a copy of what the
#: gates say, so it is pinned to them: tests/test_the_first_minute_is_three_taps.py
#: reads each command's `@guard(...)` or inline `_guard` from source and fails
#: when this row and the gate disagree.
TOP_COMMANDS: Tuple[Tuple[str, Optional[str]], ...] = (
    ("start", None),
    ("v21", "scan"),
    ("watch", "scan"),
    ("scan", "scan"),
    ("analyze", "analyze"),
    ("trade", "trade"),
    ("portfolio", "portfolio"),
    ("macro", "macro"),
    ("dashboard", "dashboard"),
    ("lang", "lang"),
)


def render_top(lang: str = "en",
               allowed: Callable[[str], bool] = lambda _permission: True) -> List[str]:
    """The /help lines for the TOP_COMMANDS the caller may run.

    In the catalogue's own words, localized per item exactly as `render_help`
    localizes them, so a top line and its line behind More never disagree.
    `allowed` answers whether the caller holds a permission.
    """
    catalogued = all_entries()
    lines: List[str] = []
    for name, permission in TOP_COMMANDS:
        if permission is not None and not allowed(permission):
            continue
        title, _audience, desc = catalogued[name]
        lines.append(f"/{name} — {_localize(title, name, desc, lang)[1]}")
    return lines


# The other twelve dictionary languages: one file each, {"groups": {title:
# text}, "desc": {command: text}, "menu": {command: text}}. Traditional
# Chinese stays inline above, where its tests read it.
LOCALES_DIR = Path(__file__).with_name("command_catalog_locales")


@functools.lru_cache(maxsize=32)
def _locale(lang: str) -> dict:
    """The catalogue's strings in `lang`, or {} — a missing or unreadable
    file means English per item, never a blank line or an import error."""
    try:
        data = json.loads((LOCALES_DIR / f"{lang}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def menu_desc(name: str, lang: str) -> Optional[str]:
    """The "/" menu line for a command in `lang`, or None when the locale has
    none — the caller keeps its English line rather than blanking the row."""
    text = _locale(lang).get("menu", {}).get(name)
    return text if isinstance(text, str) and text.strip() else None


def _localize(title: str, name: str, desc: str, lang: str) -> Tuple[str, str]:
    """(title, description) in `lang`, falling back to English per-item.

    Partial coverage is safe by construction: an untranslated command shows
    its English description rather than a blank line.
    """
    if lang == "zh":
        return GROUP_TITLES_ZH.get(title, title), DESC_ZH.get(name, desc)
    if lang and lang != "en":
        loc = _locale(lang)
        return (loc.get("groups", {}).get(title, title),
                loc.get("desc", {}).get(name, desc))
    return title, desc


def render_help(is_admin: bool = False, *, per_message: int = 3400,
                lang: str = "en") -> List[str]:
    """Render /help as one or more Telegram-sized HTML messages.

    Telegram hard-caps a message at 4096 characters and the full operator
    reference is far longer, so this splits on GROUP boundaries — a group is
    never torn across two messages.
    """
    chunks: List[str] = []
    buf = ""
    for title, entries in help_sections(is_admin):
        shown_title = _localize(title, "", "", lang)[0]
        block = f"\n<b>{shown_title}</b>\n" + "\n".join(
            f"  /{name} — {_localize(title, name, desc, lang)[1]}"
            for name, desc in entries) + "\n"
        if buf and len(buf) + len(block) > per_message:
            chunks.append(buf.rstrip())
            buf = ""
        buf += block
    if buf.strip():
        chunks.append(buf.rstrip())
    return chunks


# Short keywords for "/help trading" style deep-dives. A wall of 125 commands
# is unreadable even when grouped, so the caller can ask for one section.
GROUP_KEYS: Dict[str, str] = {
    "start": "🚀 Start here",
    "trade": "📈 Trading",
    "trading": "📈 Trading",
    "scan": "🔎 Scan & analyse",
    "analyse": "🔎 Scan & analyse",
    "analyze": "🔎 Scan & analyse",
    "market": "🌍 Market context",
    "macro": "🌍 Market context",
    "portfolio": "💼 Portfolio & record",
    "record": "💼 Portfolio & record",
    "alerts": "🔔 Alerts & notes",
    "notes": "🔔 Alerts & notes",
    "research": "🧪 Research & tuning",
    "tuning": "🧪 Research & tuning",
    "guardian": "🛡 Guardian (operator)",
    "ops": "🚦 Engine ops (operator)",
    "engine": "🚦 Engine ops (operator)",
    "users": "👥 Users & access (operator)",
    "access": "👥 Users & access (operator)",
    "llm": "🧠 LLM & yield (operator)",
    "yield": "🧠 LLM & yield (operator)",
}


def render_group(keyword: str, is_admin: bool = False, lang: str = "en") -> str:
    """One group's commands, or an honest miss listing what CAN be asked for.

    Never silently returns nothing: an unrecognised keyword — or an operator
    group a normal user asked for — answers with the sections they can
    actually browse.
    """
    key = (keyword or "").strip().lower().lstrip("/")
    title = GROUP_KEYS.get(key)
    visible = dict(help_sections(is_admin))
    if title and title in visible:
        body = "\n".join(f"  /{n} — {_localize(title, n, d, lang)[1]}"
                         for n, d in visible[title])
        return f"<b>{_localize(title, '', '', lang)[0]}</b>\n{body}"
    offer = ", ".join(sorted({
        k for k, v in GROUP_KEYS.items() if v in visible
    }))
    head = (f"No <b>{key}</b> section." if key else "Which section?")
    return f"{head}\nTry: {offer}\n\nOr /help for everything."


# ── Traditional Chinese ───────────────────────────────────────────────────
# The bot spoke en/zh first, so an English-only /help would have handed
# Chinese users a wall of 125 English lines — a regression dressed as a
# feature. Group titles and descriptions are translated here; the twelve
# languages added later live in command_catalog_locales/ and are pinned
# complete by tests/test_i18n_locales.py. Anything missing falls back to
# English rather than rendering blank, so partial coverage is safe.
GROUP_TITLES_ZH: Dict[str, str] = {
    "🚀 Start here": "🚀 從這裡開始",
    "📈 Trading": "📈 交易",
    "🔎 Scan & analyse": "🔎 掃描與分析",
    "🌍 Market context": "🌍 市場背景",
    "💼 Portfolio & record": "💼 投資組合與紀錄",
    "🔔 Alerts & notes": "🔔 提醒與筆記",
    "🧪 Research & tuning": "🧪 研究與調校",
    "🧪 Research & tuning (operator)": "🧪 研究與調校（操作員）",
    "🛡 Guardian (operator)": "🛡 Guardian（操作員）",
    "🚦 Engine ops (operator)": "🚦 引擎營運（操作員）",
    "👥 Users & access (operator)": "👥 使用者與權限（操作員）",
    "🧠 LLM & yield (operator)": "🧠 LLM 與收益（操作員）",
}

DESC_ZH: Dict[str, str] = {
    "chartpatterns": ("圖形型態訊號，以紙上卡片呈現 — /chartpatterns <symbol>、/chartpatterns alerts on；"
                      "不下任何單，預設關閉"),
    "start": "註冊並查看目前狀態", "help": "本指令總覽", "dashboard": "開啟網頁儀表板",
    "link": "將此 Telegram 連結到你的網站帳戶 — /link <token>",
    "unlink": "解除此 Telegram 與網站帳戶的連結",
    "me": "你的帳戶：電郵、方案與設定", "tier": "你的等級與各等級包含的功能",
    "upgrade": "取得 Pro 或 Elite：各自在此增加什麼，以及如何取得",
    "sync": "說明儀表板為何不需推送 — 它載入時會直接讀取你的帳號",
    "duel": "搶在代理之前判斷行情 — 免費、無賭注",
    "leaderboard": "已驗證排行榜 — 僅比率與次數，可重新驗算",
    "strategies": "官方 Top-10 策略登錄冊 — 來自 register.json 的狀態卡（唯讀）",
    "arena": "模擬競技場 — 賽季排名與即時成交紀錄",
    "connect": "連結你自己的交易所帳戶", "exchange": "你的帳戶連結狀態（永不顯示金鑰）",
    "disconnect": "移除已連結的憑證",
    "linkwallet": "連結 Solana 錢包（唯讀）以取得 $RCLAW 等級權限",
    "rclaw": "$RCLAW 代幣：鑄造地址、供應量、鎖倉與多簽",
    "lang": "切換語言", "version": "機器人版本與模式",
    "health": "系統健康狀態", "status": "引擎目前狀態",
    "trade": "下單 — /trade buy SOL 71.42 sl 70.05 tp 76.42", "paper": "用虛擬資金無風險練習",
    "paper_reset": "解除模擬回撤鎖定 — 把你自己（無持倉）模擬帳本的高點重設為目前餘額；不影響任何實盤",
    "golive": "啟用實盤交易（需二次確認）", "open_positions": "你的持倉",
    "positions": "你的持倉（等同 /open_positions）",
    "livepositions": "交易所實盤持倉與掛單", "orders": "你的掛單",
    "liveclose": "平掉一筆實盤持倉 — /liveclose <id>", "latest_signal": "待處理訊號與操作按鈕",
    "autoconfirm": "查看或設定自動確認門檻", "emergency_stop": "緊急停止（會先確認）",
    "pause": "暫停交易（啟動熔斷）", "resume": "恢復交易", "halt": "停止引擎",
    "reset": "重設熔斷器", "buy": "舊指令 — 請用 /trade buy", "sell": "舊指令 — 請用 /trade sell",
    "scan": "掃描市場尋找機會 — /scan hyperliquid 讀取單一交易所自己的清單",
    "fullscan": "完整掃描整個交易宇宙", "deepscan": "含形態的深度掃描",
    "v21": "實盤 v2.1 訊號：看板、/v21 BTC 單一市場、/v21 recipe 規則（不下單）",
    "v21trade": ("v2.1 交易 — /v21trade BTC 產生與 /v21open 相同的模擬確認卡，成交在你自己的模擬帳本"
                 "（Bitget 交易台及其 kill、resume、close 僅限管理員）；預設關閉"),
    "v21open": ("以模擬方式開啟一筆 v2.1 訊號 — /v21open BTC 產生確認卡；按 Confirm 經機器人自己的確認與檢查，"
                "成交在你自己的模擬帳本（LIVE 卡僅限管理員，且需 /golive 啟用）；預設關閉"),
    "quant": "統計解讀 — 市場狀態、波動率、Hurst、優勢門檻 — /quant SOL 4h",
    "forcescan": "立即掃描，略過冷卻", "analyze": "深入分析單一幣種 — /analyze SOL",
    "alpha": "每日 alpha 洞察卡", "research": "附出處的研究報告", "whynot": "為何某筆交易被拒",
    "token": "合約偵查 — /token 0x… [鏈]",
    "memeplan": "迷因幣買入預檢（絕不下單）— /memeplan <mint> [usd]",
    "patterns": "學習庫依市場狀態分組的平倉結果，附勝率與區間",
    "sleeve": "截面動量 + BTC 狀態閘門的紙上策略袖：狀態、權重、相對 BTC 的百分比、回撤、略過的再平衡；不下單",
    "squeeze": "波動壓縮狀態", "sweep": "流動性掃蕩偵測",
    "pocretest": "4 小時成交量分布 POC 回測 — /pocretest SOL",
    "pocshadow": "已記錄的 POC 回測設定實際賺賠",
    "zones": "供需區", "momentum": "動能掃描", "dip": "回調掃描", "scalp": "5 分鐘短打掃描",
    "limitscan": "限價進場掃描：當前盤面與擬掛限價（不下單）",
    "multitrend": "多幣動能趨勢：各市場當前訊號（不下單）",
    "altsweep": "山寨掃描：各幣均線方向（不下單）",
    "ethma": "ETH 均線趨勢：均線方向（不下單）",
    "volrotation": "日線輪動：當前會持有的市場（不下單）",
    "dailytrend": "日線趨勢：當前會持有的市場與權重（不下單）",
    "intraday": "15 分鐘日內掃描", "swing": "4 小時波段掃描", "stockscan": "美股代幣化永續",
    "mode": "切換範圍 — solana / all / stocks", "session": "目前交易時段與風險設定",
    "macro": "宏觀背景與下一個重大事件 — /macro brief 看宏觀閘門的姿態", "news": "頭條雷達與持倉提醒",
    "eventrisk": "單一標的的宏觀事件風險 — /eventrisk BTC",
    "funding": "跨交易所即時資金費率", "fundingscan": "年化資金費率，多交易所",
    "arb": "資金費率套利模擬追蹤",
    "arbpair": "在你已連結的交易所試算 delta 中性資金費率配對 — /arbpair BTC [usd]；只提案，絕不下單",
    "rwa": "代幣化實體資產雷達",
    "fvb": "單一代幣化股票的時段風險價——公開訊號，不是建議",
    "crossasset": "跨資產相關性背景",
    "cgc": "守恒制動的時間窗，僅測試網，唯讀",
    "etf": "美國現貨加密 ETF 本週資金流（圖卡，唯讀）",
    "spot": "跨交易所現貨交易對與現貨/永續基差（唯讀）",
    "nft": "依真實 7 日成交量排序的 NFT 系列：地板價與成交量（唯讀）",
    "airdrops": "空投與測試網雷達——僅提供指引，絕不代你刷任務",
    "venue_router": "依資金費率成本找最便宜的持倉交易所 — /venue_router [幣種]",
    "meme_radar": "鏈上迷因與 AI 代幣快照，附安全判讀（唯讀）",
    "wallet": "你已連結的鏈上錢包，唯讀鏡像 — /wallet [鏈]",
    "defi": "你的 Aave、Lido 與 Uniswap 部位及清算風險（唯讀）",
    "replay": "以你的本金重播每一筆已記錄的代理交易 — /replay [本金]",
    "letter": "上一個完整週的代理週報，來自已記錄的資料",
    "portfolio": "權益、持倉與勝率", "performance": "你的損益與交易統計", "postmortem": "單筆已平倉交易的覆盤",
    "networth": "跨平台淨資產快照", "exposure": "各資產淨曝險", "risk": "風險狀態與熔斷器",
    "enforcing": "目前哪些控制會攔下一筆交易",
    "signals": "各交易對訊號統計", "rejected": "被風控攔下的訊號", "journal": "每週交易日誌",
    "daily_report": "每日交易報告", "classpf": "依資產類別的績效", "holdtime": "持倉時間分析",
    "equitycurve": "權益曲線熔斷狀態", "costs": "今日模型與 API 支出對照每日預算",
    "watch": "為此對話開啟主動提醒", "alerts": "異常警報範圍與頻率",
    "price_alert": "在此設定價格提醒，觸發時會傳到這裡", "share": "儲存一則代理可參考的筆記",
    "mynotes": "你分享過的筆記", "agent": "用白話說明你的代理狀態",
    "backtest": "執行回測", "walkforward": "前進式驗證", "montecarlo": "蒙地卡羅風險模擬",
    "calibration": "學習疊加與校準", "learn": "引擎學到了什麼", "optimize": "參數最佳化",
    "proposals": "待處理的調校提案", "strategy": "當前策略與市況路由",
    "playbook": "完整系統戰術簡報", "run": "執行指定策略預設", "mystrategy": "選擇你的機器人採用哪個策略預設",
    "venues": "選擇你已連接的哪些交易所實際下單",
    "guardian": "Guardian 主控台", "twin": "投資組合數位孿生 — 壓力測試",
    "sentinel": "系統性風險哨兵", "escape": "緊急退場計畫（唯讀）",
    "approvals": "授權額度 X 光——誰能動用你的代幣", "xray": "簽名前解讀 calldata（唯讀）",
    "policy": "意圖編譯器 — 授權範圍", "anchor": "ERC-8004 身分錨定",
    "vault": "機密保護狀態（僅名稱）", "backup": "關鍵狀態的可驗證備份",
    "compliance": "受限司法管轄區與全域同意帳本",
    "readiness": "學習迴路是否已驗證到可套用",
    "gates": "各關卡通過/失敗遙測", "flags": "深度稽核選用旗標",
    "t2c": "wstETH 退出時長的上限與質押率訊號",
    "rxb": "遞迴穿透讀數，僅管理員，只給比率",
    "shadow": "反事實影子帳本 — /shadow ladder 與 /shadow bounds 看倉位控制本來會怎麼做",
    "srb": "影子償付訊號——公開訊號，不支付",
    "clawheuristics": "Claw Watch 啟發式——你的地址上的公開鏈上訊號，測試網，僅管理員",
    "quarantine": "被隱藏的代幣與 NFT：機器人不會授權、轉出或銷毀，並在地址相似時警告",
    "sigdecode": "把簽名請求解讀成公開訊號，不是判決",
    "audit": "每夜自我稽核報告", "parity": "實盤 ↔ 回測一致性", "attribution": "哪些指標帶來獲利",
    "duplicates": "營運者帳本間被記兩次的平倉",
    "slippage": "滑價統計", "accounts": "各帳戶風險快照", "closeall": "平掉所有持倉",
    "drawdownlimit": "覆寫回撤上限", "leverage": "標準槓桿", "venue": "顯示或切換交易場所",
    "livebalance": "交易所實際餘額",
    "users": "列出已註冊使用者", "approve": "核准使用者", "revoke": "撤銷使用者",
    "grant_live": "允許使用者實盤交易", "revoke_live": "限制使用者僅可模擬",
    "set_tier": "變更使用者等級", "setcap": "限制使用者保證金", "weblive": "網頁實盤就緒狀態",
    "broadcast": "發送訊息到所有行銷頻道", "channel": "管理頻道自動發文",
    "llmstatus": "目前 LLM 供應商與金鑰指紋", "llmtiers": "多層路由設定",
    "llmab": "LLM 影子 A/B 報告", "llmreset": "還原為 .env 的 LLM 設定",
    "setllm": "執行時切換 LLM 供應商", "settier": "各層級 LLM 路由", "ultra": "ULTRA 管理路由",
    "setexchange": "設定營運者交易所金鑰，只存保險庫——bitget、bybit、bingx",
    "setgateway": "修復網頁閘道密鑰",
    "setsigner": "設定鏈上簽章金鑰（加密儲存）",
    "yield": "閒置資產收益雷達（唯讀）", "idleyield": "跨來源最佳利率掃描",
    "hrc": "Hyperliquid USDC 借款利率上限——利用率與利率，僅管理員",
    "clawwatch": "Claw Watch——登記地址、僅供參考的提醒，以及未簽名的撤銷交易，僅管理員",
    "fees": "單一 Hyperliquid 地址的 builder 上限與已付費用，唯讀",
    "hlwatch": "Claw Watch 的 Hyperliquid 帳戶監看——代理人、builder 費、提款與突然的倉位變化，僅供參考，唯讀",
    "stake": "把你已連結 Bitget 帳戶的閒置穩定幣投入活期 Earn——計畫卡，按下確認前不動任何資金",
    "unstake": "把你的活期 Earn 贖回為交易保證金——按鈕確認",
    # --- Incident pack begin ---
    "incidentpack": "單一地址與時間窗的唯讀事件包，僅測試網，僅管理員",
    # --- Incident pack end ---
}
