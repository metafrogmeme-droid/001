"""
The bot's own words, in the languages the website offers.

Usage:
    from bot.utils.i18n import t

    # Get translated string
    msg = t("welcome", lang)          # the user's language, English if unknown
    msg = t("welcome", lang, name="Trader")  # with placeholders

English and Traditional Chinese live inline below, as they always have (the
zh table carries a Simplified-character guard in tests). The other twelve
languages live one file each under ``locales/<code>.json`` — the same
fourteen the web interface offers, in the same order, and
``tests/test_i18n_locales.py`` pins the two lists to each other so a
language cannot exist on one surface and not the other. Every key exists in
every language; a locale file that cannot be read falls back to English per
item at runtime and fails the suite, never renders a blank.
"""

import json
import logging
from pathlib import Path
from typing import Optional

_log = logging.getLogger(__name__)

# Default language
DEFAULT_LANG = "en"
# Code -> native name, in the order the web switcher lists them
# (app/public/js/i18n.js LANGS). Telegram's `/lang` keyboard is built from it.
SUPPORTED_LANGS = {
    "en": "English", "es": "Español", "zh": "繁體中文", "pt": "Português",
    "fr": "Français", "de": "Deutsch", "nl": "Nederlands", "ja": "日本語",
    "ko": "한국어", "ru": "Русский", "tr": "Türkçe", "it": "Italiano",
    "hi": "हिन्दी", "ar": "العربية",
}
# Languages whose strings are inline in this file rather than in locales/.
_INLINE_LANGS = ("en", "zh")

# ═══════════════════════════════════════════════════════════
#  TRANSLATIONS
#  Each key maps to {"en": "...", "zh": "..."}
#  Use {placeholder} for dynamic values
# ═══════════════════════════════════════════════════════════

_STRINGS: dict[str, dict[str, str]] = {
    # ── /start ──
    "welcome_pending": {
        "en": (
            "<b>Hey {name}!</b>\n\n"
            "I'm RUNECLAW, your AI trading assistant.\n"
            "I scan the market, find setups, and manage risk for you.\n\n"
            "Your account is pending approval.\n"
            "ID: <code>{tg_id}</code>\n\n"
            "An admin will get you set up soon.\n"
            "Once approved, just chat with me like normal."
        ),
        "zh": (
            "<b>嗨 {name}！</b>\n\n"
            "我是 RUNECLAW，你的 AI 交易助手。\n"
            "我會掃描市場、尋找交易機會，並為你管理風險。\n\n"
            "你的帳號正在等待審核。\n"
            "ID: <code>{tg_id}</code>\n\n"
            "管理員會盡快為你設定。\n"
            "審核通過後，直接跟我對話就行了。"
        ),
    },
    # ── Registration / admission ──
    # Every string below replaced one that asserted something the code had just
    # contradicted: "I don't recognize you yet" sent AFTER register() created
    # the record, "wait for approval" on a bot with no approval step, and
    # "locked to its configured operator" with no way to ask. See
    # bot/formatters/onboarding.py for which one is picked when.
    "reg_welcome_ready": {
        "en": (
            "<b>Welcome, {name}.</b>\n\n"
            "I'm RUNECLAW — I scan the market, size the risk, and talk you "
            "through trades.\n\n"
            "✅ You're registered. Nothing to wait for.\n"
            "Your ID: <code>{tg_id}</code>\n\n"
            "<b>Start here:</b> /start for your dashboard - /scan for setups - "
            "/help for everything else.\n"
            "Or just tell me what you want in plain language."
        ),
        "zh": (
            "<b>歡迎，{name}。</b>\n\n"
            "我是 RUNECLAW — 我會掃描市場、評估風險，並陪你走完每一筆交易。\n\n"
            "✅ 你已完成註冊，不需要等待任何審核。\n"
            "你的 ID: <code>{tg_id}</code>\n\n"
            "<b>從這裡開始：</b>/start 查看儀表板 - /scan 尋找機會 - /help 看全部指令。\n"
            "或直接用日常語言告訴我你想做什麼。"
        ),
    },
    "reg_welcome_needs_approval": {
        "en": (
            "<b>Welcome, {name}.</b>\n\n"
            "I'm RUNECLAW — an AI trading assistant.\n\n"
            "\U0001f4dd You're on the list. This bot admits people by hand, so "
            "the operator has to let you in before the commands unlock.\n"
            "Your ID: <code>{tg_id}</code>\n\n"
            "{next_step}"
        ),
        "zh": (
            "<b>歡迎，{name}。</b>\n\n"
            "我是 RUNECLAW — 一個 AI 交易助理。\n\n"
            "\U0001f4dd 你已在名單上。這個機器人採人工放行，需要操作員先讓你進來，"
            "指令才會解鎖。\n"
            "你的 ID: <code>{tg_id}</code>\n\n"
            "{next_step}"
        ),
    },
    "reg_notified_wait": {
        "en": ("I've told the operator. You'll get a message here the moment "
               "you're in — nothing else for you to do."),
        "zh": "我已經通知操作員了。一旦放行，你會在這裡收到訊息，你不需要再做任何事。",
    },
    "reg_ask_operator": {
        "en": ("Ask whoever runs this bot to approve you — they run "
               "<code>/approve {tg_id}</code>."),
        "zh": "請聯絡這個機器人的管理者為你放行 — 他們執行 <code>/approve {tg_id}</code> 即可。",
    },
    "reg_access_denied": {
        "en": (
            "\U0001f512 <b>Not approved yet</b>\n\n"
            "This bot admits people by hand, and you're not through yet — so "
            "that command is locked, not broken.\n"
            "Your ID: <code>{tg_id}</code>\n\n"
            "{next_step}"
        ),
        "zh": (
            "\U0001f512 <b>尚未通過審核</b>\n\n"
            "這個機器人採人工放行，你還沒被放行 — 所以這個指令是被鎖住，不是壞掉。\n"
            "你的 ID: <code>{tg_id}</code>\n\n"
            "{next_step}"
        ),
    },
    "reg_session_expired": {
        "en": (
            "⏳ <b>Session expired</b>\n\n"
            "<code>/{command}</code> can move money, so it locks after 24 hours "
            "of quiet. Your role is fine — the session isn't.\n\n"
            "Send /start, then run it again. That's the whole fix."
        ),
        "zh": (
            "⏳ <b>工作階段已逾時</b>\n\n"
            "<code>/{command}</code> 會動到資金，因此閒置 24 小時後會自動上鎖。"
            "你的角色沒有問題，是工作階段過期了。\n\n"
            "送出 /start，然後再執行一次即可。"
        ),
    },
    "reg_role_denied": {
        "en": (
            "\U0001f512 <b>Not on your account</b>\n\n"
            "<code>/{command}</code> needs a higher role than <code>{role}</code>.\n\n"
            "/help lists everything you can use right now."
        ),
        "zh": (
            "\U0001f512 <b>你的帳號沒有這項功能</b>\n\n"
            "<code>/{command}</code> 需要比 <code>{role}</code> 更高的角色權限。\n\n"
            "/help 會列出你現在可以使用的所有功能。"
        ),
    },
    "reg_admin_request": {
        "en": (
            "\U0001f6ce️ <b>Access request</b>\n\n"
            "<b>{name}</b> (<code>{tg_id}</code>) tried to use the bot and was "
            "turned away by the allowlist.\n\n"
            "Approve below, or run <code>/approve {tg_id}</code>.\n"
            "<i>Approval grants bot access on PAPER only — live trading is a "
            "separate permission it does not grant.</i>"
        ),
        "zh": (
            "\U0001f6ce️ <b>存取申請</b>\n\n"
            "<b>{name}</b>（<code>{tg_id}</code>）嘗試使用機器人，但被白名單擋下。\n\n"
            "可直接按下方按鈕，或執行 <code>/approve {tg_id}</code>。\n"
            "<i>放行只會給予「模擬倉」的機器人存取權；實盤交易是另一項權限，放行不會授予。</i>"
        ),
    },
    "reg_admin_approve_button": {"en": "✅ Approve as trader", "zh": "✅ 放行為交易者"},
    # ── the chat's own chrome around a model answer ──
    # The model replies in the user's language; these are what the CHAT says
    # when there is no model answer, and the phrase it shows while thinking.
    # The English texts are byte-identical to the literals the handler's
    # source scans pin (tests/test_llm_failures_reach_the_operator.py,
    # tests/test_audit_compliance_fixes.py), because the handler passes them
    # as the English default — one wording, read from either place.
    "chat_no_model_admin": {
        "en": ("The live AI model isn't connected yet — run /setllm to add "
               "a provider. Meanwhile I can still answer the basics: what "
               "RUNECLAW is, how it manages risk, leverage, liquidity "
               "sweeps, and which exchanges are supported."),
        "zh": ("即時 AI 模型尚未連接 — 執行 /setllm 加入供應商。在此之前我仍能回答"
               "基本問題：RUNECLAW 是什麼、它如何管理風險、槓桿、流動性掃蕩，以及"
               "支援哪些交易所。"),
    },
    # The failure messages below end with what still works, and that is the
    # SURFACE's own (`chat_runtime.fallback_door`, from `LINK_DOOR`): they
    # used to name /scan, /positions and /llmstatus to every reader, on a web
    # chat that runs no slash command and to visitors with no account, and
    # to tell everyone "your key and endpoint are fine" about a key only the
    # operator gave. The call site appends the door; these hold no door.
    "chat_budget_exhausted": {
        "en": "I've used up today's AI budget — try again tomorrow.",
        "zh": "今天的 AI 預算已用完 — 明天再試。",
    },
    "chat_share_exhausted": {
        "en": ("Chat has used its share of today's AI budget — try again "
               "tomorrow. Trade analysis keeps the rest."),
        "zh": "聊天已用完今天 AI 預算中屬於它的份額 — 明天再試。其餘預算留給交易分析。",
    },
    # Chat's own dollar cap, two ways: whether trade analysis has a cap of
    # its own decides which sentence is true (`chat_own_budget_exhausted` when
    # it does). The call site holds the same English.
    "chat_own_budget_exhausted": {
        "en": ("Chat has used its own dollar budget for today — try again "
               "tomorrow. Trade analysis is on a separate cap."),
        "zh": "聊天已用完今天它自己的美元預算 — 明天再試。交易分析有另一個上限。",
    },
    "chat_own_budget_exhausted_shared": {
        "en": ("Chat has used its own dollar budget for today — try again "
               "tomorrow. Trade analysis has no cap of its own and counts "
               "against the daily total, chat's spend included."),
        "zh": ("聊天已用完今天它自己的美元預算 — 明天再試。"
               "交易分析沒有自己的上限，計入每日總額，其中也包括聊天的花費。"),
    },
    "chat_deadline": {
        "en": ("I stopped waiting before any model answered — that's a "
               "timeout on my side, not an answer, and nothing was analyzed. "
               "Try again in a moment."),
        "zh": ("我在任何模型回答之前就停止等待了 — 這是我這邊的逾時，不是答案，"
               "也沒有任何東西被分析。請稍後再試。"),
    },
    "chat_empty_completions": {
        "en": ("The model answered but returned nothing — every provider "
               "came back empty, which is a model or prompt problem rather "
               "than a connection one."),
        "zh": ("模型有回應但沒有內容 — 每個供應商都回傳空白，這是模型或提示的問題，"
               "而非連線問題。"),
    },
    # What still works, per surface (`LINK_DOOR[surface]["fallback"]`). The
    # web's example sentences stay in ENGLISH in every translation, for the
    # reason `chat_public_fallback` gives below: the router that answers them
    # reads English patterns, so a translated example is a door that does
    # not open.
    "chat_door_commands": {
        "en": ("Specific commands such as /scan and /positions still work: "
               "they do not use this chat's model."),
        "zh": "/scan、/positions 等指令仍可使用：它們不使用這個聊天的模型。",
    },
    "chat_door_words": {
        "en": ("Asking in words for a specific read, such as “scan BTC” or "
               "“my positions”, still works: those do not use this chat's "
               "model."),
        "zh": ("用文字要求特定的讀數，例如 “scan BTC” 或 “my positions”（英文），"
               "仍然可用：這不使用這個聊天的模型。"),
    },
    "chat_door_public": {
        "en": ("Signing in (free) opens the scanner, which does not use this "
               "chat's model."),
        "zh": "免費登入即可使用掃描器，它不使用這個聊天的模型。",
    },
    # The operator's half of an empty reply (`LINK_DOOR["telegram"]
    # ["diagnose"]`): every provider asked returned without an error, which is
    # what can be said about the keys, and it is said only to the operator,
    # whose keys they are.
    "chat_empty_operator_note": {
        "en": ("Every provider asked took its key and answered, so the keys "
               "and endpoints are not the fault; /llmstatus shows the last "
               "error."),
        "zh": ("每個被詢問的供應商都接受了金鑰並回應，所以問題不在金鑰與端點；"
               "/llmstatus 會顯示最近的錯誤。"),
    },
    "chat_unavailable": {
        "en": ("I'm having trouble thinking right now — the AI is temporarily "
               "unavailable. Try again in a minute."),
        "zh": "我現在有點想不清楚 — AI 暫時無法使用。請一分鐘後再試。",
    },
    # Nobody was asked: every chat endpoint failed recently and is paused
    # (`bot/llm/endpoint_health.py`). `{minutes}` is the soonest retry,
    # rounded up, so the reader is told when, not "in a minute".
    "chat_all_paused": {
        "en": ("No model can answer right now: every model this chat uses "
               "failed recently, so I've paused them and will try again in "
               "about {minutes} min. Nothing was analyzed."),
        "zh": ("目前沒有模型能回答：這個聊天使用的每個模型最近都失敗了，"
               "所以我已暫停它們，約 {minutes} 分鐘後會再試。沒有分析任何內容。"),
    },
    # The VISITOR's half of the "no model is reachable" branch. Its admin
    # sibling (`chat_no_model_admin`, above) is localized and says plainly that
    # the model is not connected; this one was an English literal in
    # bot/core/faq_kb.py that said neither — it opened "I'm RUNECLAW, the AI
    # trading agent. I can walk you through the essentials", presenting a
    # degraded state as the normal offering. Not leaking config (the reason
    # given in the code) is not the same as saying nothing is wrong, and
    # `chat_unavailable` two keys up already tells a visitor the AI is down.
    #
    # ONE PARAGRAPH, no line breaks. This string reaches BOTH surfaces through
    # `_llm_chat`, and they disagree about breaks: the web assigns the reply to
    # `innerHTML` (so `\n` renders as a space) while Telegram honours `\n` and
    # not `<br>`. The text it replaces used `\n\n` and bullets, so on the web it
    # had always run together into one line.
    #
    # The five starter questions stay in ENGLISH inside every translation, and
    # that is the honest part rather than an oversight: the built-in answers
    # exist only in English and match only English triggers, so translating the
    # suggestions would offer a visitor five questions that this branch — which
    # fires precisely because no model is reachable — cannot answer. Each
    # non-English entry says so.
    "chat_public_fallback": {
        "en": ("The live AI isn't reachable right now, so I can't answer "
               "freely — but these built-in answers still work: “What is "
               "RUNECLAW?”, “How does it manage risk?”, “What is a liquidity "
               "sweep?”, “How does leverage work?”, “Which exchanges are "
               "supported?”. Sign in and connect an exchange for live market "
               "scans, your own portfolio and full conversational analysis."),
        "zh": ("即時 AI 目前無法連線，所以我沒辦法自由回答 — 但內建的答案仍然"
               "可用，且僅限英文提問：“What is RUNECLAW?”、“How does it manage "
               "risk?”、“What is a liquidity sweep?”、“How does leverage work?”、"
               "“Which exchanges are supported?”。登入並連接交易所，即可使用即時"
               "市場掃描、你自己的投資組合與完整的對話式分析。"),
    },
    # A group is a public room (`bot/skills/public_room.py`): a live call,
    # an account and a trade are answered in a private chat, and a room
    # is told where that is. Telegram HTML, never the website's <br>.
    "tg_private_only": {
        "en": ("Live calls, accounts and trading are for members, in a "
               "private chat with me: {link}. Ask me there."),
        "zh": "即時訊號、帳戶與交易僅供會員使用，請在與我的私人聊天中進行：{link}。請在那裡問我。",
    },
    "tg_private_only_cmd": {
        "en": ("{cmd} answers in a private chat: live calls and accounts "
               "are for members. Open {link} and send it there."),
        "zh": "{cmd} 只在私人聊天中回覆：即時訊號與帳戶僅供會員使用。請開啟 {link} 並在那裡傳送。",
    },
    "tg_private_chat_words": {
        "en": "a private chat with me",
        "zh": "與我的私人聊天",
    },
    "tg_private_only_tap": {
        "en": ("This opens in a private chat with me: live calls and "
               "accounts are for members."),
        "zh": "此功能僅在與我的私人聊天中開啟：即時訊號與帳戶僅供會員使用。",
    },
    "chat_public_scan_gate": {
        "en": ("⚔️ A real scan needs the live data feed, and this "
               "public chat doesn't have one — I won't invent prices or "
               "levels.<br><br><b>Sign in (free)</b> and I'll run the actual "
               "scanner on current market data.<br><br>"
               "<a href=\"/dashboard\">Sign in →</a>"),
        "zh": ("⚔️ 真正的掃描需要即時資料，而這個公開聊天沒有 — "
               "我不會捏造價格或關卡。<br><br><b>免費登入</b>，我就會用目前的市場"
               "資料執行真正的掃描器。<br><br>"
               "<a href=\"/dashboard\">登入 →</a>"),
    },
    # The public preview's two limits, each named as the PREVIEW's: one per
    # visitor per day (`public_chat_quota.limit_notice`), and its slice of
    # chat's budget, shared by every visitor who is not signed in (the
    # `PUBLIC_SHARE_BOUND` refusal in `_llm_chat`). Neither is "the bot's
    # budget is used up", which is what a visitor was told before and which
    # signed-in users were then told too.
    "chat_public_daily_limit": {
        "en": ("🚀 <b>This public preview answers {limit} questions a day for "
               "each visitor, and you have had today's.</b><br><br>{reset}. "
               "That is the preview's own limit, not the bot's budget: signing "
               "in (free) gives you your own allowance.<br><br>"
               "<a href=\"/dashboard\">Sign in →</a>"),
        "zh": ("🚀 <b>這個公開預覽每位訪客每天回答 {limit} 個問題，你今天的已經用完。"
               "</b><br><br>{reset}。這是預覽本身的上限，不是機器人的預算：免費登入"
               "即可擁有你自己的額度。<br><br><a href=\"/dashboard\">登入 →</a>"),
    },
    "chat_public_share_exhausted": {
        "en": ("The public preview has used its share of today's AI budget. "
               "That share is one allowance for every visitor who is not signed "
               "in, so it cannot answer more questions today; try again after "
               "00:00 UTC. It is the preview's limit, not the bot's: signed-in "
               "chat has its own budget.<br><br><a href=\"/dashboard\">Sign in "
               "(free) →</a>"),
        "zh": ("公開預覽已用完它在今天 AI 預算中的份額。這份額度由所有未登入的訪客"
               "共用，所以今天無法再回答更多問題；請在 UTC 00:00 之後再試。這是預覽"
               "的上限，不是機器人的：登入後的聊天有它自己的預算。<br><br>"
               "<a href=\"/dashboard\">免費登入 →</a>"),
    },
    # One signed-in user's slice of chat's budget (`USER_SHARE_BOUND` in
    # `_llm_chat`). It names the person's share, because that is the bound
    # reached: everyone else's chat still answers.
    "chat_user_share_exhausted": {
        "en": ("You've used your share of today's AI chat budget. The budget is "
               "shared by everyone who chats with the bot, and no one person can "
               "spend more than a share of it; yours comes back at 00:00 UTC."),
        "zh": ("你已用完你在今天 AI 聊天預算中的份額。這份預算由所有與機器人聊天"
               "的人共用，任何一個人都不能花超過自己的份額；你的份額會在 UTC 00:00 "
               "恢復。"),
    },
    "chat_thinking_0": {"en": "<i>Looking at the chart...</i>", "zh": "<i>正在看圖表...</i>"},
    "chat_thinking_1": {"en": "<i>Checking the setup...</i>", "zh": "<i>正在檢查這個設定...</i>"},
    "chat_thinking_2": {"en": "<i>Pulling up the data...</i>", "zh": "<i>正在調出資料...</i>"},
    "chat_thinking_3": {"en": "<i>Reading the orderflow...</i>", "zh": "<i>正在讀取訂單流...</i>"},
    "chat_thinking_4": {"en": "<i>Let me check that...</i>", "zh": "<i>讓我確認一下...</i>"},
    "chat_thinking_5": {"en": "<i>Analyzing the structure...</i>", "zh": "<i>正在分析結構...</i>"},
    "chat_thinking_6": {"en": "<i>Running the numbers...</i>", "zh": "<i>正在計算數字...</i>"},
    "chat_thinking_7": {"en": "<i>Checking risk levels...</i>", "zh": "<i>正在檢查風險水位...</i>"},
    "chat_thinking_8": {
        "en": "⚔️ <i>Analyzing momentum and zones...</i>",
        "zh": "⚔️ <i>正在分析動能與區間...</i>",
    },
    # ── free-chat quota (bot/web/chat_quota.py), both surfaces ──
    "chat_quota_exhausted": {
        "en": ("🚀 <b>You've used your {limit} free AI questions for today.</b>\n"
               "{reset}.\n\n"
               "Commands still work — try /scan, /positions or /risk."),
        "zh": ("🚀 <b>你今天的 {limit} 個免費 AI 提問已用完。</b>\n"
               "{reset}。\n\n"
               "指令仍可使用 — 試試 /scan、/positions 或 /risk。"),
    },
    "chat_quota_exhausted_web": {
        "en": ("🚀 <b>You've used your {limit} free questions for today.</b><br><br>"
               "{reset}.{offer}<br><br>"
               "<a href=\"/dashboard#account/aplan\">See plans →</a>"),
        "zh": ("🚀 <b>你今天的 {limit} 個免費提問已用完。</b><br><br>"
               "{reset}。{offer}<br><br>"
               "<a href=\"/dashboard#account/aplan\">查看方案 →</a>"),
    },
    # Built by chat_quota.exhausted_notice from the tiers the cap really
    # exempts, so the prompt sells only what a plan grants.
    "chat_quota_offer": {
        "en": " {names}: no daily cap. Send /upgrade to @HTRUNECLAW_bot to get one.",
        "zh": " {names}：沒有每日上限。向 @HTRUNECLAW_bot 傳送 /upgrade 即可取得。",
    },
    "chat_quota_reset_hours": {
        "en": "Your free questions reset in about {hours} hours",
        "zh": "免費提問約 {hours} 小時後重置",
    },
    "chat_quota_reset_hour": {
        "en": "Your free questions reset in about an hour",
        "zh": "免費提問約一小時後重置",
    },
    "chat_quota_reset_soon": {
        "en": "Your free questions reset within the hour",
        "zh": "免費提問將在一小時內重置",
    },
    "chat_quota_reset_tomorrow": {
        "en": "Your free questions reset tomorrow",
        "zh": "免費提問明天重置",
    },
    "help_pending_available": {
        "en": ("<b>What works right now</b>\n"
               "/start — check whether you're through yet\n"
               "/lang — choose your language\n"
               "/help — this\n\n"
               "<i>The full command list unlocks when you're approved. Showing "
               "it now would just be 120 commands that answer 'no'.</i>"),
        "zh": ("<b>你現在可以用的</b>\n"
               "/start — 查看你是否已被放行\n"
               "/lang — 選擇語言\n"
               "/help — 本說明\n\n"
               "<i>通過審核後就會解鎖完整指令列表。現在顯示的話，"
               "只會是 120 個都回答「不行」的指令。</i>"),
    },
    "reg_admitted_notice": {
        "en": (
            "\U0001f7e2 <b>You're in.</b>\n\n"
            "The operator approved your account — role <code>{role}</code>, "
            "paper trading.\n\n"
            "Send /start to see your dashboard."
        ),
        "zh": (
            "\U0001f7e2 <b>你已被放行。</b>\n\n"
            "操作員已核准你的帳號 — 角色 <code>{role}</code>，模擬倉交易。\n\n"
            "送出 /start 查看你的儀表板。"
        ),
    },

    "welcome_ready": {
        "en": (
            "Hey {name}, here's where things stand:\n\n"
            "{status_icon} <b>{status_label}</b> | {mode}\n"
            "Equity: <code>{equity}</code>\n"
            "Open positions: <code>{filled}</code>{pending_str}\n"
            "Win rate: <code>{win_rate}</code>{paper_str}\n"
            "Tier: {tier} | Trading: {trade_mode}\n\n"
            "<b>Talk to me:</b>\n"
            "<i>\"scan BTC\" - \"show my positions\" - \"what's the risk?\"</i>\n"
            "<i>\"analyze SOL\" - \"how's my PnL?\" - \"pause the bot\"</i>\n\n"
            "🌐 <a href=\"{web_url}\">Open your web dashboard →</a>\n\n"
            "Just type what you need, no commands required.\n\n"
            "<i>{time}</i>"
        ),
        "zh": (
            "嗨 {name}，以下是目前的狀態：\n\n"
            "{status_icon} <b>{status_label_zh}</b> | {mode}\n"
            "權益: <code>{equity}</code>\n"
            "持倉數量: <code>{filled}</code>{pending_str_zh}\n"
            "勝率: <code>{win_rate}</code>{paper_str}\n"
            "等級: {tier} | 交易模式: {trade_mode_zh}\n\n"
            "<b>跟我說：</b>\n"
            "<i>\"掃描 BTC\" - \"顯示持倉\" - \"風險如何？\"</i>\n"
            "<i>\"分析 SOL\" - \"損益如何？\" - \"暫停交易\"</i>\n\n"
            "🌐 <a href=\"{web_url}\">開啟你的網頁儀表板 →</a>\n\n"
            "直接輸入你的需求，不需要指令。\n\n"
            "<i>{time}</i>"
        ),
    },

    # ── /help sections ──
    "help_title": {
        "en": "\u2694\ufe0f <b>RUNECLAW \u2014 Command Guide</b>",
        "zh": "\u2694\ufe0f <b>RUNECLAW \u2014 指令指南</b>",
    },
    "help_tip": {
        "en": (
            "\U0001f4ac <i>You can also just type naturally:</i>\n"
            "<i>\"scan BTC\" \u2014 \"how's my PnL?\" \u2014 \"what's moving?\"</i>"
        ),
        "zh": (
            "\U0001f4ac <i>你也可以直接用自然語言：</i>\n"
            "<i>\"掃描 BTC\" \u2014 \"損益如何？\" \u2014 \"什麼在漲？\"</i>"
        ),
    },
    "help_market": {
        "en": (
            "\U0001f50d <b>Market Analysis</b>\n"
            "/scan \u2014 quick market scan\n"
            "/deepscan \u2014 deep multi-timeframe scan\n"
            "/fullscan \u2014 full scan (all pairs)\n"
            "/analyze <i>BTC</i> \u2014 detailed coin analysis\n"
            "/macro \u2014 macro outlook"
        ),
        "zh": (
            "\U0001f50d <b>市場分析</b>\n"
            "/scan \u2014 快速掃描\n"
            "/deepscan \u2014 多時段深度掃描\n"
            "/fullscan \u2014 全幣種掃描\n"
            "/analyze <i>BTC</i> \u2014 詳細分析\n"
            "/macro \u2014 宏觀展望"
        ),
    },
    "help_trading": {
        "en": (
            "\U0001f4b9 <b>Trading</b>\n"
            "/trade <i>BTC</i> \u2014 generate trade idea\n"
            "/latest_signal \u2014 last signal\n"
            "/signals \u2014 signal history & stats\n"
            "/proposals \u2014 pending trade proposals"
        ),
        "zh": (
            "\U0001f4b9 <b>交易</b>\n"
            "/trade <i>BTC</i> \u2014 產生交易建議\n"
            "/latest_signal \u2014 最新信號\n"
            "/signals \u2014 信號紀錄\n"
            "/proposals \u2014 待確認交易"
        ),
    },
    "help_portfolio": {
        "en": (
            "\U0001f4ca <b>Portfolio & Risk</b>\n"
            "/portfolio \u2014 holdings & PnL\n"
            "/open_positions \u2014 current positions\n"
            "/risk \u2014 risk dashboard\n"
            "/performance \u2014 performance stats\n"
            "/daily_report \u2014 daily summary\n"
            "/journal \u2014 trade journal"
        ),
        "zh": (
            "\U0001f4ca <b>投資組合與風險</b>\n"
            "/portfolio \u2014 持倉與損益\n"
            "/open_positions \u2014 目前持倉\n"
            "/risk \u2014 風險控制面板\n"
            "/performance \u2014 績效統計\n"
            "/daily_report \u2014 每日報告\n"
            "/journal \u2014 交易日誌"
        ),
    },
    "help_strategy": {
        "en": (
            "\U0001f3af <b>Strategy Presets</b>\n"
            "/momentum \u2014 trend following\n"
            "/swing \u2014 swing trades\n"
            "/scalp \u2014 quick scalps\n"
            "/dip \u2014 dip buying\n"
            "/intraday \u2014 intraday setups\n"
            "/strategy \u2014 current strategy info\n"
            "/mode \u2014 switch strategy mode\n"
            "/playbook \u2014 strategy playbook"
        ),
        "zh": (
            "\U0001f3af <b>策略預設</b>\n"
            "/momentum \u2014 趨勢跟蹤\n"
            "/swing \u2014 波段交易\n"
            "/scalp \u2014 短線搶帽\n"
            "/dip \u2014 逢低買入\n"
            "/intraday \u2014 日內交易\n"
            "/strategy \u2014 目前策略\n"
            "/mode \u2014 切換策略\n"
            "/playbook \u2014 策略手冊"
        ),
    },
    "help_tools": {
        "en": (
            "\U0001f6e0 <b>Tools</b>\n"
            "/backtest \u2014 run backtest\n"
            "/walkforward \u2014 walk-forward test\n"
            "/optimize \u2014 parameter optimization\n"
            "/watch <i>BTC 65000</i> \u2014 price alert\n"
            "/learn \u2014 trading lessons\n"
            "/montecarlo \u2014 Monte Carlo risk simulation\n"
            "/attribution \u2014 signal performance attribution\n"
            "/equitycurve \u2014 equity curve health status\n"
            "/crossasset \u2014 cross-asset market context\n"
            "/slippage \u2014 execution slippage report\n"
            "/sweep \u2014 liquidity sweep detection\n"
            "/zones \u2014 supply/demand zones\n"
            "/squeeze \u2014 volatility squeeze detector\n"
            "/holdtime \u2014 Hold-time vs win-rate analytics\n"
            "/journal \u2014 weekly trade review\n"
            "/strategy \u2014 active strategy & regime routing"
        ),
        "zh": (
            "\U0001f6e0 <b>工具</b>\n"
            "/backtest \u2014 回測\n"
            "/walkforward \u2014 前推測試\n"
            "/optimize \u2014 參數優化\n"
            "/watch <i>BTC 65000</i> \u2014 價格提醒\n"
            "/learn \u2014 交易課程\n"
            "/montecarlo \u2014 蒙地卡羅風險模擬\n"
            "/attribution \u2014 訊號績效歸因\n"
            "/equitycurve \u2014 權益曲線健康狀態\n"
            "/crossasset \u2014 跨資產市場背景\n"
            "/slippage \u2014 執行滑點報告\n"
            "/sweep \u2014 流動性掃蕩偵測\n"
            "/zones \u2014 供需區間\n"
            "/squeeze \u2014 波動性壓縮偵測\n"
            "/holdtime \u2014 持倉時間與勝率分析\n"
            "/journal \u2014 每週交易回顧\n"
            "/strategy \u2014 當前策略與市場狀態路由"
        ),
    },
    "help_controls": {
        "en": (
            "\u2699\ufe0f <b>Controls</b>\n"
            "/dashboard \u2014 overview panel\n"
            "/status \u2014 engine status\n"
            "/health \u2014 system health\n"
            "/pause \u2014 pause trading\n"
            "/resume \u2014 resume trading\n"
            "/halt \u2014 halt engine\n"
            "/emergency_stop \u2014 kill switch\n"
            "/rejected \u2014 rejected trades\n"
            "/whynot \u2014 why last trade was rejected\n"
            "/reset \u2014 reset engine state"
        ),
        "zh": (
            "\u2699\ufe0f <b>控制</b>\n"
            "/dashboard \u2014 總覽面板\n"
            "/status \u2014 引擎狀態\n"
            "/health \u2014 系統健康度\n"
            "/pause \u2014 暫停交易\n"
            "/resume \u2014 恢復交易\n"
            "/halt \u2014 停止引擎\n"
            "/emergency_stop \u2014 緊急停止\n"
            "/rejected \u2014 被拒絕的交易\n"
            "/whynot \u2014 為什麼被拒絕\n"
            "/reset \u2014 重設引擎"
        ),
    },
    "help_account": {
        "en": (
            "\U0001f464 <b>Account</b>\n"
            "/me \u2014 your profile\n"
            "/link \u2014 link exchange account\n"
            "/start \u2014 refresh session\n"
            "/lang \u2014 switch language"
        ),
        "zh": (
            "\U0001f464 <b>帳號</b>\n"
            "/me \u2014 你的資料\n"
            "/link \u2014 連結交易所\n"
            "/start \u2014 重新整理\n"
            "/lang \u2014 切換語言"
        ),
    },
    "help_ai": {
        "en": (
            "\U0001f916 <b>AI Settings</b>\n"
            "/llmstatus \u2014 current AI model\n"
            "/llmtiers \u2014 available models\n"
            "/setllm \u2014 change AI model\n"
            "/llmreset \u2014 reset to default"
        ),
        "zh": (
            "\U0001f916 <b>AI 設定</b>\n"
            "/llmstatus \u2014 目前 AI 模型\n"
            "/llmtiers \u2014 可用模型\n"
            "/setllm \u2014 更換 AI 模型\n"
            "/llmreset \u2014 重設為預設"
        ),
    },
    "help_live": {
        "en": (
            "\U0001f525 <b>Live Trading</b>\n"
            "/golive \u2014 enable live execution\n"
            "/livebalance \u2014 exchange balance\n"
            "/livepositions \u2014 exchange positions\n"
            "/liveclose <i>id</i> \u2014 close position\n"
            "/buy <i>BTC 5</i> \u2014 spot buy\n"
            "/sell <i>BTC</i> \u2014 spot sell"
        ),
        "zh": (
            "\U0001f525 <b>實盤交易</b>\n"
            "/golive \u2014 啟用實盤\n"
            "/livebalance \u2014 交易所餘額\n"
            "/livepositions \u2014 交易所持倉\n"
            "/liveclose <i>id</i> \u2014 平倉\n"
            "/buy <i>BTC 5</i> \u2014 現貨買入\n"
            "/sell <i>BTC</i> \u2014 現貨賣出"
        ),
    },
    "help_admin": {
        "en": (
            "\U0001f6e1 <b>Admin</b>\n"
            "/users \u2014 all users\n"
            "/approve <i>ID</i> \u2014 approve user\n"
            "/revoke <i>ID</i> \u2014 revoke access\n"
            "/set_tier <i>ID tier</i> \u2014 change tier\n"
            "/grant_live <i>ID</i> \u2014 enable live trading\n"
            "/revoke_live <i>ID</i> \u2014 disable live trading"
        ),
        "zh": (
            "\U0001f6e1 <b>管理員</b>\n"
            "/users \u2014 所有用戶\n"
            "/approve <i>ID</i> \u2014 批准用戶\n"
            "/revoke <i>ID</i> \u2014 撤銷權限\n"
            "/set_tier <i>ID tier</i> \u2014 更改等級\n"
            "/grant_live <i>ID</i> \u2014 啟用實盤\n"
            "/revoke_live <i>ID</i> \u2014 停用實盤"
        ),
    },

    # ── Trade flow messages ──
    "trade_proposed": {
        "en": "New trade idea for {asset}",
        "zh": "{asset} 新交易建議",
    },
    "trade_confirmed": {
        "en": "\u2705 Confirmed \u2014 executing...",
        "zh": "\u2705 已確認 \u2014 執行中...",
    },
    "trade_rejected": {
        "en": "Trade REJECTED on re-check: {reason}",
        "zh": "交易在複查時被拒絕: {reason}",
    },
    "trade_executed": {
        "en": "\u2705 Trade executed: {direction} {asset} at ${price}",
        "zh": "\u2705 交易已執行: {direction} {asset} 於 ${price}",
    },
    "trade_expired": {
        "en": "Trade expired (not confirmed in time)",
        "zh": "交易已過期（未及時確認）",
    },
    "trade_not_found": {
        "en": "Trade not found or expired.",
        "zh": "找不到交易或已過期。",
    },

    # ── Risk messages ──
    "risk_approved": {
        "en": "Risk check: APPROVED ({passed} checks passed)",
        "zh": "風險檢查: 通過 ({passed} 項檢查通過)",
    },
    "risk_rejected": {
        "en": "Risk check: REJECTED \u2014 {reason}",
        "zh": "風險檢查: 未通過 \u2014 {reason}",
    },

    # ── Position messages ──
    "position_opened": {
        "en": "Position opened: {direction} {asset}",
        "zh": "已開倉: {direction} {asset}",
    },
    "position_closed": {
        "en": "Position closed: {asset} | PnL: {pnl}",
        "zh": "已平倉: {asset} | 損益: {pnl}",
    },
    "no_open_positions": {
        "en": "No open positions.",
        "zh": "目前無持倉。",
    },

    # ── Limit order flow ──
    # Sent INSTEAD of `limit_prompt` when the capture could not be armed.
    # Asking for a price nothing will read is the defect this pair exists to
    # make impossible, so the two strings are never both right.
    "limit_not_armed": {
        "en": ("\u26a0\ufe0f I could not open the limit-price step, so I am "
               "not asking you for a price — nothing would have read it. "
               "Nothing was armed and no order was placed."),
        "zh": ("\u26a0\ufe0f 無法開啟限價步驟，所以我不會向你要價格 "
               "— 沒有任何東西會讀取它。"
               "沒有準備任何東西，也沒有下單。"),
    },

    # Sent when the prompt TIMED OUT. An expired arming and one that was
    # never sent used to be one silence: the row was deleted, nothing was
    # said, and the caller's typed price fell through to the chat model,
    # which holds no limit order and had not been told a price was asked
    # for. It names the trade, because a price for a trade they can no
    # longer see is a different fact from "I did not follow that".
    "limit_expired": {
        "en": (
            "⏰ That limit-price step timed out — you had {minutes} minutes to type a price for {pair}, so I stopped"
            " waiting and I have not read the number you just sent as one. <b>Nothing was placed and nothing was cha"
            "nged.</b> Run the scan again and tap Limit if you still want it."
        ),
        "zh": (
            "⏰ 限價步驟已逾時 — 你有 {minutes} 分鐘可以為 {pair} 輸入價格，所以我已停止等待，也沒有把你剛傳的數字當"
            "成價格。<b>沒有下單，也沒有修改任何東西。</b>請重新掃描並點選限價。"
        ),
    },

    "limit_prompt": {
        "en": (
            "\U0001f4b0 Set limit price for {asset} {direction}\n\n"
            "Current entry: <code>${entry}</code>\n"
            "SL: <code>${sl}</code> | TP: <code>${tp}</code>\n\n"
            "Type your limit price (e.g. <code>{example1}</code> or <code>{example2}</code>):"
        ),
        "zh": (
            "\U0001f4b0 設定 {asset} {direction} 的限價\n\n"
            "目前入場價: <code>${entry}</code>\n"
            "止損: <code>${sl}</code> | 止盈: <code>${tp}</code>\n\n"
            "請輸入限價 (例如 <code>{example1}</code> 或 <code>{example2}</code>):"
        ),
    },
    "limit_set": {
        "en": "\U0001f4b0 Limit set: {asset} {direction}\nEntry: ${old_entry} \u2192 ${new_entry}",
        "zh": "\U0001f4b0 限價已設定: {asset} {direction}\n入場價: ${old_entry} \u2192 ${new_entry}",
    },

    # ── /lang command ──
    "lang_switched": {
        "en": "Language set to <b>English</b>.",
        "zh": "語言已切換為<b>繁體中文</b>。",
    },
    "lang_prompt": {
        "en": "Select language / 選擇語言:",
        "zh": "選擇語言 / Select language:",
    },

    # ── Status labels ──
    "status_active": {"en": "Active", "zh": "運作中"},
    "status_paused": {"en": "Paused", "zh": "已暫停"},
    "mode_live": {"en": "\U0001f525 Live", "zh": "\U0001f525 實盤"},
    "mode_paper": {"en": "\U0001f4dd Paper", "zh": "\U0001f4dd 模擬"},

    # ── Common ──
    "direction_long": {"en": "LONG", "zh": "做多"},
    "direction_short": {"en": "SHORT", "zh": "做空"},
    "confirm": {"en": "Confirm", "zh": "確認"},
    "reject": {"en": "Reject", "zh": "拒絕"},
    "cancel": {"en": "Cancel", "zh": "取消"},
    "entry": {"en": "Entry", "zh": "入場價"},
    "stop_loss": {"en": "Stop Loss", "zh": "止損"},
    "take_profit": {"en": "Take Profit", "zh": "止盈"},
    "confidence": {"en": "Confidence", "zh": "信心度"},
    "position_size": {"en": "Position Size", "zh": "倉位大小"},
    "risk_reward": {"en": "Risk/Reward", "zh": "風險/報酬"},
    "scanning": {"en": "Scanning market...", "zh": "掃描市場中..."},
    "analyzing": {"en": "Analyzing {asset}...", "zh": "分析 {asset} 中..."},
    "no_setups": {"en": "No trade setups found.", "zh": "未找到交易機會。"},

    # ── /portfolio (labels shared by the stats card + the text fallback) ──
    # NOTE: each "en" is byte-identical to the literal it replaces in the
    # handler, so English output is unchanged; only zh users see a difference.
    "portfolio_title": {"en": "YOUR PORTFOLIO", "zh": "你的投資組合"},
    "portfolio_card_title": {"en": "PORTFOLIO", "zh": "投資組合"},
    "lbl_equity": {"en": "Equity", "zh": "權益"},
    "lbl_realized_pnl": {"en": "Realized PnL", "zh": "已實現損益"},
    "lbl_win_rate": {"en": "Win Rate", "zh": "勝率"},
    "lbl_win_rate_lc": {"en": "Win rate", "zh": "勝率"},
    "lbl_open_positions": {"en": "Open Positions", "zh": "持倉數"},
    "lbl_total_trades": {"en": "Total Trades", "zh": "總交易數"},
    "lbl_exposure": {"en": "Exposure", "zh": "曝險"},
    "lbl_max_drawdown": {"en": "Max Drawdown", "zh": "最大回撤"},
    "lbl_net_pnl": {"en": "Net PnL", "zh": "淨損益"},
    "lbl_fees_paid": {"en": "Fees Paid", "zh": "已付手續費"},
    "lbl_unrealized_pnl": {"en": "Unrealized PnL", "zh": "未實現損益"},
    "lbl_cash": {"en": "Cash", "zh": "現金"},
    "lbl_daily_pnl": {"en": "Daily PnL", "zh": "當日損益"},
    "lbl_drawdown": {"en": "Drawdown", "zh": "回撤"},
    # Not "0.0%". An unread drawdown is not a flat equity curve, and on the
    # control that halts real-money losses the calmest reading is the one
    # that must never be manufactured.
    "dd_not_read": {"en": "not read", "zh": "未讀取"},
    "dd_unreadable_note": {
        "en": "drawdown could not be read — this is a failed read, not a flat curve",
        "zh": "無法讀取回撤 — 這是讀取失敗，不是平坦的權益曲線"},
    "lbl_size": {"en": "Size", "zh": "金額"},
    "lbl_pnl": {"en": "PNL", "zh": "損益"},
    "lbl_current": {"en": "Current", "zh": "現價"},
    "lbl_limit": {"en": "Limit", "zh": "限價"},
    "lbl_placed": {"en": "Placed", "zh": "下單時間"},
    "lbl_net": {"en": "Net", "zh": "淨額"},
    "lbl_sl": {"en": "SL", "zh": "止損"},
    "lbl_tp": {"en": "TP", "zh": "止盈"},
    "hdr_open_positions": {"en": "Open Positions:", "zh": "持倉:"},
    "hdr_pending_limits": {"en": "Pending Limit Orders:", "zh": "掛單限價單:"},
    "hdr_recent_trades": {"en": "Recent Trades:", "zh": "近期交易:"},
    "hdr_recent_trades_net": {"en": "Recent Trades (net of fees):", "zh": "近期交易（已扣手續費）:"},
    # NOT "Session". Both paths behind this label read PERSISTED stores —
    # the live executor's closed_trades.json (F-14) and the paper portfolio's
    # state file — so the tallies survive restarts and are lifetime, not
    # since-boot. The old wording told an operator these numbers reset with
    # the process; on 2026-07-30 a card read "Session 62W/42L" minutes after
    # a restart that closed one trade.
    "lbl_session": {"en": "All-time:", "zh": "累計:"},
    "portfolio_no_trades": {
        "en": "No trades yet. Say \"scan\" to find signals.",
        "zh": "尚無交易。輸入「掃描」來尋找信號。",
    },
    "portfolio_no_live_trades": {
        "en": "No live trades yet. Say \"scan\" to find signals.",
        "zh": "尚無實盤交易。輸入「掃描」來尋找信號。",
    },

    # ── /analyze (validation + error messages; en byte-identical) ──
    "analyze_invalid_symbol": {
        "en": "Invalid symbol. Use format: <code>BTC</code> or <code>BTC/USDT</code>",
        "zh": "無效的代號。請使用格式: <code>BTC</code> 或 <code>BTC/USDT</code>",
    },
    "analyze_usdt_self": {
        "en": "Cannot analyze USDT against itself. Provide a token symbol, e.g. <code>BTC</code>",
        "zh": "無法分析 USDT 對自身。請提供代幣代號，例如 <code>BTC</code>",
    },
    "analyze_failed": {
        "en": "Analysis failed for <code>{symbol}</code>: {detail}",
        "zh": "分析 <code>{symbol}</code> 失敗: {detail}",
    },

    # ── /open_positions (empty-states + header; en byte-identical) ──
    "positions_none": {
        "en": "No open positions or pending orders right now.\nSay \"scan\" or \"analyze BTC\" to find setups.",
        "zh": "目前沒有持倉或掛單。\n輸入「掃描」或「分析 BTC」來尋找機會。",
    },
    "positions_none_short": {
        "en": "No open positions right now.",
        "zh": "目前沒有持倉。",
    },
    "hdr_open_positions_title": {"en": "OPEN POSITIONS", "zh": "持倉"},
    "lbl_total": {"en": "total", "zh": "總計"},

    # ── /trade (manual trade; en byte-identical, command examples kept literal) ──
    "trade_help": {
        "en": (
            "<b>Manual Trade</b>\n\n"
            "Format:\n"
            "<code>/trade buy SOL 71.42 sl 70.05 tp 76.42</code>\n"
            "<code>/trade short ETH 1721 sl 1748 tp 1610 margin 250</code>\n\n"
            "• <code>buy/long</code> = LONG\n"
            "• <code>sell/short</code> = SHORT\n"
            "• <code>margin</code> = optional fixed margin in USD"
        ),
        "zh": (
            "<b>手動交易</b>\n\n"
            "格式:\n"
            "<code>/trade buy SOL 71.42 sl 70.05 tp 76.42</code>\n"
            "<code>/trade short ETH 1721 sl 1748 tp 1610 margin 250</code>\n\n"
            "• <code>buy/long</code> = 做多\n"
            "• <code>sell/short</code> = 做空\n"
            "• <code>margin</code> = 選填，固定保證金（USD）"
        ),
    },
    "trade_invalid": {
        "en": "<b>Invalid trade:</b> {detail}",
        "zh": "<b>無效交易:</b> {detail}",
    },
    "lbl_manual_trade": {"en": "Manual Trade", "zh": "手動交易"},
    "lbl_margin": {"en": "Margin", "zh": "保證金"},
    "lbl_type": {"en": "Type", "zh": "類型"},
    "lbl_rr": {"en": "R:R", "zh": "風報比"},
    "trade_reduced_checks": {
        "en": "Reduced risk checks for manual orders",
        "zh": "手動下單採用簡化風險檢查",
    },
    "trade_margin_auto": {"en": "Auto (risk-based)", "zh": "自動（依風險）"},

    # ── /risk (stats card + buttons; en byte-identical) ──
    "lbl_risk_title": {"en": "RISK", "zh": "風險"},
    "lbl_daily_loss_limit": {"en": "Daily Loss Limit", "zh": "每日虧損上限"},
    "lbl_current_drawdown": {"en": "Current Drawdown", "zh": "目前回撤"},
    "lbl_open_trades": {"en": "Open Trades", "zh": "未平倉交易"},
    "lbl_leverage_cap": {"en": "Leverage Cap", "zh": "槓桿上限"},
    "lbl_circuit_breaker": {"en": "Circuit Breaker", "zh": "熔斷機制"},
    "val_tripped": {"en": "TRIPPED", "zh": "已觸發"},
    "val_ok": {"en": "OK", "zh": "正常"},
    "btn_safe_mode": {"en": "Safe Mode", "zh": "安全模式"},
    "btn_pause": {"en": "Pause", "zh": "暫停"},
    "btn_stop_bot": {"en": "Stop Bot", "zh": "停止機器人"},

    # ── /whynot + /reset (control messages; en byte-identical) ──
    "invalid_symbol_format": {"en": "Invalid symbol format.", "zh": "代號格式無效。"},
    "reset_cb_done": {
        "en": "<b>Circuit breaker reset</b>\n\nTrading resumed.",
        "zh": "<b>熔斷已重設</b>\n\n交易已恢復。",
    },
    "reset_gov_cleared": {
        "en": ("<b>Governor pause cleared</b>\n\nIt had paused on {wins} wins in the "
               "last {n} closes. It now counts only closes from here, at full size "
               "until {min} are on record."),
        "zh": ("<b>績效調節器暫停已清除</b>\n\n暫停時最近 {n} 筆平倉中只有 {wins} 筆獲利。"
               "現在只計算此後的平倉，累積到 {min} 筆之前以全額倉位交易。"),
    },
    "reset_gov_cleared_others": {
        "en": "The governor pause was also cleared on {k} other account(s).",
        "zh": "另有 {k} 個帳戶的調節器暫停也已清除。",
    },
    "reset_streak_cleared": {
        "en": "<b>Streak cleared</b>  {n} → 0",
        "zh": "<b>連敗已清除</b>  {n} → 0",
    },
    "reset_nothing": {
        "en": "<b>Nothing to reset</b>\n\nCB: off  •  Streak: {n}",
        "zh": "<b>無需重設</b>\n\nCB: 關閉  •  連敗: {n}",
    },

    # ── Trade-confirmation flow (en byte-identical) ──
    "trade_expired_rescan": {
        "en": "<b>Trade expired.</b> Run a new scan.",
        "zh": "<b>交易已過期。</b>請重新掃描。",
    },
    "limit_set_line": {
        "en": "<b>Limit set: {pair} {direction}</b>\nEntry: <code>{old}</code> → <code>{new}</code>",
        "zh": "<b>限價已設定: {pair} {direction}</b>\n入場價: <code>{old}</code> → <code>{new}</code>",
    },
    "confirmed_executing": {
        "en": "<b>Confirmed — executing...</b>",
        "zh": "<b>已確認 — 執行中...</b>",
    },
    "live_not_enabled": {
        "en": "<b>Live trading not enabled</b>\n\nAsk an admin to grant you live trading access with /grant_live.",
        "zh": "<b>尚未啟用實盤交易</b>\n\n請管理員以 /grant_live 授予你實盤交易權限。",
    },
    # Under LIVE_OPEN_TO_KEY_HOLDERS an admin grant does nothing — bringing your
    # own account is the opt-in. Pointing a member at /grant_live there sends
    # them to someone who cannot help, which is worse than no message at all.
    "live_needs_own_account": {
        "en": "<b>Live trading needs your own exchange account</b>\n\nYour live trades execute on YOUR account — never the operator's — so there is nothing for an admin to grant. Link yours with /connect. Paper trading works right now.",
        "zh": "<b>實盤交易需要你自己的交易所帳戶</b>\n\n你的實盤訂單只會在你自己的帳戶成交，絕不會用營運者的帳戶，因此管理員無法代為授權。請用 /connect 連結你的帳戶。模擬交易現在就能使用。",
    },
    "limit_input_cancelled": {
        "en": "Limit price cancelled. Use the buttons to confirm or skip.",
        "zh": "已取消限價輸入。請使用按鈕確認或略過。",
    },

    # ── Trade-proposal buttons + execution result (en byte-identical) ──
    # (the "Limit" button reuses the existing lbl_limit key)
    "btn_take_it": {"en": "Take it", "zh": "接受"},
    "btn_skip": {"en": "Skip", "zh": "略過"},
    "trade_executed_ok": {"en": "<b>Trade executed!</b>", "zh": "<b>交易已執行！</b>"},
    "trade_outcome_unverified": {
        "en": "<b>Order outcome unverified</b> — nothing recorded, nothing re-sent",
        "zh": "<b>訂單結果未確認</b> — 未記錄任何倉位，也未重新發送",
    },
    "trade_order_resting": {
        "en": "<b>Order placed — resting, not filled yet</b>",
        "zh": "<b>訂單已掛出 — 等待成交，尚未成交</b>",
    },
    "trade_executed_fail": {"en": "<b>Trade didn't go through</b>", "zh": "<b>交易未成功</b>"},

    # ── Admin commands (en byte-identical; emoji/separators stay in code) ──
    # "Admin only." was a two-word dead end: no explanation, no way forward,
    # and indistinguishable from a broken command — which is most of why the
    # command surface felt untrustworthy. Say what it is and where to go.
    "admin_only": {
        "en": "That's an operator command — it only runs from the operator's chat. "
              "Everything you can use is in /help.",
        "zh": "這是操作員指令，僅能在操作員的對話中執行。你可以使用的指令都在 /help 裡。",
    },
    "invalid_tg_id": {"en": "Invalid Telegram ID.", "zh": "無效的 Telegram ID。"},
    "invalid_tg_id_numeric": {"en": "Invalid Telegram ID. Must be numeric.", "zh": "無效的 Telegram ID，必須為數字。"},
    "invalid_tg_id_format": {"en": "Invalid Telegram ID format.", "zh": "Telegram ID 格式無效。"},
    # Refusing a SHARED-engine control. Named, not "denied": the person most
    # likely to see this is a teammate the operator did approve, acting in good
    # faith on a halted engine, and "🔒 Denied" reads as the bot being broken.
    # It says which authority is missing and who has it, and it does not promise
    # a notification nobody sends.
    "control_operator_only": {
        "en": "\U0001f512 <code>/{cmd}</code> stops or starts the engine for "
              "<b>every</b> account, so it is the operator's to run.\n\n"
              "Your own trading is unaffected — nothing you do here can be "
              "un-done by this command either.",
        "zh": "\U0001f512 <code>/{cmd}</code> 會影響<b>所有</b>帳戶的引擎啟停，"
              "因此僅限操作者執行。\n\n您自己的交易不受影響。",
    },
    "control_scope_own": {
        "en": "Your account only — the engine keeps running for everyone else.",
        "zh": "僅限您的帳戶 — 引擎對其他人仍持續運行。",
    },
    # `paper` is listed because /approve accepts it. An operator reading
    # "Valid: trader, viewer, admin" while a fourth value silently works has no
    # way to discover the one step between full trader and /revoke.
    "approve_usage": {
        "en": "<b>Usage</b>\n\n<code>/approve &lt;telegram_id&gt; [role]</code>\n\nRoles: <code>trader</code> (default), <code>paper</code>, <code>viewer</code>, <code>admin</code>\n\n<i>paper = everything trader can do except halt / reset / mode. Self-admitted users start here.</i>",
        "zh": "<b>用法</b>\n\n<code>/approve &lt;telegram_id&gt; [role]</code>\n\n角色: <code>trader</code>（預設）、<code>paper</code>、<code>viewer</code>、<code>admin</code>\n\n<i>paper = 除 halt / reset / mode 外與 trader 相同。自助加入的用戶預設為此角色。</i>",
    },
    "invalid_role": {
        "en": "Invalid role: <code>{role}</code>\nValid: <code>trader</code>, <code>paper</code>, <code>viewer</code>, <code>admin</code>",
        "zh": "無效的角色: <code>{role}</code>\n有效值: <code>trader</code>、<code>paper</code>、<code>viewer</code>、<code>admin</code>",
    },
    "approve_result": {
        "en": "<b>USER APPROVED</b>\n{sep}\n- Name: <b>{name}</b>\n- ID: <code>{id}</code>\n- Role: <code>{role}</code>\n- Trading: {trade_mode}\n- Status: \U0001f7e2 authorized\n\n<i>Use /grant_live or /revoke_live to change trading mode</i>",
        "zh": "<b>用戶已核准</b>\n{sep}\n- 名稱: <b>{name}</b>\n- ID: <code>{id}</code>\n- 角色: <code>{role}</code>\n- 交易: {trade_mode}\n- 狀態: \U0001f7e2 已授權\n\n<i>使用 /grant_live 或 /revoke_live 變更交易模式</i>",
    },
    "access_granted": {
        "en": "<b>Access Granted</b>\n{sep}\nYour RUNECLAW account has been approved.\n- Role: <code>{role}</code>\n\nUse /start to begin trading.",
        "zh": "<b>已授予存取權</b>\n{sep}\n你的 RUNECLAW 帳號已通過審核。\n- 角色: <code>{role}</code>\n\n使用 /start 開始交易。",
    },
    "approve_failed": {"en": "Failed to approve <code>{id}</code>", "zh": "核准 <code>{id}</code> 失敗"},
    "revoke_usage": {"en": "<code>/revoke &lt;telegram_id&gt;</code>", "zh": "<code>/revoke &lt;telegram_id&gt;</code>"},
    "cannot_revoke_self": {"en": "Cannot revoke yourself.", "zh": "無法撤銷自己的權限。"},
    "revoke_result": {
        "en": "<b>ACCESS REVOKED</b>\n{sep}\n- ID: <code>{id}</code>\n- Status: 🔴 <code>pending</code>",
        "zh": "<b>已撤銷存取權</b>\n{sep}\n- ID: <code>{id}</code>\n- 狀態: 🔴 <code>pending</code>",
    },
    "user_not_found_id": {"en": "User <code>{id}</code> not found", "zh": "找不到用戶 <code>{id}</code>"},
    "user_not_found_id_period": {"en": "User <code>{id}</code> not found.", "zh": "找不到用戶 <code>{id}</code>。"},
    "user_not_found": {"en": "User not found.", "zh": "找不到用戶。"},
    "grant_live_usage": {
        "en": "<b>Usage</b>\n\n<code>/grant_live &lt;telegram_id&gt;</code>\n\nGrants live trading permission to a user.\nWithout this, users trade paper only.",
        "zh": "<b>用法</b>\n\n<code>/grant_live &lt;telegram_id&gt;</code>\n\n授予用戶實盤交易權限。\n未授予時，用戶僅能模擬交易。",
    },
    "grant_live_not_approved": {
        "en": "User <code>{id}</code> not found or not approved.\nUse /approve first.",
        "zh": "找不到用戶 <code>{id}</code> 或尚未核准。\n請先使用 /approve。",
    },
    "grant_live_result": {
        "en": "<b>LIVE TRADING GRANTED</b>\n\n- User: <b>{name}</b> (<code>{id}</code>)\n- Role: <code>{role}</code>\n- Trading: \U0001f525 Live\n\n<i>This user can now execute live trades on the exchange.</i>",
        "zh": "<b>已授予實盤交易</b>\n\n- 用戶: <b>{name}</b> (<code>{id}</code>)\n- 角色: <code>{role}</code>\n- 交易: \U0001f525 實盤\n\n<i>此用戶現在可在交易所執行實盤交易。</i>",
    },
    "grant_live_failed": {"en": "Failed to grant live trading.", "zh": "授予實盤交易失敗。"},
    "revoke_live_usage": {
        "en": "<code>/revoke_live &lt;telegram_id&gt;</code>\n\nRestricts user to paper trading only.",
        "zh": "<code>/revoke_live &lt;telegram_id&gt;</code>\n\n限制用戶僅能模擬交易。",
    },
    "revoke_live_result": {
        "en": "<b>LIVE TRADING REVOKED</b>\n\n- User: <b>{name}</b> (<code>{id}</code>)\n- Trading: \U0001f4dd Paper only",
        "zh": "<b>已撤銷實盤交易</b>\n\n- 用戶: <b>{name}</b> (<code>{id}</code>)\n- 交易: \U0001f4dd 僅模擬",
    },
    "grant_live_held": {
        "en": ("<b>LIVE TRADING GRANTED — NOT SAVED</b>\n\n- User: <code>{id}</code>\n- The grant is in force for "
               "this bot process only: <code>users.json</code> could not be written ({cls}).\n- A restart forgets it "
               "and nothing re-applies it. Fix the disk, then run <code>/grant_live {id}</code> again — or "
               "<code>/revoke_live {id}</code> to undo it now."),
        "zh": ("<b>已授予實盤交易 — 未儲存</b>\n\n- 用戶: <code>{id}</code>\n- 此授權僅在本次機器人程序中生效：<"
               "code>users.json</code> 無法寫入（{cls}）。\n- 重啟後會遗失，且不會自動重新套用。修復磁碟後請再執"
               "行 <code>/grant_live {id}</code>，或立即執行 <code>/revoke_live {id}</code> 撤销。"),
    },
    "revoke_live_held": {
        "en": ("<b>LIVE TRADING REVOKED — NOT SAVED</b>\n\n- User: <code>{id}</code>\n- The revoke is in force for "
               "this bot process only: <code>users.json</code> could not be written ({cls}).\n- A restart forgets it: "
               "this user can trade live again after the next restart unless <code>/revoke_live {id}</code> is run "
               "again once the disk is writable."),
        "zh": ("<b>已撤銷實盤交易 — 未儲存</b>\n\n- 用戶: <code>{id}</code>\n- 此撤銷僅在本次機器人程序中生效：<"
               "code>users.json</code> 無法寫入（{cls}）。\n- 重啟後會遗失：除非磁碟可寫入後再次執行 <code>/revo"
               "ke_live {id}</code>，否則此用戶在下次重啟後又能實盤交易。"),
    },
    "set_tier_usage": {
        "en": "<b>Usage</b>\n\n<code>/set_tier &lt;telegram_id | web:id&gt; &lt;tier&gt;</code>\n\nTiers: {tiers}\n\nWhat each tier includes on this bot: /tier. Live trading is never part of a tier; /grant_live decides it.",
        "zh": "<b>用法</b>\n\n<code>/set_tier &lt;telegram_id | web:id&gt; &lt;tier&gt;</code>\n\n等級: {tiers}\n\n各等級在本機器人包含的功能：/tier。實盤交易從不屬於任何等級，由 /grant_live 決定。",
    },
    "invalid_tier": {
        "en": "Invalid tier: <code>{tier}</code>\nValid: {valid}",
        "zh": "無效的等級: <code>{tier}</code>\n有效值: {valid}",
    },
    "set_tier_result": {
        "en": "<b>TIER UPDATED</b>\n\n- User: <b>{name}</b> (<code>{id}</code>)\n- Tier: {tier_label}\n- Role: <code>{role}</code>",
        "zh": "<b>等級已更新</b>\n\n- 用戶: <b>{name}</b> (<code>{id}</code>)\n- 等級: {tier_label}\n- 角色: <code>{role}</code>",
    },
    "tier_changed": {
        "en": "<b>Your tier changed</b>\n\nYour tier is now: {tier_label}\n/tier shows what it includes.",
        "zh": "<b>你的等級已變更</b>\n\n你目前的等級: {tier_label}\n/tier 會列出它包含的功能。",
    },
    "set_tier_failed": {"en": "Failed to update tier.", "zh": "更新等級失敗。"},
    "set_tier_web_admin": {
        "en": "The operator tier needs a linked Telegram account. A website-only member can be basic, pro or elite.",
        "zh": "營運者等級需要已連結的 Telegram 帳戶。僅使用網站的會員可設為 basic、pro 或 elite。",
    },
    "no_registered_users": {"en": "<b>No registered users</b>", "zh": "<b>沒有已註冊的用戶</b>"},
    "users_header": {"en": "<b>REGISTERED USERS</b>  ({n} total)", "zh": "<b>已註冊用戶</b>  (共 {n} 位)"},
    "users_more": {"en": "Showing last 15 of {n}", "zh": "顯示最近 15 筆，共 {n} 筆"},

    # ── LLM commands (prose only; code/config blocks stay English) + misc ──
    "admin_only_llm_set": {
        "en": "<b>Admin only</b>\n\nChanging the LLM provider/key is restricted to admins.",
        "zh": "<b>僅限管理員</b>\n\n變更 LLM 供應商／金鑰僅限管理員。",
    },
    "admin_only_llm_reset": {
        "en": "<b>Admin only</b>\n\nResetting the LLM provider/key is restricted to admins.",
        "zh": "<b>僅限管理員</b>\n\n重設 LLM 供應商／金鑰僅限管理員。",
    },
    "llm_security_warning": {
        "en": "<b>Security warning:</b> API keys should only be set in private chats with the bot. Your message containing the key will be deleted.",
        "zh": "<b>安全警告：</b>API 金鑰只應在與機器人的私訊中設定。包含金鑰的訊息將被刪除。",
    },
    "llm_provider_updated": {
        "en": "<b>LLM PROVIDER UPDATED</b>\n{sep}\n- Provider: <code>{provider}</code>\n- Model: <code>{model}</code>\n- Status: 🟢 active",
        "zh": "<b>LLM 供應商已更新</b>\n{sep}\n- 供應商: <code>{provider}</code>\n- 模型: <code>{model}</code>\n- 狀態: 🟢 運作中",
    },
    "llm_update_failed": {
        "en": "<b>LLM UPDATE FAILED</b>\n\n{msg}",
        "zh": "<b>LLM 更新失敗</b>\n\n{msg}",
    },
    "llm_status_title": {"en": "<b>LLM STATUS</b>", "zh": "<b>LLM 狀態</b>"},
    "llm_config_reset": {
        "en": "<b>LLM CONFIG RESET</b>\n{sep}\n- {msg}\n- Status: 🟢 using .env defaults",
        "zh": "<b>LLM 設定已重設</b>\n{sep}\n- {msg}\n- 狀態: 🟢 使用 .env 預設值",
    },
    "llm_tiers_title": {"en": "<b>Multi-Tier LLM Routing</b>", "zh": "<b>多層級 LLM 路由</b>"},
    "rate_limit": {"en": "Rate limit. Wait a moment.", "zh": "請求過於頻繁，請稍候。"},

    # ── /status dashboard text card + /open_positions text fallback ──
    "status_title": {"en": "RUNECLAW STATUS", "zh": "RUNECLAW 狀態"},
    "val_active": {"en": "ACTIVE", "zh": "運作中"},
    "val_halted": {"en": "HALTED", "zh": "已停止"},
    "val_live": {"en": "LIVE", "zh": "實盤"},
    "val_paper": {"en": "PAPER", "zh": "模擬"},
    "hdr_engine": {"en": "Engine", "zh": "引擎"},
    "hdr_capital": {"en": "Capital", "zh": "資金"},
    "hdr_risk": {"en": "Risk", "zh": "風險"},
    "lbl_state": {"en": "State", "zh": "狀態"},
    "val_state_active": {"en": "Active", "zh": "運作中"},
    "val_state_halted": {"en": "Halted (circuit breaker)", "zh": "已停止（熔斷）"},
    "lbl_mode": {"en": "Mode", "zh": "模式"},
    "lbl_market_bias": {"en": "Market Bias", "zh": "市場偏向"},
    "lbl_pending_ideas": {"en": "Pending Ideas", "zh": "待處理建議"},
    "lbl_last_tick": {"en": "Last tick", "zh": "上次循環"},
    "val_ago": {"en": "ago", "zh": "前"},
    "val_loop_stalled": {"en": "the loop looks stalled", "zh": "循環似乎停滯"},
    "val_next_tick_in": {"en": "next due in", "zh": "下次預計"},
    "lbl_last_phase_timeout": {"en": "Tick phase timed out", "zh": "循環階段逾時"},
    "val_exceeded_cap": {"en": "exceeded its", "zh": "超過"},
    "lbl_phase_headroom": {"en": "Slowest tick phase", "zh": "最慢循環階段"},
    "lbl_sltp_monitor": {"en": "SL/TP monitor", "zh": "止損／止盈監控"},
    # The position guard (`position_guard_line`).
    # A side where the venue holds more than the record (`venue_excess_line`).
    "lbl_venue_excess": {"en": "Venue holds more than the record",
                         "zh": "交易所持倉多於記錄"},
    "val_excess_unstopped": {"en": "the extra has no stop of the bot's",
                             "zh": "多出部分沒有機器人的止損"},
    "val_excess_whole_tpsl": {"en": "the position's TP/SL covers it",
                              "zh": "倉位的止盈止損涵蓋它"},
    "val_excess_cover_unread": {"en": "stop cover unread", "zh": "止損覆蓋未讀取"},
    "val_and_more": {"en": "and {n} more", "zh": "另有 {n} 個"},
    "lbl_position_guard": {"en": "Position guard", "zh": "倉位守護"},
    "val_guard_off": {"en": "off — resting orders are read once a tick",
                      "zh": "已關閉 — 掛單每個循環只讀取一次"},
    "val_guard_every": {"en": "every {s}s", "zh": "每 {s} 秒"},
    "val_guard_not_run": {"en": "not run yet", "zh": "尚未運行"},
    "val_guard_timeout": {"en": "last pass timed out — the tick still reads resting orders",
                          "zh": "上次檢查逾時 — 循環仍會讀取掛單"},
    "val_guard_error": {"en": "last pass failed — the tick still reads resting orders",
                        "zh": "上次檢查失敗 — 循環仍會讀取掛單"},
    "val_guard_stale": {"en": "no recent pass", "zh": "近期沒有檢查"},
    "val_guard_idle": {"en": "nothing resting", "zh": "沒有掛單"},
    "val_guard_read": {"en": "{n} resting order(s) read", "zh": "已讀取 {n} 張掛單"},
    "val_sltp_unknown_short": {"en": "not recorded", "zh": "未記錄"},
    "val_sltp_ran": {"en": "ran this tick", "zh": "本次循環已執行"},
    "val_sltp_backstop": {"en": "tick ended early — back-stop watched the stops",
                          "zh": "循環提前結束 — 由後備機制看守止損"},
    "val_sltp_unwatched": {"en": "DID NOT RUN — open positions unwatched",
                           "zh": "未執行 — 持倉無人看守"},
    "val_sltp_backstop_failed": {"en": "back-stop FAILED — open positions unwatched",
                                 "zh": "後備機制失敗 — 持倉無人看守"},
    "val_sltp_unknown": {"en": "not recorded — the engine has not completed a tick",
                         "zh": "未記錄 — 引擎尚未完成一次循環"},
    "val_ticks": {"en": "ticks", "zh": "次循環"},
    # ONE key, not nine fragments. Composing this sentence from "signals at",
    # "each needs", "against a", "cap" … forced an empty zh value for a word
    # Chinese absorbs into its neighbour, which test_i18n rightly rejects —
    # and a sentence assembled from word-order-dependent scraps is not
    # translatable in the first place.
    "fmt_session_skipped": {
        "en": "\u23f8 {classes} skipped this sweep \u2014 US session closed (resumes at the open)",
        "zh": ("\u23f8 \u672c\u8f2a\u7565\u904e {classes} \u2014 "
               "\u7f8e\u80a1\u4f11\u5e02\uff08\u958b\u76e4\u5f8c\u6062\u5fa9\uff09"),
    },
    "fmt_monitor_checks_down": {
        "en": ("\U0001f6a8 Alerting degraded: <b>{n}</b> monitor check(s) down "
               "\u2014 <code>{names}</code> (their alerts are not being raised)"),
        "zh": ("\U0001f6a8 \u8b66\u5831\u529f\u80fd\u964d\u7d1a\uff1a<b>{n}</b> "
               "\u500b\u76e3\u63a7\u6aa2\u67e5\u6545\u969c \u2014 <code>{names}</code>"
               "\uff08\u5176\u8b66\u5831\u672a\u80fd\u767c\u51fa\uff09"),
    },
    "fmt_monitor_checks_unread": {
        "en": "\u26aa Alerting state unread \u2014 the monitor did not answer",
        "zh": "\u26aa \u8b66\u5831\u72c0\u614b\u672a\u8b80\u53d6 \u2014 \u76e3\u63a7\u5668\u7121\u56de\u61c9",
    },
    "fmt_analyze_budget_short": {
        "en": ("\U0001f4c9 Analyze budget short: <b>{of}</b> signals at {per:.1f}s "
               "each needs ~{needed:.0f}s against a {cap:.0f}s cap — about "
               "<b>{fits}</b> fit, <b>{short}</b> will not be analysed. "
               "Lower TOP_MOVERS_COUNT or raise SCAN_ANALYSIS_CONCURRENCY."),
        "zh": ("\U0001f4c9 分析預算不足：<b>{of}</b> 個訊號，每個 {per:.1f} 秒，"
               "共需約 {needed:.0f} 秒，但上限為 {cap:.0f} 秒 — 約 <b>{fits}</b> "
               "個可完成，<b>{short}</b> 個不會被分析。請調低 TOP_MOVERS_COUNT "
               "或調高 SCAN_ANALYSIS_CONCURRENCY。"),
    },
    # The same shortfall, measured on a batch that was ITSELF cut short. Its
    # rate omits the analyses that had not finished — the slow ones — so every
    # figure here is a bound. A whole sentence rather than a clause spliced
    # into the one above, for the reason recorded at the top of this block.
    "fmt_analyze_budget_short_floor": {
        "en": ("\U0001f4c9 Analyze budget short: <b>{of}</b> signals at "
               "\u2265{per:.1f}s each against a {cap:.0f}s cap \u2014 "
               "<b>at least {short}</b> will not be analysed. The rate comes "
               "from a batch that was itself cut short ({measured_from} of "
               "{measured_of} attempted), so the real shortfall is larger. Lower "
               "TOP_MOVERS_COUNT or raise SCAN_ANALYSIS_CONCURRENCY."),
        "zh": ("\U0001f4c9 分析預算不足：<b>{of}</b> 個訊號，每個至少 {per:.1f} 秒，"
               "上限為 {cap:.0f} 秒 \u2014 <b>至少 {short}</b> 個不會被分析。"
               "此速率來自一個同樣被中斷的批次（已嘗試 {measured_from}／"
               "{measured_of}），因此實際缺口更大。請調低 TOP_MOVERS_COUNT "
               "或調高 SCAN_ANALYSIS_CONCURRENCY。"),
    },
    "fmt_analyze_budget_gave_up_cost": {
        "en": ("<b>{gave_up}</b> of those {attempts} attempts gave up at the per-symbol cap and analysed nothing — ab"
            "out {cost:.0f}s of the phase. Lowering ANALYSIS_TIMEOUT_SEC is what shortens that."),
        "zh": ("其中 <b>{gave_up}</b>／{attempts} 次嘗試在單一標的上限處放棄，未完成任何分析 — 約佔該階段 {cost:.0f} "
            "秒。調低 ANALYSIS_TIMEOUT_SEC 才能縮短這段時間。"),
    },
    "fmt_analyze_budget_gave_up": {
        "en": ("<b>{gave_up}</b> of those {attempts} attempts gave up at the per-symbol cap and analysed nothing. Low"
            "ering ANALYSIS_TIMEOUT_SEC is what shortens that."),
        "zh": ("其中 <b>{gave_up}</b>／{attempts} 次嘗試在單一標的上限處放棄，未完成任何分析。調低 ANALYSIS_TIMEOUT_S"
            "EC 才能縮短這段時間。"),
    },
    "fmt_analyze_budget_attempt_basis": {
        "en": ("This rate counts ATTEMPTS — the give-up count was not recorded for that batch, so a symbol that hit t"
            "he per-symbol cap and analysed nothing is in it, and the shortfall is a floor for that reason as well."),
        "zh": ("此速率計算的是「嘗試次數」— 該批次未記錄放棄次數，因此觸及單一標的上限、未完成分析的標的也包含在內，"
            "缺口同樣是下限。"),
    },
    # The tick error the engine measured, for the breaker alert and /status.
    # No cause is named beyond the exception class: an alert that guesses a
    # subsystem sends an operator to the wrong one, which is how 37 timed-out
    # ticks got blamed on the exchange.
    "fmt_tick_error": {
        "en": ("\u26a0\ufe0f Last tick error: <code>{etype}</code> "
               "(<b>{count}</b> in a row)."),
        "zh": ("\u26a0\ufe0f 最近一次循環錯誤：<code>{etype}</code>"
               "（連續 <b>{count}</b> 次）。"),
    },
    "fmt_tick_error_phase": {
        "en": " Last phase timeout was <code>{phase}</code>, which may or may "
              "not be related.",
        "zh": " 最近一次階段逾時為 <code>{phase}</code>，未必相關。",
    },
    "fmt_tick_error_unknown": {
        "en": ("\u26a0\ufe0f The tick failed and no error detail was "
               "recorded \u2014 grep the log for <code>Engine tick error</code>."),
        "zh": ("\u26a0\ufe0f 循環失敗，但未記錄錯誤細節 \u2014 "
               "請在日誌中搜尋 <code>Engine tick error</code>。"),
    },
    "val_peak_of": {"en": "peak of", "zh": "峰值／上限"},
    "val_peak_at": {"en": "peak at", "zh": "峰值時間"},
    "val_last_run": {"en": "last run", "zh": "最近一次"},
    "val_cap_hit": {"en": "cap hit, tick cancelled", "zh": "已達上限，循環取消"},
    "val_signals_done": {"en": "signals attempted before it was cancelled",
                         "zh": "在取消前已嘗試分析的訊號"},
    "val_analysed": {"en": "analysed",
                   "zh": "已分析"},
    "val_gave_up_short": {"en": "gave up at the per-symbol cap",
                        "zh": "達單一標的上限而放棄"},
    "val_errored": {"en": "failed with an error",
                  "zh": "因錯誤失敗"},
    "val_cancelled": {"en": "still running when the phase was cancelled",
                    "zh": "階段取消時仍在執行"},
    "val_waiting": {"en": "waiting", "zh": "等待中"},
    "lbl_limit_word": {"en": "limit", "zh": "上限"},
    "open_positions_n": {"en": "Open Positions ({n})", "zh": "持倉 ({n})"},
    "val_none": {"en": "None", "zh": "無"},
    "lbl_on_exchange": {"en": "on exchange", "zh": "於交易所"},
    "untracked_outside": {"en": "Untracked — opened outside bot", "zh": "未追蹤 — 在機器人外開倉"},
    # Adoption provenance on the /positions card. t() falls back to English
    # for languages without an entry.
    "adopted_position": {"en": "Adopted from exchange", "zh": "已從交易所接管"},
    "adopted_levels_exchange": {"en": "Adopted — SL/TP are the exchange's own levels", "zh": "已接管 — 止損/止盈為交易所原有設定"},
    "adopted_levels_inherited": {"en": "Adopted — SL/TP inherited from the strategy record", "zh": "已接管 — 止損/止盈繼承自策略記錄"},
    "adopted_levels_default": {"en": "Adopted — SL/TP are 3%/6% SAFETY DEFAULTS, review and tighten", "zh": "已接管 — 止損/止盈為 3%/6% 安全預設值，請檢查並收緊"},
    "open_pos_empty": {
        "en": "No open positions right now.\nSay \"scan\" or \"analyze BTC\" to find setups.",
        "zh": "目前沒有持倉。\n輸入「掃描」或「分析 BTC」來尋找機會。",
    },
    # A mark that could not be fetched is UNKNOWN, never break-even. These
    # three keys exist so the position card can say so instead of printing
    # "+0.0% ($0.00)" over a price it never read.
    "pnl_unknown": {"en": "P&L unknown", "zh": "盈虧未知"},
    "val_bias_unread": {"en": "unread \u2014 macro calendar unavailable", "zh": "未讀取 \u2014 宏觀日曆不可用"},
    "price_unread": {"en": "price unavailable", "zh": "無法取得價格"},
    "total_partial": {
        "en": "total excludes {n} position(s) with no price",
        "zh": "總計不含 {n} 個無法取得價格的持倉",
    },
    # The executor's closed-trade record did not read in full, so a figure
    # over it covers part of the record. The English is
    # realized_totals.CLOSED_RECORD_UNREAD, which the English-only cards
    # print; a test pins the two as one sentence.
    "closed_record_unread": {
        "en": "Closed-trade records could not be read — figures here are incomplete, not zero.",
        "zh": "已平倉交易紀錄無法完整讀取 — 此處數字不完整，並非為零。",
    },
    # What the clock can do to a position: bot/core/time_exits.py renders
    # these on /positions, the detail card and /livepositions.
    "tx_head": {
        "en": "⏱ Time exits: {rules}",
        "zh": "⏱ 時間出場：{rules}",
    },
    "tx_after_r": {
        "en": "after {h} if under {r}R",
        "zh": "持有 {h} 後若低於 {r}R",
    },
    "tx_after_fee": {
        "en": "after {h} unless in profit after fees",
        "zh": "持有 {h} 後除非扣除手續費後獲利",
    },
    "tx_after_any": {
        "en": "after {h} whatever the R",
        "zh": "持有 {h} 後不論 R 值",
    },
    "tx_in": {
        "en": "in {d}",
        "zh": "{d} 後",
    },
    "tx_due": {
        "en": "due now",
        "zh": "即刻執行",
    },
    "tx_armed": {
        "en": "armed",
        "zh": "已啟動",
    },
    "tx_armed_r": {
        "en": "armed, at {r}R",
        "zh": "已啟動，目前 {r}R",
    },
    "tx_armed_fee": {
        "en": "armed, in profit after fees",
        "zh": "已啟動，扣除手續費後獲利中",
    },
    "tx_r_inert": {
        "en": "The R-based exits do not run: this position's 1R cannot be read.",
        "zh": "以 R 為準的出場不會執行：無法讀取此持倉的 1R。",
    },
    "tx_no_thesis": {
        "en": (
            "⏱ No time exits: adopted with no recorded strategy, so it closes "
            "only at its stop or target."
        ),
        "zh": "⏱ 無時間出場：此為接管的持倉，沒有記錄策略，只會在止損或止盈時平倉。",
    },
    "tx_off": {
        "en": "⏱ No time exits run on this bot: positions close at their stop or target.",
        "zh": "⏱ 此機器人不執行時間出場：持倉只在止損或止盈時平倉。",
    },
    "tx_practice": {
        "en": "⏱ No time exits run on a practice position: it closes at its stop or target.",
        "zh": "⏱ 模擬持倉不執行時間出場：只在止損或止盈時平倉。",
    },
    "tx_untracked": {
        "en": "⏱ No time exits: the bot has no record of this position, so none run on it.",
        "zh": "⏱ 無時間出場：機器人沒有此持倉的紀錄，因此不會執行任何時間出場。",
    },
    "tx_more": {
        "en": "Time exits for {n} more: open each on /positions.",
        "zh": "另外 {n} 個持倉的時間出場：請在 /positions 逐一查看。",
    },

    # ── Account commands (/link, /unlink, /me, /sync) ──
    "link_already_linked": {
        "en": "This Telegram is already linked to a RUNECLAW account.\nUse /unlink to disconnect first.",
        "zh": "此 Telegram 已連結到一個 RUNECLAW 帳號。\n請先使用 /unlink 解除連結。",
    },
    "link_prompt": {
        "en": "Link your RUNECLAW account\n\n1. Register / log in at {url}\n2. Go to Dashboard and copy your link token\n3. Send: /link <token>",
        "zh": "連結你的 RUNECLAW 帳號\n\n1. 於 {url} 註冊／登入\n2. 前往儀表板複製你的連結權杖\n3. 傳送: /link <token>",
    },
    "link_token_invalid": {
        "en": "Token invalid or expired (tokens last 10 minutes).\nGenerate a new one at {url}",
        "zh": "權杖無效或已過期（權杖有效 10 分鐘）。\n請於 {url} 重新產生",
    },
    "link_validate_failed": {
        "en": "Could not validate token. Please try again in a moment.",
        "zh": "無法驗證權杖，請稍後再試。",
    },
    "link_unreachable": {
        "en": "Could not reach the website to validate your token.\nPlease try again in a moment.",
        "zh": "無法連線到網站以驗證權杖。\n請稍後再試。",
    },
    # RC-2026-026: the bot-side row at this website user's id belongs to a
    # different account. Refusing is the only safe answer -- linking would hand
    # this person another user's API keys and trade history -- and the message
    # says an operator is needed, because the user cannot resolve it themselves.
    "link_id_conflict": {
        "en": "Could not link this account.\n\nAn existing bot record uses the same"
              " internal id, so linking would connect you to somebody else's data."
              " Nothing was changed. Please contact support and quote your account"
              " email — an operator has to separate the two records.",
        "zh": "無法連結此帳號。\n\n既有的機器人紀錄使用相同的內部 ID，連結會讓你連到"
              "其他人的資料。系統未做任何變更。請聯繫客服並提供你的帳號電子郵件 —"
              "需要由操作員分離這兩筆紀錄。",
    },
    "link_other_account": {
        "en": "This Telegram account is already linked to another RUNECLAW account.\nUse /unlink first, then link the correct account.",
        "zh": "此 Telegram 帳號已連結到另一個 RUNECLAW 帳號。\n請先使用 /unlink，再連結正確的帳號。",
    },
    # "You now have full access to RUNECLAW. Try: /scan /portfolio /fullscan"
    # was the same defect as the old registration welcome, one file over.
    # Linking joins a WEBSITE account to this chat; it grants no bot commands
    # at all. On any bot with an allowlist configured — which is every live
    # deployment, since is_live() requires TELEGRAM_CHAT_ID — the three
    # commands it named were refused on the next tap. Say what linking is for,
    # and keep bot access as the separate thing it is.
    "link_success": {
        # "/sync pushes an update" was dropped: /sync pushed a $10,000 default
        # from a table nothing writes onto the AGENT's published record, and
        # pushes nothing now (see `cmd_sync`).
        "en": "Linked.\n\nAccount: {email}\nPlan: {plan}\n\nYour dashboard at {url} now"
              " mirrors this chat. /me shows the account.\n\n"
              "Bot commands are separate — if /scan says you're not approved,"
              " that's the operator's allowlist, not this link.",
        "zh": "已連結。\n\n帳號: {email}\n方案: {plan}\n\n你在 {url} 的儀表板現在會同步這個對話。"
              "/me 查看帳號。\n\n"
              "機器人指令是另一回事 — 如果 /scan 顯示尚未通過審核，那是操作員的白名單，與這個連結無關。",
    },
    "unlink_partial_unknown": {
        "en": "Unlinked from {email} on the bot.\n\nI could not reach the website to"
              " clear its half, so it may still show this Telegram as connected."
              " Disconnect it there too, or run /unlink again once the site is back.",
        "zh": "已在機器人端解除與 {email} 的連結。\n\n但我無法連線到網站清除它那一半，"
              "所以網站可能仍顯示此 Telegram 為已連結。請一併在網站上解除，"
              "或等網站恢復後再執行一次 /unlink。",
    },
    "unlink_partial_refused": {
        "en": "Unlinked from {email} on the bot.\n\nThe website declined to clear its"
              " half — its records disagree with mine. Disconnect Telegram in your"
              " account settings there as well.",
        "zh": "已在機器人端解除與 {email} 的連結。\n\n但網站拒絕清除它那一半 —"
              "它的紀錄與我的不一致。請另外到網站的帳號設定中解除 Telegram 連結。",
    },
    "unlink_not_linked": {
        "en": "This Telegram is not linked to any account.",
        "zh": "此 Telegram 未連結任何帳號。",
    },
    "unlink_success": {
        "en": "Unlinked from {email}.\nYour data is preserved. Use /link to reconnect.",
        "zh": "已與 {email} 解除連結。\n你的資料已保留。使用 /link 重新連結。",
    },
    # /me printed Equity, Open P&L and Trades from `user_portfolio`, a table
    # nothing writes, so every account read $10000.00 / $0.00 / 0. The card
    # says where the account is read instead.
    "me_account": {
        "en": "<b>Your RUNECLAW Account</b>\n\nEmail:    <code>{email}</code>\n"
              "Plan:     <code>{plan}</code>\n\n"
              "LLM: <code>{llm}</code> | Notifications: <code>{notif}</code>\n\n"
              "Your balance and trades are not stored with this account. Your"
              " dashboard reads them from the bot each time it loads: {url}/dashboard",
        "zh": "<b>你的 RUNECLAW 帳號</b>\n\n電郵:    <code>{email}</code>\n"
              "方案:     <code>{plan}</code>\n\n"
              "LLM: <code>{llm}</code> | 通知: <code>{notif}</code>\n\n"
              "你的餘額與交易不儲存在此帳號中。儀表板每次載入時都會向機器人讀取：{url}/dashboard",
    },
    # /sync pushes nothing. It used to answer "Dashboard synced. Equity:
    # $10000.00" over a push of `user_portfolio`'s defaults onto the AGENT's
    # record; the caller's own dashboard reads their account from the bot
    # when it loads, so there is no copy to update and none was sent.
    "sync_nothing_to_push": {
        "en": "Nothing to push. Your dashboard asks the bot for your account each"
              " time it loads, so there is no separate copy to update — nothing"
              " was sent.\n\nView it at: {url}/dashboard",
        "zh": "沒有需要推送的內容。你的儀表板每次載入時都會直接向機器人讀取你的帳號，"
              "所以沒有另一份副本需要更新 — 這次沒有傳送任何資料。\n\n檢視: {url}/dashboard",
    },
    # ── /scan <venue> (bot/core/venue_scan.py) — three outcomes, not two ──
    "venue_scan_ack": {
        "en": "🔍 <b>Scanning {venue}…</b> reading its own market list — the card follows in a few seconds.",
        "zh": "🔍 <b>正在掃描 {venue}…</b> 讀取該交易所自己的市場清單 — 結果卡片幾秒後送達。",
    },
    "venue_scan_unreachable": {
        "en": ("🔴 <b>{venue} did not answer</b> — nothing was scanned. That is a failed read, "
               "not an empty market.\n<code>{detail}</code>"),
        "zh": ("🔴 <b>{venue} 沒有回應</b> — 沒有掃描任何東西。這是讀取失敗，不是空的市場。\n"
               "<code>{detail}</code>"),
    },
    "venue_scan_empty": {
        "en": ("⚪ <b>{venue}</b> answered with {markets} markets and none cleared the volume "
               "floor — nothing to show, and that is a measurement."),
        "zh": ("⚪ <b>{venue}</b> 回應了 {markets} 個市場，但沒有一個超過成交量門檻 — "
               "無可顯示，這是實際量測的結果。"),
    },
    "venue_scan_header": {
        "en": "🔎 <b>{venue} scan</b> — top {n} of {markets} markets by 24h move",
        "zh": "🔎 <b>{venue} 掃描</b> — 依 24 小時漲跌排序，{markets} 個市場中的前 {n} 名",
    },
    "venue_scan_list": {
        "en": ("🏦 <b>Venues you can scan</b> — <code>/scan &lt;venue&gt;</code> reads a venue's "
               "own market list, whether or not you trade there:"),
        "zh": ("🏦 <b>可掃描的交易所</b> — <code>/scan &lt;venue&gt;</code> "
               "會讀取該交易所自己的市場清單，不論你是否在那裡交易："),
    },
}


# ── The other twelve languages: locales/<code>.json ──────────────────────────
LOCALES_DIR = Path(__file__).with_name("locales")


def _load_locales() -> None:
    """Merge ``locales/<code>.json`` into ``_STRINGS`` for every supported
    language that is not inline.

    Only keys the English table defines are taken — a locale cannot invent a
    key — and a file that is missing or unreadable is logged and skipped, so
    that language reads English per item rather than taking the bot down at
    import. The suite, not the runtime, is where a missing translation fails.
    """
    for code in SUPPORTED_LANGS:
        if code in _INLINE_LANGS:
            continue
        path = LOCALES_DIR / f"{code}.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            _log.error("i18n: locale %s unreadable (%s) — falling back to English", code, exc)
            continue
        if not isinstance(data, dict):
            _log.error("i18n: locale %s is not an object — falling back to English", code)
            continue
        for key, text in data.items():
            if key in _STRINGS and isinstance(text, str) and text.strip():
                _STRINGS[key][code] = text


_load_locales()


def t(key: str, lang: str = DEFAULT_LANG, **kwargs) -> str:
    """
    Get translated string.

    Args:
        key: Translation key (e.g. "welcome_pending")
        lang: Language code — one of SUPPORTED_LANGS
        **kwargs: Placeholder values for {name}, {asset}, etc.

    Returns:
        Translated string with placeholders filled in.
        Falls back to English if key or language not found.
    """
    entry = _STRINGS.get(key)
    if entry is None:
        return key  # return the key itself as fallback

    text = entry.get(lang, entry.get("en", key))

    if kwargs:
        try:
            text = text.format(**kwargs)
        except (KeyError, IndexError):
            pass  # return template with unfilled placeholders

    return text


def ui_lang(code) -> str:
    """The dictionary language for a chat language code.

    The model answers in any language `chat_language_name` knows; the bot's
    own card text exists in the languages `SUPPORTED_LANGS` names. So "es"
    reads the Spanish chrome around a Spanish answer, "zh-TW" reads the
    Traditional Chinese chrome, "sw" reads the English chrome around a
    Swahili answer, and an empty or unknown code reads English — never a bare
    key. One mapping, used by the gateway and the handler alike.
    """
    s = str(code or "").strip().lower().replace("_", "-")
    if not s:
        return DEFAULT_LANG
    if s in SUPPORTED_LANGS:
        return s
    base = s.split("-", 1)[0]
    return base if base in SUPPORTED_LANGS else DEFAULT_LANG


def get_user_lang(users_db, tg_id: str) -> str:
    """Get language preference for a user. Defaults to 'en'."""
    if users_db is None:
        return DEFAULT_LANG
    user = users_db.get(tg_id)
    if user and isinstance(user, dict):
        lang = user.get("lang", DEFAULT_LANG)
        # A record can carry anything; only a string is a language code.
        return lang if isinstance(lang, str) else DEFAULT_LANG
    return DEFAULT_LANG


def get_user_lang_raw(users_db, tg_id: str):
    """The user's EXPLICITLY-set UI language, or None if they never chose one.
    Unlike ``get_user_lang`` (which defaults to 'en'), this preserves the
    'unset' signal so callers can fall back to auto-detection (e.g. the
    Telegram ``language_code``)."""
    if users_db is None:
        return None
    user = users_db.get(tg_id)
    if user and isinstance(user, dict):
        return user.get("lang")
    return None


def set_user_lang(users_db, tg_id: str, lang: str) -> bool:
    """Set language preference for a user. Returns True if successful."""
    if lang not in SUPPORTED_LANGS:
        return False
    if users_db is None:
        return False
    # Prefer a first-class, audited store method when available.
    setter = getattr(users_db, "set_lang", None)
    if callable(setter):
        return bool(setter(tg_id, lang))
    user = users_db.get(tg_id)
    if user and isinstance(user, dict):
        user["lang"] = lang
        # UserStore uses _users dict + _save()
        with users_db._lock:
            users_db._users[str(tg_id)] = user
            users_db._save()
        return True
    return False


# ── Chat reply-language (LLM-localized, broader than the UI dictionary) ───────
#
# The UI dictionary covers the fourteen web languages; the chat LLM can reply
# in more. We map a BCP-47/ISO code (as Telegram sends in `language_code`, or
# as the web pref carries) to an English language NAME to instruct the model.
# Region subtags are stripped (pt-BR -> pt). English / empty / unknown -> "",
# meaning "no directive, default English" — so this never forces a language we
# can't name.
_CHAT_LANG_NAMES = {
    "en": "English", "zh": "Chinese", "es": "Spanish", "fr": "French",
    "de": "German", "pt": "Portuguese", "ru": "Russian", "ja": "Japanese",
    "ko": "Korean", "ar": "Arabic", "hi": "Hindi", "tr": "Turkish",
    "it": "Italian", "id": "Indonesian", "vi": "Vietnamese", "th": "Thai",
    "nl": "Dutch", "pl": "Polish", "uk": "Ukrainian", "fa": "Persian",
    "ms": "Malay", "fil": "Filipino", "tl": "Filipino", "bn": "Bengali",
    "ur": "Urdu", "sv": "Swedish", "no": "Norwegian", "da": "Danish",
    "fi": "Finnish", "cs": "Czech", "el": "Greek", "he": "Hebrew",
    "ro": "Romanian", "hu": "Hungarian",
}


def normalize_lang(code) -> str:
    """Lowercase and strip any region subtag: 'pt-BR' / 'zh_TW' -> 'pt' / 'zh'."""
    if not code:
        return ""
    return str(code).strip().lower().replace("_", "-").split("-")[0]


def chat_language_name(code) -> str:
    """English name of the language to reply in, or '' for English/empty/unknown
    (meaning: no directive — the default English persona stands)."""
    base = normalize_lang(code)
    if not base or base == "en":
        return ""
    return _CHAT_LANG_NAMES.get(base, "")


# What a person might type after `/lang` besides a code or a name: the usual
# abbreviations, the names without their accents, and the Chinese ways of
# saying "Chinese". Nothing here guesses — a word that is not listed answers
# None and the caller shows the keyboard instead.
_LANG_ALIASES = {
    "eng": "en", "jp": "ja", "kr": "ko", "cn": "zh", "tw": "zh", "hk": "zh",
    "中文": "zh", "繁體": "zh", "繁中": "zh", "繁体中文": "zh",
    "traditional chinese": "zh", "mandarin": "zh",
    "espanol": "es", "castellano": "es", "portugues": "pt", "brazilian": "pt",
    "francais": "fr", "turkce": "tr", "nihongo": "ja", "hangul": "ko",
    "hangugeo": "ko", "russkiy": "ru", "русский язык": "ru",
    "arabic": "ar", "arabe": "ar", "عربي": "ar", "hindi": "hi", "हिंदी": "hi",
}


def resolve_lang_choice(text) -> Optional[str]:
    """``/lang <what the user typed>`` → a dictionary language code, or None.

    Accepts a code ("fr", "pt-BR", "zh_TW"), the language's own name
    ("Français", "日本語"), its English name ("French") or an alias above.
    Anything else — including a language the model can answer in but the
    dictionary does not carry — is None, so the caller shows the keyboard
    rather than silently keeping, or guessing, a language.
    """
    s = " ".join(str(text or "").split()).lower()
    if not s:
        return None
    code = s.replace("_", "-")
    if code in SUPPORTED_LANGS:
        return code
    base = code.split("-", 1)[0]
    if "-" in code and base in SUPPORTED_LANGS:
        return base
    for lang, native in SUPPORTED_LANGS.items():
        if s == native.lower():
            return lang
    for lang, name in _CHAT_LANG_NAMES.items():
        if lang in SUPPORTED_LANGS and s == name.lower():
            return lang
    return _LANG_ALIASES.get(s)
