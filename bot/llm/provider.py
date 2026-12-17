"""
RUNECLAW — Multi-Provider LLM System
====================================
Supports: OpenAI, Anthropic Claude, Google Gemini, Groq, Mistral,
          DeepSeek, Together AI, Ollama (local), and any OpenAI-compatible endpoint.

BYOK (Bring Your Own Key): operators supply their own API key via .env
or at runtime via Telegram /setllm command. Keys are never logged.

Author: Humanoid Traders — RuneMule
"""

from __future__ import annotations

import os
import re
import hashlib
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Optional

from bot.llm.flags import CHAT_FALLBACK_HAIKU, flag_on


# ════════════════════════════════════════════════════════════
#  PROVIDER REGISTRY
# ════════════════════════════════════════════════════════════

class LLMProvider(str, Enum):
    """All supported LLM providers. OpenAI-compatible ones share the same client."""
    OPENAI        = "openai"          # OpenAI — GPT-4o, GPT-4-turbo, o1
    ANTHROPIC     = "anthropic"       # Claude 3.5 Sonnet / Opus (native SDK)
    GEMINI        = "gemini"          # Google Gemini via OpenAI-compat endpoint
    GROQ          = "groq"            # Groq — llama3, mixtral (very fast, free tier)
    MISTRAL       = "mistral"         # Mistral AI — mistral-large, codestral
    DEEPSEEK      = "deepseek"        # DeepSeek — deepseek-chat, deepseek-coder
    TOGETHER      = "together"        # Together AI — many open models
    OLLAMA        = "ollama"          # Local Ollama — fully private, no cost
    OPENROUTER    = "openrouter"      # OpenRouter — routes to 100+ models
    ALIBABA       = "alibaba"         # Alibaba Cloud / DashScope — Qwen models
    GROK          = "grok"            # xAI Grok (api.x.ai, OpenAI-compatible)
    RUNECLAW      = "runeclaw"        # In-house fine-tuned RUNECLAW model (self-hosted)
    CUSTOM        = "custom"          # Any OpenAI-compatible base URL


# Provider metadata — refreshed 2026-07 to current model names (Anthropic Sonnet
# 5 is the live Sonnet tier; admin routing uses it). Non-Anthropic IDs are left
# as-is unless independently verified — a wrong model id breaks live LLM calls,
# so operators switch models via the admin controls / LLM_TIER_*_MODEL env after
# validating on the replay/backtest harness. Runtime tier defaults are unchanged.
PROVIDER_CATALOG: dict[LLMProvider, dict] = {
    LLMProvider.OPENAI: {
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o",
        "recommended_models": ["gpt-4o", "gpt-4o-mini", "gpt-4-turbo", "o1-mini"],
        "sdk": "openai",
        "free_tier": False,
        "speed": "medium",
        "cost": "high",
        "notes": "Best reasoning. gpt-4o-mini for cost savings at lower quality.",
        "get_key_url": "https://platform.openai.com/api-keys",
    },
    LLMProvider.ANTHROPIC: {
        "base_url": "https://api.anthropic.com",
        "default_model": "claude-sonnet-5",
        "recommended_models": ["claude-fable-5", "claude-opus-4-8", "claude-sonnet-5",
                               "claude-haiku-4-5-20251001"],
        "sdk": "anthropic",
        "free_tier": False,
        "speed": "medium",
        "cost": "medium",
        "notes": ("Excellent reasoning, strong safety. Fable 5 is the top tier "
                  "($10/$50 per MTok — ULTRA routing only), Opus 4.8 for deep "
                  "analysis, Haiku for speed."),
        "get_key_url": "https://console.anthropic.com/",
    },
    LLMProvider.GEMINI: {
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "default_model": "gemini-3.5-flash",
        "recommended_models": ["gemini-3.5-flash", "gemini-3.1-pro", "gemini-3-pro"],
        "sdk": "openai",
        "free_tier": True,         # Most generous free tier — unlimited rate-limited
        "speed": "fast",
        "cost": "very_low",
        "notes": ("Best free tier (2026). Gemini 3.5 Flash (fast, agentic) + 3.1 Pro "
                  "(strongest reasoning). 1M+ context, strong JSON output. The 2.5 "
                  "line was superseded by the 3.x generation."),
        "get_key_url": "https://aistudio.google.com/apikey",
    },
    LLMProvider.GROQ: {
        "base_url": "https://api.groq.com/openai/v1",
        "default_model": "openai/gpt-oss-20b",
        "recommended_models": ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.6-27b"],
        "sdk": "openai",
        "free_tier": True,         # Free tier with rate limits
        "speed": "very_fast",      # <1s per call — Groq hardware
        "cost": "very_low",
        "notes": ("FASTEST inference. Free tier. Best for high-frequency scans. "
                  "Groq retired the llama-3.3/3.1-instant models (June 2026) — the "
                  "GPT-OSS open-weight models are the current default."),
        "get_key_url": "https://console.groq.com/keys",
    },
    LLMProvider.MISTRAL: {
        "base_url": "https://api.mistral.ai/v1",
        "default_model": "mistral-large-latest",
        "recommended_models": ["mistral-large-latest", "mistral-small-latest"],
        "sdk": "openai",
        "free_tier": False,
        "speed": "fast",
        "cost": "low",
        "notes": "Good balance of quality and cost. European provider.",
        "get_key_url": "https://console.mistral.ai/api-keys/",
    },
    LLMProvider.DEEPSEEK: {
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "recommended_models": ["deepseek-chat", "deepseek-reasoner"],
        "sdk": "openai",
        "free_tier": False,
        "speed": "medium",
        "cost": "very_low",        # ~$0.14/M in, $0.28/M out — vs OpenAI GPT-4o $2.50/$10
        "notes": ("★ Best value BYOK pick: ~$0.14/$0.28 per MTok — a strong "
                  "agentic-finance reasoner at a fraction of GPT-4o/Claude cost. "
                  "deepseek-reasoner for deep analysis, deepseek-chat for speed."),
        "get_key_url": "https://platform.deepseek.com/api_keys",
    },
    LLMProvider.TOGETHER: {
        "base_url": "https://api.together.xyz/v1",
        "default_model": "meta-llama/Llama-3-70b-chat-hf",
        "recommended_models": [
            "meta-llama/Llama-3-70b-chat-hf",
            "mistralai/Mixtral-8x22B-Instruct-v0.1",
        ],
        "sdk": "openai",
        "free_tier": True,
        "speed": "medium",
        "cost": "low",
        "notes": "100+ open-source models. Good for experimentation.",
        "get_key_url": "https://api.together.ai/settings/api-keys",
    },
    LLMProvider.OLLAMA: {
        # Env-overridable for the same reason RUNECLAW's is: "self-hosted" no
        # longer means "on this machine". The workaround until now was to
        # point RUNECLAW_LLM_BASE_URL at Ollama and let it masquerade as a
        # different provider — the comment on that entry still says to.
        "base_url": os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1"),
        "default_model": "llama3",
        "recommended_models": ["llama3", "qwen2.5", "deepseek-v2", "gemma2"],
        "sdk": "openai",
        "free_tier": True,
        "speed": "variable",
        "cost": "zero",
        "notes": "100% private. No data leaves your machine. Needs GPU for speed.",
        "get_key_url": "https://ollama.com/download",
    },
    LLMProvider.OPENROUTER: {
        "base_url": "https://openrouter.ai/api/v1",
        "default_model": "anthropic/claude-sonnet-5",
        "recommended_models": [
            "anthropic/claude-sonnet-5",
            "openai/gpt-4o",
            "google/gemini-2.0-flash-001",
            "meta-llama/llama-3.1-70b-instruct:free",
        ],
        "sdk": "openai",
        "free_tier": True,
        "speed": "variable",
        "cost": "variable",
        "notes": "Single key for 100+ models. Great for quick switching.",
        "get_key_url": "https://openrouter.ai/keys",
    },
    LLMProvider.ALIBABA: {
        "base_url": "https://hackathon.bitgetops.com/v1",
        "default_model": "qwen3.6-plus",
        "recommended_models": ["qwen3.6-plus", "qwen3.6-flash"],
        "sdk": "openai",
        "free_tier": False,
        "speed": "fast",
        "cost": "low",
        "notes": "Alibaba Cloud Qwen via Bitget Hackathon endpoint. $30 credits included.",
        "get_key_url": "https://dashscope.console.aliyun.com/apiKey",
    },
    LLMProvider.GROK: {
        "base_url": "https://api.x.ai/v1",
        "default_model": os.getenv("XAI_MODEL", "grok-4.5"),
        "recommended_models": ["grok-4.5", "grok-4.3", "grok-4.1-fast"],
        "sdk": "openai",
        "free_tier": False,        # paid, but operator-funded as the FREE-USER chat model
        "speed": "fast",
        "cost": "medium",          # grok-4.5 ≈ $2 in / $6 out per MTok (2026-07)
        "notes": ("xAI Grok (api.x.ai, OpenAI-compatible). Operator-funded as the "
                  "free-user chat model (quota-capped, 5 questions/day) — default "
                  "grok-4.5 (~$2/$6 per MTok); grok-4.3 is cheaper (~$1.25/$2.50). "
                  "Set the exact id via XAI_MODEL."),
        "get_key_url": "https://console.x.ai/",
    },
    LLMProvider.RUNECLAW: {
        # The in-house fine-tuned RUNECLAW model (Llama 3.1 8B + LoRA), served
        # from any OpenAI-compatible runtime the operator controls. Default is
        # vLLM's port; for Ollama set RUNECLAW_LLM_BASE_URL=http://localhost:11434/v1.
        # Keyless by default (local serving); RUNECLAW_LLM_API_KEY secures a
        # remote endpoint and is vault-managed like every other provider key.
        "base_url": os.getenv("RUNECLAW_LLM_BASE_URL", "http://localhost:8000/v1"),
        "default_model": os.getenv("RUNECLAW_LLM_MODEL", "runeclaw-v6"),
        "recommended_models": ["runeclaw-v6"],
        "sdk": "openai",
        "free_tier": True,
        "speed": "fast",
        "cost": "zero",
        "notes": "In-house fine-tuned RUNECLAW model. Self-hosted (vLLM/Ollama), fully private, zero per-token cost. See docs/RUNECLAW_LLM.md.",
        "get_key_url": None,
    },
    LLMProvider.CUSTOM: {
        "base_url": "",
        "default_model": "",
        "recommended_models": [],
        "sdk": "openai",
        "free_tier": None,
        "speed": "unknown",
        "cost": "unknown",
        "notes": "Any OpenAI-compatible endpoint. Set LLM_BASE_URL in .env.",
        "get_key_url": None,
    },
}


# ════════════════════════════════════════════════════════════
#  MULTI-TIER LLM ROUTING
# ════════════════════════════════════════════════════════════

class LLMTier(str, Enum):
    """Task tiers — each can be routed to a different provider."""
    SCAN = "scan"             # High-frequency scans: needs speed, tolerates lower quality
    THESIS = "thesis"         # Trade thesis generation: needs strong reasoning + JSON
    LEARNING = "learning"     # Reflection / macro learner: needs depth, can be slower
    CHAT = "chat"             # User Q&A via Telegram: balanced speed + quality


# Default tier-to-provider routing.
# Operators can override individual tiers via env:
#   LLM_TIER_SCAN_PROVIDER=groq
#   LLM_TIER_THESIS_PROVIDER=gemini
#   LLM_TIER_LEARNING_PROVIDER=gemini
#   LLM_TIER_CHAT_PROVIDER=groq
#
# When a tier env is not set, falls back to the primary LLM_PROVIDER.
# Free-tier routing (non-admin, no BYOK key): Groq for the high-frequency,
# latency-sensitive tiers (genuinely free + fastest inference) and Gemini for the
# reasoning tiers (most generous free tier, 1M context). Anthropic stays reserved
# for admin. Model ids refreshed 2026-07: Groq retired llama-3.3/3.1-instant (use
# the GPT-OSS open-weight models), and Gemini 2.5 was superseded by the 3.x line.
#: THE CHAT MODEL, for every caller (owner's call, 2026-10-21: "just the chat
#: will do in this model; we keep our own runeclaw model for trades analysis
#: and signals"). Claude Haiku 5.5 bills $0.10 / $0.50 per MTok, a twentieth of
#: Sonnet 5, and the operator holds prepaid credit for it. Scan, thesis and
#: learning keep their own routes; only LLMTier.CHAT moves.
#:
#: `low` effort is Anthropic's recommendation for chat on this model: thinking
#: is on by default (medium) and counts toward max_tokens, and a chat reply
#: does not repay the deeper default.
CHAT_HAIKU_MODEL = "claude-haiku-5-5"
CHAT_HAIKU_EFFORT = "low"

#: THE ONE EXCEPTION TO "THE OPERATOR'S CLAUDE KEY IS ADMIN-ONLY". A non-admin
#: caller may resolve to Anthropic only on the CHAT tier and only on a model
#: named here, so a table edit or /settier that names Sonnet or Fable for
#: members, or Haiku for a thesis, still falls through to the cheap routes.
#: The spend stays fenced by the free-chat quota (bot/web/chat_quota.py turns
#: on when this route is funded) and by the combined daily LLM cap.
MEMBER_CHAT_ANTHROPIC_MODELS = frozenset({CHAT_HAIKU_MODEL})


def anthropic_route_allowed(tier: "LLMTier", model: str, is_admin: bool) -> bool:
    """Whether a caller may be handed the operator's Anthropic key for
    ``tier`` on ``model``: always for an admin, and for anyone else only on
    the chat tier with a model in MEMBER_CHAT_ANTHROPIC_MODELS."""
    if is_admin:
        return True
    return (tier == LLMTier.CHAT
            and (model or "").strip().lower() in MEMBER_CHAT_ANTHROPIC_MODELS)


DEFAULT_TIER_ROUTING: dict[LLMTier, dict] = {
    LLMTier.SCAN: {
        "provider": LLMProvider.GROQ,
        "model": "openai/gpt-oss-20b",
        "reason": "Groq is the fastest + genuinely-free inference — handles high-frequency scans without burning any paid quota",
    },
    LLMTier.THESIS: {
        "provider": LLMProvider.GEMINI,
        "model": "gemini-3.5-flash",
        "reason": "Anthropic is reserved for admin (see ADMIN_TIER_ROUTING) — Gemini 3.5 Flash is the best free-tier reasoning for a trade thesis otherwise",
    },
    LLMTier.LEARNING: {
        "provider": LLMProvider.GEMINI,
        "model": "gemini-3.5-flash",
        "reason": "1M+ context, strong at reflection/analysis, free tier for occasional use",
    },
    LLMTier.CHAT: {
        "provider": LLMProvider.ANTHROPIC,
        "model": CHAT_HAIKU_MODEL,
        "effort": CHAT_HAIKU_EFFORT,
        "reason": ("Chat runs on Claude Haiku 5.5 on the operator's key — the one "
                   "Anthropic route a non-admin may take (MEMBER_CHAT_ANTHROPIC_MODELS); "
                   "the free-chat cap still applies, and Grok answers when it fails"),
    },
}


# Admin tier routing — premium models for all tasks.
# Used when the requesting user is in ADMIN_TELEGRAM_IDS. This is the ONLY
# routing table that should ever reference LLMProvider.ANTHROPIC, save the one
# named exception in DEFAULT_TIER_ROUTING (chat on Claude Haiku 5.5, see
# MEMBER_CHAT_ANTHROPIC_MODELS) — the operator's Claude key is otherwise
# reserved for admin use, and resolve_tier_config() enforces this with a hard
# guard regardless of what any other table or env override says.
ADMIN_TIER_ROUTING: dict[LLMTier, dict] = {
    LLMTier.SCAN: {
        "provider": LLMProvider.ANTHROPIC,
        "model": "claude-sonnet-5",
        "reason": "Admin premium: full Sonnet reasoning for scan analysis",
    },
    LLMTier.THESIS: {
        "provider": LLMProvider.ANTHROPIC,
        "model": "claude-sonnet-5",
        "reason": "Admin premium: Sonnet for trade thesis generation",
    },
    LLMTier.LEARNING: {
        "provider": LLMProvider.ANTHROPIC,
        "model": "claude-sonnet-5",
        "reason": "Admin premium: Sonnet for deep reflection and learning",
    },
    LLMTier.CHAT: {
        "provider": LLMProvider.ANTHROPIC,
        "model": CHAT_HAIKU_MODEL,
        "effort": CHAT_HAIKU_EFFORT,
        "reason": "Admin: Claude Haiku 5.5 for chat, the same model every caller gets",
    },
}


# ULTRA admin routing — Claude Fable 5 (Anthropic's most capable model) on the
# deep-reasoning tiers, Sonnet 5 on the latency-sensitive ones. Opt-in ONLY
# (env LLM_ULTRA_ENABLED or admin /ultra) because Fable 5 costs 2x Opus
# ($10/$50 per MTok) — the operator chooses the spend, never a default.
# Same admin-only Anthropic guard as ADMIN_TIER_ROUTING: non-admin callers
# can never resolve into this table.
#
# `effort` maps to Fable 5's output_config.effort (thinking is always on for
# the Fable/Mythos family — the `thinking` parameter itself is rejected, so
# effort is the depth dial). Scan/chat stay on Sonnet 5: burning $10/MTok on
# high-frequency scans buys latency, not quality.
ULTRA_TIER_ROUTING: dict[LLMTier, dict] = {
    LLMTier.SCAN: {
        "provider": LLMProvider.ANTHROPIC,
        "model": "claude-sonnet-5",
        "reason": "Ultra: Sonnet keeps high-frequency scans fast and affordable",
    },
    LLMTier.THESIS: {
        "provider": LLMProvider.ANTHROPIC,
        "model": "claude-fable-5",
        "effort": "high",
        "reason": "Ultra: Fable 5 deep reasoning for trade theses",
    },
    LLMTier.LEARNING: {
        "provider": LLMProvider.ANTHROPIC,
        "model": "claude-fable-5",
        "effort": "max",
        "reason": "Ultra: Fable 5 max effort for reflection/learning (infrequent)",
    },
    LLMTier.CHAT: {
        "provider": LLMProvider.ANTHROPIC,
        "model": CHAT_HAIKU_MODEL,
        "effort": CHAT_HAIKU_EFFORT,
        "reason": "Ultra: chat stays on Claude Haiku 5.5, the same model every caller gets",
    },
}


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


# Runtime ULTRA switch — boot default from LLM_ULTRA_ENABLED, toggled live by
# the admin /ultra command. Applies only to admin routing resolution.
_ULTRA_MODE: bool = _env_flag("LLM_ULTRA_ENABLED")


def is_ultra_mode() -> bool:
    """True when admin routing resolves through ULTRA_TIER_ROUTING."""
    return _ULTRA_MODE


def set_ultra_mode(enabled: bool, primary_config=None) -> tuple[bool, str]:
    """Toggle ULTRA admin routing. Returns (ok, detail).

    Enabling requires a usable Anthropic key (same fail-loud-at-set-time rule
    as set_tier_override) — an ultra mode that silently falls back to cheap
    routing would misrepresent what the operator is paying for."""
    global _ULTRA_MODE
    if enabled:
        from bot.llm import key_health as _kh
        _src, _key = _kh.pick_anthropic_key(primary_config, BYOK._runtime_config)
        if not _key:
            return False, ("no Anthropic key found — set ANTHROPIC_API_KEY or "
                           "/setllm anthropic <key> first")
        _ULTRA_MODE = True
        return True, ("ULTRA ON — admin thesis/learning → claude-fable-5 "
                      "(effort high/max), scan → claude-sonnet-5, chat → "
                      f"{CHAT_HAIKU_MODEL}. Fable 5 bills $10/$50 per MTok.")
    _ULTRA_MODE = False
    return True, ("ULTRA OFF — admin routing back to claude-sonnet-5 "
                  f"(chat stays on {CHAT_HAIKU_MODEL}).")


def _admin_routing() -> dict:
    """The admin routing table in effect (ULTRA when toggled on)."""
    return ULTRA_TIER_ROUTING if _ULTRA_MODE else ADMIN_TIER_ROUTING


# Elite user-tier routing — best non-Anthropic models, cheap scan (LLM
# Optimization Plan P2). Anthropic/Claude is reserved for admin only — see
# resolve_tier_config()'s hard non-admin guard, which refuses to hand out the
# operator's Claude key regardless of what any routing table says.
ELITE_TIER_ROUTING: dict[LLMTier, dict] = {
    LLMTier.SCAN: {"provider": LLMProvider.GROQ, "model": "openai/gpt-oss-120b",
                   "reason": "Elite: fast scan on the larger open-weight model"},
    LLMTier.THESIS: {"provider": LLMProvider.GEMINI, "model": "gemini-3.1-pro",
                     "reason": "Elite: Gemini 3.1 Pro — strongest non-Anthropic reasoning for thesis"},
    LLMTier.LEARNING: {"provider": LLMProvider.GEMINI, "model": "gemini-3.1-pro",
                       "reason": "Elite: Gemini 3.1 Pro reasoning for learning"},
    LLMTier.CHAT: {"provider": LLMProvider.GEMINI, "model": "gemini-3.1-pro",
                   "reason": "Elite: Gemini 3.1 Pro for chat"},
}

# Pro user-tier routing — mid models (LLM Optimization Plan P2).
PRO_TIER_ROUTING: dict[LLMTier, dict] = {
    LLMTier.SCAN: {"provider": LLMProvider.GROQ, "model": "openai/gpt-oss-20b",
                   "reason": "Pro: fast/free scan on Groq"},
    LLMTier.THESIS: {"provider": LLMProvider.GEMINI, "model": "gemini-3.5-flash",
                     "reason": "Pro: Gemini 3.5 Flash thesis"},
    LLMTier.LEARNING: {"provider": LLMProvider.GEMINI, "model": "gemini-3.5-flash",
                       "reason": "Pro: Gemini 3.5 Flash learning"},
    LLMTier.CHAT: {"provider": LLMProvider.GROQ, "model": "openai/gpt-oss-20b",
                   "reason": "Pro: fast Groq chat"},
}

# Map a user TIER (from the user store) to its premium routing table. Tiers not
# listed here (basic / free / unknown) use the existing default routing — they
# are never downgraded. "admin" keeps using the is_admin path.
USER_TIER_ROUTING: dict[str, dict] = {
    "admin": ADMIN_TIER_ROUTING,
    "elite": ELITE_TIER_ROUTING,
    "pro": PRO_TIER_ROUTING,
}


def member_chat_on_operator_key() -> bool:
    """True when members' chat runs on the operator's Anthropic key: the
    default chat route is a member-allowed Anthropic model, no
    LLM_TIER_CHAT_PROVIDER pins chat elsewhere, and a key exists in the
    candidate order resolve_tier_config uses. bot/web/chat_quota turns the
    free-chat cap on when this is True, because that key's credit is what the
    cap protects now, as it protected the Grok budget before.

    A chat tier pinned elsewhere reaches that key one way: the Haiku
    fallback (`LLM_CHAT_FALLBACK_HAIKU`, off by default) behind a primary
    that is not Anthropic. With the switch off a pin answers False, as it
    always did."""
    pinned = os.getenv("LLM_TIER_CHAT_PROVIDER", "").strip().lower()
    if pinned:
        if (pinned == LLMProvider.ANTHROPIC.value or not flag_on(CHAT_FALLBACK_HAIKU)
                or not anthropic_route_allowed(LLMTier.CHAT, CHAT_HAIKU_MODEL, False)):
            return False
    else:
        route = DEFAULT_TIER_ROUTING.get(LLMTier.CHAT, {})
        if (route.get("provider") != LLMProvider.ANTHROPIC
                or not anthropic_route_allowed(LLMTier.CHAT, route.get("model", ""), False)):
            return False
    from types import SimpleNamespace

    from bot.llm import key_health as _kh
    primary = SimpleNamespace(provider=os.getenv("LLM_PROVIDER", "").strip().lower(),
                              api_key=os.getenv("LLM_API_KEY", ""))
    _src, key = _kh.pick_anthropic_key(primary, BYOK._runtime_config)
    return bool(key)


def routing_for_user_tier(user_tier) -> "Optional[dict]":
    """Premium routing table for a user tier, or None to use default routing."""
    if not user_tier:
        return None
    return USER_TIER_ROUTING.get(str(user_tier).strip().lower())


# ── Runtime tier overrides (admin /settier) ─────────────────────────
# {LLMTier: {"provider": LLMProvider, "model": str}} — set at runtime by the
# operator to promote a tier without a restart or env edit (THE promotion
# path after a winning /llmab shadow A/B: `/settier chat runeclaw`).
# Highest priority in resolve_tier_config; the non-admin Anthropic guard
# still applies on every resolution.
_RUNTIME_TIER_OVERRIDES: dict = {}

_PROVIDER_KEY_ENV = {
    LLMProvider.GEMINI: "GEMINI_API_KEY",
    LLMProvider.ANTHROPIC: "ANTHROPIC_API_KEY",
    LLMProvider.GROQ: "GROQ_API_KEY",
    LLMProvider.DEEPSEEK: "DEEPSEEK_API_KEY",
    LLMProvider.OPENAI: "OPENAI_API_KEY",
    LLMProvider.ALIBABA: "ALIBABA_API_KEY",
    LLMProvider.MISTRAL: "MISTRAL_API_KEY",
    LLMProvider.TOGETHER: "TOGETHER_API_KEY",
    LLMProvider.OPENROUTER: "OPENROUTER_API_KEY",
    LLMProvider.GROK: "XAI_API_KEY",
    LLMProvider.RUNECLAW: "RUNECLAW_LLM_API_KEY",
}

def optional_provider_key(provider: "LLMProvider") -> str:
    """The key for a keyless provider that happens to sit behind auth, or "".

    NOT A MAP, AND NOT A ROW IN `_PROVIDER_KEY_ENV`. Both constraints are
    real and they pull in opposite directions:

    * `_PROVIDER_KEY_ENV` is not a key lookup — it is the contract between
      `/setllm` and `/vault`. A row there means the command writes that
      secret to the operator vault and the card audits the slot. `/setllm
      ollama` takes no key by design (`test_a_keyless_provider_stores_nothing`),
      so a row would make `/vault` report an OLLAMA_API_KEY slot nothing
      fills — the fourth instance of the drift that file exists to stop.
    * A second `{LLMProvider.X: "ENV"}` literal in this module is itself the
      defect `test_there_is_exactly_one_provider_to_key_map` forbids: four
      copies once existed carrying 11, 8, 6 and 7 providers, and the short
      ones failed silently for exactly the providers they forgot.

    So: an explicit branch, not a table. One provider needs this today. A
    second one is a deliberate line of code rather than a quiet dict entry,
    which is the right amount of friction for a map that has gone wrong four
    times.

    `_KEYLESS_PROVIDERS` means "does not REQUIRE a key", not "cannot use
    one" — an Ollama reached over a tunnel usually sits behind an auth proxy.
    Set the variable and the Authorization header is attached; leave it unset
    and nothing changes.
    """
    if provider is LLMProvider.OLLAMA:
        return os.getenv("OLLAMA_API_KEY", "").strip()
    return ""

_KEYLESS_PROVIDERS = (LLMProvider.OLLAMA, LLMProvider.RUNECLAW)


def provider_key_env(provider: LLMProvider | str) -> str:
    """The env var holding this provider's key, or "" if it has none.

    Accepts an ``LLMProvider`` or the lowercase string a command parsed.

    THE MAP ABOVE HAS BEEN COPIED TWICE AND WAS WRONG BOTH TIMES. The first
    copy is recorded ten lines into `set_provider` — "was a local copy of 7 of
    the 11", so a client built for Grok, Mistral, OpenRouter or Together came
    up keyless with its key sitting in the environment. The second lived in
    `/setllm` and carried 10 of the 11: `grok` was missing, so
    `/setllm grok <key>` switched the provider, answered "LLM provider
    updated", and stored NOTHING — under a help text promising the key is
    "stored ENCRYPTED in the operator vault". Free-user chat routes to Grok
    and falls back "if XAI_API_KEY is unset", so it fell back on every
    restart, and `/vault` reported XAI_API_KEY missing however many times the
    operator set it.

    Both copies were written because the map was private. It stays private;
    this is the door, so the next caller extends the map instead of retyping
    a subset of it.
    """
    try:
        p = provider if isinstance(provider, LLMProvider) else LLMProvider(str(provider).lower())
    except ValueError:
        return ""
    return _PROVIDER_KEY_ENV.get(p, "")


def settable_key_envs() -> frozenset[str]:
    """Every env var `/setllm <provider> <key>` can actually write.

    `/vault` names the command that fills each managed secret, and it decided
    that by asking whether the NAME ends `_API_KEY` — which is a guess about
    what a key is for, not a reading of what any command does. It sent
    `ONCHAIN_API_KEY` (a Glassnode/Arkham/Nansen key), `HYPERLIQUID_API_KEY`
    (an exchange key) and `LLM_API_KEY` (the generic default, which no
    invocation of that command sets) to `/setllm`. Membership here is the
    reading: a key is settable by that command exactly when some provider
    maps to it.
    """
    return frozenset(_PROVIDER_KEY_ENV.values())

# ── Env-keyed fallback chains ────────────────────────────────────────
#: The providers a call falls through to when its routed one fails, in
#: order. Each step is ``(provider, model, admin_only)``; ``model=None`` means
#: the catalogue's `default_model` for that provider, so the chain follows the
#: catalogue instead of drifting from it. The key env comes from
#: `_PROVIDER_KEY_ENV`.
#:
#: These were two literal lists — one in `TelegramHandler._llm_chat`, one in
#: `Analyzer._try_llm_fallback` — and each carried model ids this file's own
#: catalogue had retired: `gemini-2.0-flash`, two generations behind the
#: Gemini default, and `llama-3.3-70b-versatile`, which the Groq entry above
#: records as RETIRED (June 2026). A fallback runs on the day the routed
#: provider is down, so a dead id in it is a failure nothing observes until
#: that day. `tests/test_llm_fallback_chains.py` pins every id here to one the
#: catalogue still recommends and one `bot/core/cost.py` can price.
#:
#: `admin_only` marks the operator's reserved Anthropic key: a non-admin
#: caller never falls through to it, matching `resolve_tier_config`.
FALLBACK_CHAINS: dict[str, tuple[tuple[LLMProvider, Optional[str], bool], ...]] = {
    # Chat: Claude Haiku 5.5 is the chat tier itself (DEFAULT_TIER_ROUTING);
    # when it fails — the prepaid credit runs out, the key is condemned —
    # Grok, the model chat ran on before, answers first, then the free and
    # cheap tiers. The admin-only Haiku 4.5 step stays for an admin whose
    # chat tier is pinned elsewhere. Groq and DeepSeek close the chain (7 Dec
    # 2026): the analysis chain could already use their keys, and the week
    # the tunnel answered 530 and the Anthropic key hit its usage limit, such
    # a key could not answer one chat message. Every provider the analysis
    # chain can ask is a chat step too
    # (tests/test_llm_fallback_chains.py).
    "chat": (
        (LLMProvider.GROK, None, False),
        (LLMProvider.GEMINI, None, False),
        (LLMProvider.ANTHROPIC, "claude-haiku-4-5-20251001", True),
        (LLMProvider.ALIBABA, None, False),
        (LLMProvider.GROQ, None, False),
        (LLMProvider.DEEPSEEK, None, False),
    ),
    # Analysis (the trade thesis): the cheap chain, the paid key for the
    # operator's own engine, then DeepSeek as the last inexpensive reasoner.
    "analysis": (
        (LLMProvider.ALIBABA, "qwen3.6-flash", False),
        (LLMProvider.GEMINI, None, False),
        (LLMProvider.GROQ, None, False),
        (LLMProvider.ANTHROPIC, None, True),
        (LLMProvider.DEEPSEEK, None, False),
    ),
}


def fallback_chain(kind: str, *, is_admin: bool = False
                   ) -> list[tuple[LLMProvider, str, str]]:
    """``[(provider, key_env, model)]`` for one chain, with the admin-only
    steps only when ``is_admin``.

    An unknown ``kind`` answers ``[]``: a caller naming a chain this table
    lacks falls through to nothing, not to a chain built for a different
    job. A provider with no key env or no resolvable model is left out for
    the same reason.
    """
    out: list[tuple[LLMProvider, str, str]] = []
    for provider, model, admin_only in FALLBACK_CHAINS.get(kind, ()):
        if admin_only and not is_admin:
            continue
        key_env = _PROVIDER_KEY_ENV.get(provider, "")
        resolved = model or str(PROVIDER_CATALOG.get(provider, {}).get("default_model") or "")
        if not key_env or not resolved:
            continue
        out.append((provider, key_env, resolved))
    return out

#: Seconds one fallback attempt may take in chat: the figure every step of
#: `fallback_chain("chat")` is given by its caller.
CHAT_FALLBACK_TIMEOUT_SEC = 20.0


def chat_haiku_fallback(chat_cfg: "LLMConfig", primary_config: "LLMConfig", *,
                        is_admin: bool = False) -> Optional["LLMConfig"]:
    """The chat tier's FIRST fallback while `LLM_CHAT_FALLBACK_HAIKU` is on:
    Claude Haiku 5.5 at low effort, or None when there is none to offer.

    For a chat primary that is not Anthropic (the self-hosted model, in
    practice). `FALLBACK_CHAINS["chat"]` would take it to Grok, and its
    Anthropic step is Haiku 4.5 for admins only; this puts the model members
    already chat on by default ahead of that chain, for members and admins.

    It opens no new door. The caller must pass `anthropic_route_allowed` for
    the chat tier on this model (the member exception, unchanged), and the
    key comes through key_health's candidate order, so a key a real 401
    condemned is stepped over here as it is on the default route. No key
    anywhere answers None: never a keyless Anthropic config.

    The config is an ordinary candidate to its callers, so the per-endpoint
    breaker and the dollar gates apply to it like any other paid step.
    """
    if not flag_on(CHAT_FALLBACK_HAIKU):
        return None
    if chat_cfg is None or chat_cfg.provider == LLMProvider.ANTHROPIC:
        return None
    if not anthropic_route_allowed(LLMTier.CHAT, CHAT_HAIKU_MODEL, is_admin):
        return None
    from bot.llm import key_health as _kh
    _src, key = _kh.pick_anthropic_key(primary_config, BYOK._runtime_config)
    if not key:
        return None
    catalog = PROVIDER_CATALOG.get(LLMProvider.ANTHROPIC, {})
    return LLMConfig(
        provider=LLMProvider.ANTHROPIC,
        api_key=key,
        model=CHAT_HAIKU_MODEL,
        base_url=catalog.get("base_url", ""),
        effort=CHAT_HAIKU_EFFORT,
        timeout_seconds=CHAT_FALLBACK_TIMEOUT_SEC,
    )


#: The only tier names an `LLM_TIER_{N}_PROVIDER` variable can name. Anything
#: else is read by nobody — see `unbound_tier_env`.
_TIER_NAMES = frozenset(t.value.upper() for t in LLMTier)

#: Hostnames that make a keyless endpoint genuinely keyless. `is_configured()`
#: returns True for OLLAMA/RUNECLAW unconditionally, and that was correct while
#: "keyless" meant "a server on this machine". `RUNECLAW_LLM_BASE_URL` now
#: routinely points at a tunnel that demands an Authorization header, so for
#: DISPLAY the two cases have to be told apart. See `LLMConfig.key_state`.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})

#: How each `LLMConfig.key_state()` reads to a person: (icon, phrase). Lives
#: here, beside the function that produces the values, because THREE surfaces
#: report this and two of them had already drifted. A second copy of the
#: vocabulary is how "keyless_remote" ends up rendered as a tick again on
#: whichever surface forgot to update.
KEY_STATE_TEXT: dict[str, tuple[str, str]] = {
    "key": ("✅", "key set"),
    "keyless_local": ("✅", "keyless — endpoint is on this machine"),
    "keyless_remote": ("⚠️", "no key, and the endpoint is NOT local "
                             "— a remote endpoint usually wants one"),
    "missing": ("❌", "no API key found"),
}


def unbound_tier_env() -> list[str]:
    """`LLM_TIER_*_PROVIDER` variables in the environment that name no tier.

    `LLM_TIER_CHATS_PROVIDER` is read by nothing: the operator sets it,
    restarts, and the tier stays on its default — which looks exactly like the
    variable not working. Nothing anywhere reported this, so the only way to
    find it was to already know the four names.
    """
    bad = []
    for name in os.environ:
        if name.startswith("LLM_TIER_") and name.endswith("_PROVIDER"):
            if name[len("LLM_TIER_"):-len("_PROVIDER")] not in _TIER_NAMES:
                bad.append(name)
    return sorted(bad)


def tier_env_ignored_reason(tier: "LLMTier", primary_config: "LLMConfig") -> str:
    """Why an `LLM_TIER_{N}_PROVIDER` that IS set did not take effect.

    Explains only; it decides nothing. Whether the variable was honoured is
    already answered by `resolve_tier_config` stamping `source` from the branch
    it actually took — asking a second function to re-derive that would be the
    drifting duplicate that #97 was written to remove.

    Returns "" when there is nothing to explain, and says so plainly rather
    than inventing a cause when the reason is not one of the known ones.
    """
    raw = os.getenv(f"LLM_TIER_{tier.value.upper()}_PROVIDER", "").strip()
    if not raw:
        return ""
    try:
        provider = LLMProvider(raw.lower())
    except ValueError:
        return (f"<code>{raw}</code> is not a provider name — "
                f"the override was skipped in silence")
    if provider == LLMProvider.ANTHROPIC:
        return ("Anthropic is never taken from the env: the admin path resolves "
                "it through key health, which skips keys a 401 has condemned")
    if provider in _KEYLESS_PROVIDERS:
        return ""          # keyless providers are always honoured
    key_env = _PROVIDER_KEY_ENV.get(provider, "")
    has_key = bool(os.getenv(key_env, "") if key_env else "")
    if not has_key and provider == primary_config.provider:
        has_key = bool(primary_config.api_key)
    if not has_key:
        return (f"no key for {provider.value} — "
                f"set <code>{key_env or 'its key env var'}</code>")
    return "reason unknown"


#: Tiers a live call actually resolves. LEARNING is pinned and reported, and
#: nothing in the bot asks `resolve_tier_config(LLMTier.LEARNING)`. The card
#: says so. Adding a caller means adding the tier here in the same change —
#: a test scans for the call.
CALLED_TIERS = frozenset({LLMTier.SCAN, LLMTier.THESIS, LLMTier.CHAT})


def tier_report(primary_config: "LLMConfig", *,
                is_admin: bool = True) -> list[dict]:
    """Per-tier facts for every surface that reports routing to an operator.

    ONE COLLECTOR, because there are two surfaces and they had already drifted
    apart: `/llmtiers` resolved with is_admin=False while `/llmstatus` resolved
    with True, and the web dashboard's "LLM Tier Routing" panel did not resolve
    at all — it serialised `DEFAULT_TIER_ROUTING`, a module constant, into
    `/api/state` and presented it as live engine state. Three renderings of one
    fact, three different answers, none of them labelled.

    Every value here is observed. `source` is the branch `resolve_tier_config`
    actually took (it stamps itself); `table_reason` is read from the table
    that WON, never from the default table regardless — a rationale beside a
    route it did not choose is a fabricated justification for a real value.
    """
    reason_tables = {"admin-table": _admin_routing(),
                     "default-table": DEFAULT_TIER_ROUTING}
    rows = []
    for tier in LLMTier:
        cfg = resolve_tier_config(tier, primary_config, is_admin=is_admin)
        env_var = f"LLM_TIER_{tier.value.upper()}_PROVIDER"
        rows.append({
            "tier": tier.value,
            "provider": (cfg.provider.value
                         if isinstance(cfg.provider, LLMProvider)
                         else str(cfg.provider)),
            "model": cfg.model,
            "source": cfg.source,
            "key_state": cfg.key_state(),
            "env_var": env_var,
            "env_value": (os.getenv(env_var, "") or "").strip(),
            # Asked only when the stamp says the pin did not win, so this never
            # second-guesses the resolver.
            "ignored_reason": ("" if cfg.source == "env"
                               else tier_env_ignored_reason(tier, primary_config)),
            "table_reason": str(reason_tables.get(cfg.source, {})
                                .get(tier, {}).get("reason", "")),
            # Read from the canonical map so a card can name the exact
            # variable to set. There is one of these maps and this is it.
            "key_env": _PROVIDER_KEY_ENV.get(cfg.provider, ""),
            "called": tier in CALLED_TIERS,
        })
    return rows


def set_tier_override(tier: "LLMTier", provider: "LLMProvider",
                      model: str = "") -> tuple[bool, str]:
    """Set a runtime routing override for one tier. Returns (ok, detail).

    Validates that the provider is actually usable (a key exists in env, or
    the provider is keyless-local) BEFORE storing — a bad override must fail
    loudly at set time, not silently break every call of that tier."""
    if provider not in _KEYLESS_PROVIDERS and not os.getenv(
            _PROVIDER_KEY_ENV.get(provider, ""), ""):
        return False, (f"no key found for {provider.value} "
                       f"(set {_PROVIDER_KEY_ENV.get(provider, 'its key env')} first)")
    _RUNTIME_TIER_OVERRIDES[tier] = {"provider": provider, "model": model}
    catalog = PROVIDER_CATALOG.get(provider, {})
    return True, (f"{tier.value} → {provider.value}/"
                  f"{model or catalog.get('default_model', 'default')}")


def clear_tier_override(tier: "Optional[LLMTier]" = None) -> int:
    """Clear one tier's runtime override, or all when tier is None."""
    if tier is not None:
        return 1 if _RUNTIME_TIER_OVERRIDES.pop(tier, None) is not None else 0
    n = len(_RUNTIME_TIER_OVERRIDES)
    _RUNTIME_TIER_OVERRIDES.clear()
    return n


def get_tier_overrides() -> dict:
    """Snapshot of the runtime tier overrides (for /llmstatus display)."""
    return {t.value: {"provider": o["provider"].value, "model": o["model"]}
            for t, o in _RUNTIME_TIER_OVERRIDES.items()}


def resolve_tier_config(
    tier: LLMTier,
    primary_config: "LLMConfig",
    is_admin: bool = False,
    routing_override: "Optional[dict]" = None,
) -> "LLMConfig":
    """Resolve LLM config for a specific task tier.

    Priority order:
      0. routing_override: an explicit routing table (e.g. a user-tier table) —
         used directly, like the admin premium path (skips env tier overrides)
      1. Admin routing: if is_admin, use ADMIN_TIER_ROUTING (premium models)
      2. Env override: LLM_TIER_{SCAN|THESIS|LEARNING|CHAT}_PROVIDER + _KEY + _MODEL
      3. Default tier routing (cheap models for non-admin)
      4. Fall back to primary_config (the global LLM_PROVIDER)

    This lets operators run per-user quality tiers: admin gets Sonnet,
    everyone else gets the cheapest route.

    Hard non-admin guard: the operator's Anthropic/Claude key is reserved for
    admin use, with ONE named exception: the chat tier on a model in
    MEMBER_CHAT_ANTHROPIC_MODELS (Claude Haiku 5.5), which is how every
    caller's chat runs. Any other step that would resolve a non-admin to
    LLMProvider.ANTHROPIC (an explicit env tier override, a routing-table
    entry for another tier or model, or the final primary_config fallback)
    is skipped in favor of the next step — see anthropic_route_allowed.
    """
    # 0. Runtime override (admin /settier) — highest priority, applies to
    # every caller of the tier. The non-admin Anthropic guard still holds:
    # an Anthropic override only resolves for admin callers; everyone else
    # falls through to the normal steps below.
    _rt = _RUNTIME_TIER_OVERRIDES.get(tier)
    if _rt is not None:
        _rt_provider = _rt["provider"]
        if (_rt_provider != LLMProvider.ANTHROPIC
                or anthropic_route_allowed(tier, _rt["model"], is_admin)):
            if _rt_provider == LLMProvider.ANTHROPIC:
                from bot.llm import key_health as _kh
                _src, _rt_key = _kh.pick_anthropic_key(
                    primary_config, BYOK._runtime_config)
            else:
                _rt_key = os.getenv(_PROVIDER_KEY_ENV.get(_rt_provider, ""), "")
                if not _rt_key and _rt_provider == primary_config.provider:
                    _rt_key = primary_config.api_key
            if _rt_key or _rt_provider in _KEYLESS_PROVIDERS:
                _rt_catalog = PROVIDER_CATALOG.get(_rt_provider, {})
                return LLMConfig(
                    provider=_rt_provider,
                    api_key=_rt_key or "",
                    model=_rt["model"] or _rt_catalog.get("default_model", ""),
                    base_url=_rt_catalog.get("base_url", ""),
                    source="runtime",
                )
        # No usable key / non-admin Anthropic → normal resolution below.

    # routing_override (user-tier table) or admin → premium routing, skip env
    # tier overrides; otherwise the default cheap routing.
    #
    # EXCEPT WHEN THE OPERATOR HAS NAMED A PROVIDER FOR THIS TIER. An explicit
    # LLM_TIER_{N}_PROVIDER is a deliberate instruction about where this tier
    # runs, and silently ignoring it for admins made the variable look broken:
    # set it, restart, watch the calls still go to the admin table.
    #
    # Done at the GATE, not by inserting a second resolver above the admin
    # branch. The block at "explicit tier env override" below already reads
    # _PROVIDER/_KEY/_MODEL, maps eight providers to their key env vars, allows
    # the keyless local ones, and falls back to the primary key — a second copy
    # would have to be kept in step with all of that, and a drifting duplicate
    # of key resolution is a worse bug than the one being fixed.
    _explicit_tier_provider = os.getenv(
        f"LLM_TIER_{tier.value.upper()}_PROVIDER", "").strip()
    use_table_directly = (routing_override is not None
                          or (is_admin and not _explicit_tier_provider))
    routing = (routing_override if routing_override is not None
               else (_admin_routing() if is_admin else DEFAULT_TIER_ROUTING))

    tier_upper = tier.value.upper()

    # An explicit tier pin is consulted BEFORE the admin premium path, and the
    # ordering is the entire fix.
    #
    # #97 opened the env path for admins by relaxing `use_table_directly`. It
    # had no effect whatsoever, because the admin+Anthropic block below RETURNS
    # without ever consulting that gate — it asks only `is_admin and
    # routing_override is None`. Every entry in ADMIN_TIER_ROUTING is
    # Anthropic, so for any admin holding an Anthropic key the block fired on
    # all four tiers and every LLM_TIER_{N}_PROVIDER was ignored, always.
    # Which is the original symptom #97 was written to cure, surviving the
    # cure: set it, restart, watch the calls still go to the admin table.
    #
    # Moving the env block above it rather than adding a second condition
    # keeps the admin fallback intact: an admin with no pin skips this block on
    # `use_table_directly` and reaches the premium path exactly as before, and
    # an admin whose pin cannot resolve a key falls THROUGH to it and still
    # gets key_health's condemned-key auto-heal. A `not _explicit_tier_provider`
    # guard on the block below would have lost that second case.
    if not use_table_directly:
        tier_provider_str = os.getenv(f"LLM_TIER_{tier_upper}_PROVIDER", "")
        if tier_provider_str:
            try:
                tier_provider = LLMProvider(tier_provider_str.lower())
            except ValueError:
                tier_provider = None

            if tier_provider:
                tier_key = os.getenv(f"LLM_TIER_{tier_upper}_KEY", "")
                tier_model = os.getenv(f"LLM_TIER_{tier_upper}_MODEL", "")

            # If no tier-specific key, try provider-specific env fallbacks
                if not tier_key:
                    # `_PROVIDER_KEY_ENV`, not a local copy. This one carried 8
                    # of the 11 providers — Mistral, OpenRouter and Together
                    # were unreachable, so LLM_TIER_2_PROVIDER=mistral with
                    # MISTRAL_API_KEY set resolved nothing and fell through in
                    # silence. The operator sees a variable that does not work.
                    fallback_env = _PROVIDER_KEY_ENV.get(tier_provider, "")
                    tier_key = os.getenv(fallback_env, "") if fallback_env else ""

                # Still no key? If the tier provider matches primary, use primary key
                if not tier_key and tier_provider == primary_config.provider:
                    tier_key = primary_config.api_key

                # Keyless local providers (Ollama, the self-hosted RUNECLAW
                # model) are valid WITHOUT a key — the key guard below exists
                # to avoid silently running a tier keyless against a hosted
                # API, which doesn't apply to a local endpoint. Without this,
                # LLM_TIER_SCAN_PROVIDER=runeclaw would be silently ignored.
                keyless_ok = tier_provider in (LLMProvider.OLLAMA,
                                               LLMProvider.RUNECLAW)

                # LLM-2: only honor the override when a key is actually
                # available; otherwise fall through to default routing / primary
                # config rather than returning a keyless config that silently
                # runs the tier with no LLM (the default-routing branch below
                # already guards this way with `if alt_key:`).
                # ANTHROPIC IS NEVER TAKEN FROM THE ENV HERE, and the reason
                # is no longer "this branch is non-admin only" — an explicit
                # LLM_TIER_{N}_PROVIDER now brings admins down this path too.
                # The reason is that the admin branch above resolves an
                # Anthropic key through key_health's candidate order, which
                # skips keys a real 401 has condemned and auto-heals onto the
                # next one. Honouring a bare env var for Anthropic would step
                # around that and re-pin the failure it exists to cure.
                if (tier_key or keyless_ok) and tier_provider != LLMProvider.ANTHROPIC:
                    catalog = PROVIDER_CATALOG.get(tier_provider, {})
                    return LLMConfig(
                        provider=tier_provider,
                        api_key=tier_key,
                        model=tier_model or catalog.get("default_model", ""),
                        base_url=catalog.get("base_url", ""),
                        source="env",
                    )

    # Admin + Anthropic route: resolve the KEY through key_health's
    # deterministic candidate order (runtime BYOK > ANTHROPIC_API_KEY >
    # primary .env), skipping keys marked invalid by a real 401. This fixes
    # two recurring failure shapes (live incident 2026-07-11):
    #   1. the old step-2 guard skipped the admin table whenever the PRIMARY
    #      provider was also Anthropic, silently binding every tier to the
    #      primary/BYOK slot — whichever key happened to live there;
    #   2. one stale key in any slot captured the call path forever, with no
    #      path to the other (valid) keys. Now a 401 condemns only that key
    #      and the resolver auto-heals onto the next candidate.
    #
    # Reached only when no explicit tier pin resolved above — see the ordering
    # note there. An admin with no pin still lands here on the first pass.
    #
    # The member chat route (Claude Haiku 5.5, see MEMBER_CHAT_ANTHROPIC_MODELS)
    # resolves its key here too, through the same candidate order, so a
    # condemned key heals for members exactly as it does for the admin.
    if routing_override is None:
        _route = routing.get(tier, {})
        if (_route.get("provider") == LLMProvider.ANTHROPIC
                and anthropic_route_allowed(tier, _route.get("model", ""), is_admin)):
            from bot.llm import key_health as _kh
            _src, _key = _kh.pick_anthropic_key(
                primary_config, BYOK._runtime_config)
            if _key:
                _catalog = PROVIDER_CATALOG.get(LLMProvider.ANTHROPIC, {})
                return LLMConfig(
                    provider=LLMProvider.ANTHROPIC,
                    api_key=_key,
                    model=_route.get("model",
                                     _catalog.get("default_model", "")),
                    base_url=_catalog.get("base_url", ""),
                    effort=_route.get("effort", ""),
                    source="admin-table" if is_admin else "default-table",
                )
            # No Anthropic key anywhere → fall through to the generic steps.

    # 2. Check if the selected routing has a different provider with a key available
    # Non-admin guard: `routing` is ADMIN_TIER_ROUTING when is_admin, so this
    # only excludes Anthropic for the non-admin routing tables (default /
    # per-user-tier), never for the admin table itself.
    default_route = routing.get(tier, {})
    default_provider = default_route.get("provider")
    if (default_provider and default_provider != primary_config.provider
            and (is_admin or default_provider != LLMProvider.ANTHROPIC)):
        # Try to find a key for the default tier provider. Was a local copy
        # of 6 of the 11 providers; a routed tier whose provider was Grok,
        # RUNECLAW, Mistral, OpenRouter or Together found no key here and was
        # skipped as unconfigured.
        fallback_env = _PROVIDER_KEY_ENV.get(default_provider, "")
        alt_key = os.getenv(fallback_env, "") if fallback_env else ""

        # Also check if the primary provider happens to be the default tier provider
        if not alt_key and default_provider.value == (primary_config.provider.value if isinstance(primary_config.provider, LLMProvider) else primary_config.provider):
            alt_key = primary_config.api_key

        if alt_key:
            catalog = PROVIDER_CATALOG.get(default_provider, {})
            return LLMConfig(
                provider=default_provider,
                api_key=alt_key,
                model=default_route.get("model", catalog.get("default_model", "")),
                base_url=catalog.get("base_url", ""),
                source=("user-tier" if routing_override is not None
                        else "admin-table" if is_admin else "default-table"),
            )

    # 3. Fall back to primary config (single-provider mode)
    # Non-admin guard: if the operator's global LLM_PROVIDER is itself
    # Anthropic, a non-admin caller must not be handed it here either.
    # Return an unconfigured stand-in (empty key) instead of a working
    # Anthropic config — callers already treat "not configured" as a signal
    # to degrade gracefully (rule-based logic / "no LLM configured" chat
    # reply), which is exactly the right behavior here: there is no cheap
    # alternative key configured at all, so the tier truly has nothing to
    # route to for this non-admin caller.
    if not is_admin and primary_config.provider == LLMProvider.ANTHROPIC:
        return LLMConfig(provider=primary_config.provider, api_key="",
                         source="blocked")
    # `primary_config` is the caller's object, not ours to relabel — a frozen
    # dataclass copied here so the stamp cannot leak back into the config the
    # analyzer holds and compares.
    return replace(primary_config, source="primary")


# ════════════════════════════════════════════════════════════
#  UPDATED LLM CONFIG
# ════════════════════════════════════════════════════════════

def _env(key: str, default: str = "") -> str:
    return os.getenv(key, default)


def _env_timeout(default: float = 15.0) -> float:
    """LLM_TIMEOUT_SEC as a float, or the default when unset or unparseable.

    Junk reads as UNSET rather than raising: this is evaluated while a config
    object is being constructed, and a bad env var must not take the whole
    LLM stack down at import.
    """
    import os
    raw = os.environ.get("LLM_TIMEOUT_SEC")
    if raw is None:
        return default
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    # A zero or negative ceiling would make asyncio.wait_for fire instantly on
    # every call — configured, and worse than unconfigured.
    return val if val > 0 else default


def _env_top_p() -> Optional[float]:
    """LLM_TOP_P as a float, or None when unset/malformed.

    Read here rather than off CONFIG so building an LLMConfig cannot depend
    on bot.config being importable (this module is imported from it). Mirrors
    `bot.config._env_float_opt`; both keep unset distinct from 1.0, because
    the parameter is OMITTED when unset and a sampling default is the
    provider's to pick, not ours to assert.
    """
    raw = os.getenv("LLM_TOP_P", "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class LLMConfig:
    """
    Extended LLM configuration supporting multiple providers.
    
    Priority order for provider selection:
    1. LLM_PROVIDER env var (explicit)
    2. Inferred from LLM_BASE_URL (if custom endpoint)
    3. Fallback: OPENAI if LLM_API_KEY set, else rule-based
    """
    provider: LLMProvider = LLMProvider(
        _env("LLM_PROVIDER", LLMProvider.OPENAI.value)
    )
    api_key: str = _env("LLM_API_KEY", "")
    model: str = _env("LLM_MODEL", "")               # Auto-selects default if empty
    base_url: str = _env("LLM_BASE_URL", "")         # Override endpoint (for CUSTOM/Ollama)
    temperature: float = 0.3
    #: Nucleus sampling, or None to omit the parameter (provider default).
    #: See CONFIG.llm.top_p — unset is not 1.0, it is "do not send one".
    top_p: Optional[float] = field(default_factory=_env_top_p)
    max_tokens: int = 1024
    #: Wall-clock ceiling for one call. A `default_factory` for the same
    #: reason `top_p` above has one: EVERY `LLMConfig(...)` built inside
    #: `resolve_tier_config` omitted this field, so only the primary branch —
    #: which returns `replace(primary_config, ...)` and inherits the caller's
    #: object — carried a configured value. Thesis, chat, the admin table and
    #: anything set through `/setllm` all silently reverted to 15s, so
    #: LLM_TIMEOUT_SEC looked configured and reached one branch of five.
    #: Patching those branches would leave the next one somebody adds; the
    #: field reading its own default cannot be forgotten.
    #:
    #: Read here rather than from CONFIG because provider.py is imported BY
    #: config.py — the note on `_env_top_p` records the same constraint.
    timeout_seconds: float = field(default_factory=_env_timeout)
    # Reasoning depth (output_config.effort): "" omits the parameter. Sent to
    # the Fable/Mythos family and to the Claude 5 Haiku/Sonnet models (see
    # _anthropic_reasoning_extras); the chat route sets "low".
    effort: str = ""
    #: WHICH BRANCH OF `resolve_tier_config` PRODUCED THIS. Stamped by the code
    #: that actually decides, because the alternative is a second function
    #: re-deriving the same answer and drifting from it — the exact duplicate
    #: that #97 removed from key resolution.
    #:
    #: compare=False is load-bearing: `analyzer.py` tests `self._scan_config !=
    #: self._llm_config` to decide whether a tier is separately routed, and a
    #: provenance label must not make two otherwise-identical configs unequal.
    source: str = field(default="", compare=False, repr=False)

    def __post_init__(self) -> None:
        # Resolve model default if not set
        if not self.model:
            catalog = PROVIDER_CATALOG.get(self.provider, {})
            object.__setattr__(self, "model", catalog.get("default_model", "gpt-4o"))

    def resolved_base_url(self) -> str:
        """Return the effective base URL for this provider."""
        if self.base_url:
            return self.base_url
        catalog = PROVIDER_CATALOG.get(self.provider, {})
        return catalog.get("base_url", "https://api.openai.com/v1")

    def is_configured(self) -> bool:
        """True if an API key is set (or for keyless local providers —
        Ollama and the self-hosted RUNECLAW model need no key).

        THIS IS THE SCORING ANSWER AND IT IS THE RIGHT ONE. Fail-open per
        provider is correct here: the question it answers is "should a client
        be built for this tier at all", and a keyless local endpoint genuinely
        needs no key. `key_state()` is the DISPLAY answer — see there for why
        they cannot be the same function.
        """
        if self.provider in (LLMProvider.OLLAMA, LLMProvider.RUNECLAW):
            return True
        return bool(self.api_key)

    def key_state(self) -> str:
        """What is actually known about this tier's credential, for a reader.

        `is_configured()` returns True unconditionally for OLLAMA and RUNECLAW,
        and every surface that painted a checkmark from it printed a confident
        all-clear it had not checked. That was true while "keyless" meant "a
        server on this machine"; `RUNECLAW_LLM_BASE_URL` now routinely names a
        tunnel that answers 401 without an Authorization header, and the client
        is built with `api_key or "not-needed"`, so the call fails at the edge
        with a green tick beside it.

        This is `integrity_veto.is_reading()` for credentials: fail-open per
        feature is the right rule for scoring and the wrong one for display,
        and the two were one function until a remote endpoint made them differ.

        One of:
          ``key``            a key is set
          ``keyless_local``  no key, and the endpoint is on this machine
          ``keyless_remote`` no key, and the endpoint is NOT on this machine
          ``missing``        no key, and this provider requires one

        ``keyless_remote`` is an OBSERVATION, not a verdict — a remote endpoint
        may well be open. It says what was seen; it does not predict a failure.
        """
        if self.api_key:
            return "key"
        if self.provider not in (LLMProvider.OLLAMA, LLMProvider.RUNECLAW):
            return "missing"
        try:
            from urllib.parse import urlparse
            host = (urlparse(self.resolved_base_url()).hostname or "").lower()
        except Exception:
            host = ""
        if host in _LOCAL_HOSTS or host.endswith(".local"):
            return "keyless_local"
        # An unreadable or empty host is NOT evidence of a local endpoint, and
        # defaulting it to "local" is how the reassuring answer gets printed
        # from no data. Unknown reads as the case that needs looking at.
        return "keyless_remote"

    def key_fingerprint(self) -> str:
        """Safe display of key — first 6 chars + hash. Never log the full key."""
        if not self.api_key:
            return "NOT SET"
        prefix = self.api_key[:6]
        suffix = hashlib.sha256(self.api_key.encode()).hexdigest()[:8]
        return f"{prefix}...{suffix}"

    def sdk_type(self) -> str:
        """Which SDK to use for this provider."""
        catalog = PROVIDER_CATALOG.get(self.provider, {})
        return catalog.get("sdk", "openai")


def sc_config() -> Optional[LLMConfig]:
    """Contract Studio's dedicated smart-contract model (the two-box split:
    one 8GB box serves the trade LLM, the other a code-base fine-tune).

    Inert unless BOTH RUNECLAW_SC_BASE_URL and RUNECLAW_SC_MODEL are set —
    the same enabled-AND-configured convention as bot.token.tier_gate. When
    unset, Contract Studio keeps routing through the ordinary chat tier, so
    this changes nothing for existing deployments.

    Read at CALL time, not import time, unlike PROVIDER_CATALOG — flipping
    the env and restarting the gateway is enough; no module reload traps.

    The generous max_tokens/timeout are load-bearing: a full Solidity draft
    runs 1,500-2,500 tokens and an 8GB box generates it in minutes, not
    seconds. The chat tier's defaults would truncate the contract mid-body,
    which is worse than either finishing or failing.
    """
    base_url = os.getenv("RUNECLAW_SC_BASE_URL", "").strip()
    model = os.getenv("RUNECLAW_SC_MODEL", "").strip()
    if not base_url or not model:
        return None
    return LLMConfig(
        provider=LLMProvider.RUNECLAW,
        api_key=os.getenv("RUNECLAW_SC_API_KEY", ""),
        model=model,
        base_url=base_url,
        temperature=0.2,
        max_tokens=3072,
        timeout_seconds=180.0,
    )


# ════════════════════════════════════════════════════════════
#  LLM CLIENT FACTORY
# ════════════════════════════════════════════════════════════

def create_llm_client(config: LLMConfig):
    """
    Factory: returns the correct async LLM client for the configured provider.
    
    - OpenAI-compatible providers: returns AsyncOpenAI with custom base_url
    - Anthropic: returns AsyncAnthropic (different API format)
    - Ollama: returns AsyncOpenAI pointed at localhost (no key needed)
    - Not configured: returns None (triggers rule-based fallback)
    """
    if not config.is_configured():
        return None

    sdk = config.sdk_type()

    if sdk == "anthropic":
        try:
            from anthropic import AsyncAnthropic
            return AsyncAnthropic(api_key=config.api_key)
        except ImportError:
            raise ImportError(
                "anthropic package required: pip install anthropic\n"
                "Or switch to LLM_PROVIDER=openai"
            )

    else:
        # All other providers use OpenAI-compatible SDK
        try:
            from openai import AsyncOpenAI
            # `or "not-needed"` is the placeholder a genuinely keyless
            # endpoint wants. A keyless endpoint behind an auth proxy wants a
            # real header, and sent the placeholder instead — every call 401'd
            # while the endpoint itself was healthy.
            _key = config.api_key or optional_provider_key(config.provider)
            kwargs = {"api_key": _key or "not-needed", "max_retries": 3}
            if config.resolved_base_url() != "https://api.openai.com/v1":
                kwargs["base_url"] = config.resolved_base_url()
            return AsyncOpenAI(**kwargs)
        except ImportError:
            raise ImportError("openai package required: pip install openai")


# ════════════════════════════════════════════════════════════
#  UNIFIED INFERENCE — handles both OpenAI + Anthropic APIs
# ════════════════════════════════════════════════════════════

# The Claude 5 family (claude-sonnet-5, claude-fable-5, dated variants …)
# DEPRECATED the explicit `temperature` parameter — sending one now returns
# 400 invalid_request_error ("`temperature` is deprecated for this model"),
# which took the whole analysis brain down to the rule engine on 2026-07-16.
_TEMPERATURE_DEPRECATED_RE = re.compile(r"^claude-[a-z]+-5\b|^claude-[a-z]+-5-")

# Fable/Mythos (Claude 5 top tier): thinking is ALWAYS on and the `thinking`
# request parameter is rejected with 400 — depth is steered through
# output_config.effort instead. Sending `thinking: adaptive` to these models
# would take the brain down exactly like the temperature deprecation did.
_THINKING_ALWAYS_ON_RE = re.compile(r"^claude-(?:fable|mythos)-5(?:$|[.-])")

# Haiku and Sonnet of the Claude 5 family take output_config.effort with
# adaptive thinking on by default, and the `thinking` field is left out for
# them as before. Claude Haiku 5.5 defaults to `medium`; the chat route asks
# for `low` (Anthropic's recommendation for chat on that model).
_EFFORT_RE = re.compile(r"^claude-(?:haiku|sonnet)-5(?:$|[.-])")

# Claude Haiku is not among the models the dynamic-filtering web search
# (web_search_20260209) lists, so it carries the basic tool, which every
# model with web search accepts.
_BASIC_WEB_SEARCH_RE = re.compile(r"^claude-haiku-")
BASIC_WEB_SEARCH_TOOL_TYPE = "web_search_20250305"

# AI-2: models that accept schema-constrained JSON via output_config.format
# (structured outputs) — the whole Claude 5 family plus Opus 4.6+. Older
# models (claude-3-opus, Sonnet 4.5, Haiku …) reject the parameter with 400,
# so callers must gate on this before attaching a schema.
_STRUCTURED_OUTPUT_RE = re.compile(
    r"^claude-[a-z]+-5(?:$|[.-])|^claude-opus-4-[6-9](?:$|[.-])")

# AI-WEBSEARCH: models that accept the web_search server tool with dynamic
# filtering (web_search_20260209) — Opus 4.6+, Sonnet 5 / 4.6, and the
# Fable/Mythos 5 flagships. Older models don't get it; if any model
# unexpectedly rejects the tool the create() call strips it and retries (see
# llm_complete), so this degrades to a plain answer rather than failing.
_WEB_SEARCH_RE = re.compile(
    r"^claude-[a-z]+-5(?:$|[.-])|^claude-opus-4-[6-9](?:$|[.-])"
    r"|^claude-sonnet-4-6(?:$|[.-])")
WEB_SEARCH_TOOL_TYPE = "web_search_20260209"


def web_search_tool_type(model: str) -> str:
    """The web_search tool version to attach for ``model``: the dynamic-
    filtering one where the model takes it, the basic one for Haiku."""
    if _BASIC_WEB_SEARCH_RE.match((model or "").strip().lower()):
        return BASIC_WEB_SEARCH_TOOL_TYPE
    return WEB_SEARCH_TOOL_TYPE


def model_accepts_temperature(model: str) -> bool:
    """False when the model rejects an explicit `temperature` (Claude 5
    family). Callers must omit the parameter entirely for those models —
    provider-default sampling applies."""
    return not _TEMPERATURE_DEPRECATED_RE.match((model or "").strip().lower())


def sampling_kwargs(model: str) -> dict:
    """The sampling parameters to send for `model`, as a dict to splat.

    One place decides, because the alternative is four call sites each
    remembering that the Claude 5 family 400s on an explicit `temperature`
    — and the one that forgets takes the whole brain down to the rule
    engine, which is exactly how the 2026-07-16 incident went.

    `top_p` is omitted unless CONFIG.llm.top_p is set. Omitted is not 1.0:
    it means the provider's own default applies, which is what every install
    that has never heard of LLM_TOP_P must keep getting.
    """
    from bot.config import CONFIG
    out: dict = {}
    if model_accepts_temperature(model):
        out["temperature"] = CONFIG.llm.temperature
    if CONFIG.llm.top_p is not None:
        out["top_p"] = CONFIG.llm.top_p
    return out


def model_thinking_always_on(model: str) -> bool:
    """True for the Fable/Mythos family: the `thinking` parameter is rejected
    (always-on) and reasoning depth is steered via output_config.effort."""
    return bool(_THINKING_ALWAYS_ON_RE.match((model or "").strip().lower()))


def model_supports_structured_output(model: str) -> bool:
    """True when the model accepts output_config.format json_schema
    (Claude 5 family + Opus 4.6/4.7/4.8)."""
    return bool(_STRUCTURED_OUTPUT_RE.match((model or "").strip().lower()))


def model_supports_web_search(model: str) -> bool:
    """True when the model accepts the web_search server tool
    (Claude 5 family, Opus 4.6+, Sonnet 4.6)."""
    return bool(_WEB_SEARCH_RE.match((model or "").strip().lower()))


# AI-5: vision (image input). Every modern Claude model is multimodal, so the
# gate is simply "is this an Anthropic claude model" — the image content-block
# shape is Anthropic-specific and the OpenAI-compatible branch can't carry it.
def model_supports_vision(model: str) -> bool:
    """True for Anthropic Claude models (all are multimodal). Non-Claude /
    OpenAI-compatible providers use a different image shape we don't emit."""
    return (model or "").strip().lower().startswith("claude-")


def _collect_web_citations(response) -> list[dict]:
    """Pull cited sources out of an Anthropic response that used the web_search
    server tool. Prefers the citations actually attached to the model's text
    (what it really used), and falls back to the raw search-result blocks.
    Deduped by URL, capped, and each entry is {title, url}."""
    seen: set[str] = set()
    out: list[dict] = []

    def _add(url, title):
        url = (url or "").strip()
        if not url or url in seen:
            return
        seen.add(url)
        out.append({"url": url, "title": (title or url).strip()[:160]})

    for block in (getattr(response, "content", None) or []):
        btype = getattr(block, "type", "")
        if btype == "text":
            for cit in (getattr(block, "citations", None) or []):
                _add(getattr(cit, "url", ""), getattr(cit, "title", ""))
        elif btype == "web_search_tool_result":
            for res in (getattr(block, "content", None) or []):
                _add(getattr(res, "url", ""), getattr(res, "title", ""))
        if len(out) >= 8:
            break
    return out[:8]


async def llm_complete(
    client,
    config: LLMConfig,
    system_prompt: str,
    user_prompt: str,
    history: list[dict] | None = None,
    json_schema: dict | None = None,
    web_search: bool = False,
    web_search_max_uses: int = 4,
    citations_out: list | None = None,
    images: list | None = None,
    usage_out: dict | None = None,
    on_delta=None,
) -> str:
    """
    Unified completion call — handles OpenAI-format and Anthropic-format.
    Returns the text response string.
    Raises on failure so caller can catch and use rule-based fallback.

    ``usage_out``: an opt-in dict the call fills with the MEASURED token pair
    the provider reported — ``{"in": N, "out": M}`` — and leaves untouched when
    the response carried no usage. The chat cost path used to book
    ``len(text) // 4`` while this exact number sat on the response it had just
    parsed; the daily budget guard then compared spend against the estimate.
    Beside the pair it adds ``cache_read`` / ``cache_write``, the prompt
    cache's tokens, which an Anthropic response bills apart from ``in``
    (`bot.llm.usage.cache_kwargs` hands them to ``record_llm``).

    ``on_delta``: an opt-in listener, ``on_delta(text)`` (sync or async),
    called with each fragment of the reply AS THE MODEL PRODUCES IT. With a
    listener the call is made in streaming mode on both SDKs; the return
    value is the same complete text either way, and usage is still measured
    (the OpenAI-compatible stream asks for it with ``stream_options``, and
    drops that field on a provider that rejects it). A listener that raises
    is ignored — it can observe a reply, never break one.

    Args:
        client: LLM client (AsyncOpenAI or AsyncAnthropic)
        config: LLM configuration
        system_prompt: System prompt string
        user_prompt: Current user message
        history: Optional list of prior messages [{role, content}, ...]
                 for multi-turn conversation context.
        json_schema: Optional JSON Schema for the response. On models with
                 structured-output support (Claude 5 family, Opus 4.6+) it is
                 enforced via output_config.format — the response is then
                 guaranteed-valid JSON. On other Anthropic models it is
                 ignored (they reject the parameter); on OpenAI-compatible
                 providers it degrades to response_format json_object mode.
                 Callers keep their tolerant parser as the fallback either way.
    """
    import asyncio

    sdk = config.sdk_type()

    async def _call():
        if sdk == "anthropic":
            # Anthropic API format — history goes into messages array
            # Use prompt caching for the system prompt to reduce costs
            # (cache_control marks the system prompt for reuse across calls)
            messages = []
            if history:
                messages.extend(history)
            # AI-5: vision. When images are supplied on a multimodal Claude
            # model, the final user turn becomes a content list of image blocks
            # followed by the text. Malformed images are skipped; if none
            # survive we fall back to a plain text turn.
            _img_blocks = []
            if images and model_supports_vision(config.model):
                for _im in images:
                    try:
                        _img_blocks.append({
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": _im.get("media_type", "image/png"),
                                "data": _im["data"],
                            },
                        })
                    except (TypeError, KeyError, AttributeError):
                        continue
            if _img_blocks:
                messages.append({"role": "user", "content":
                                 _img_blocks + [{"type": "text", "text": user_prompt}]})
            else:
                messages.append({"role": "user", "content": user_prompt})

            # Build system with cache_control for prompt caching
            # A cache read bills at a tenth of the input price (less on Opus
            # 5.5 and Fable 5.1) and a write at 1.25x; `cost.llm_call_cost`
            # books both. It saves only when the block is byte-identical
            # across calls.
            system_content = [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ]

            model_l = (config.model or "").strip().lower()
            # Fable/Mythos: `thinking` is rejected (always-on) and
            # output_config.effort is the depth dial; Opus 4.8+ takes adaptive
            # thinking. One helper, shared with the tool-calling loop.
            extra: dict = _anthropic_reasoning_extras(config)

            # AI-2: schema-constrained JSON on models that support it. Rides
            # in the SAME output_config dict as the Fable effort dial — merge,
            # never overwrite. Unsupported models simply don't get the field;
            # the caller's tolerant parser handles their free-form JSON.
            if json_schema and _STRUCTURED_OUTPUT_RE.match(model_l):
                extra.setdefault("output_config", {})["format"] = {
                    "type": "json_schema",
                    "schema": json_schema,
                }

            # AI-WEBSEARCH: attach the web_search server tool so the model can
            # fetch fresh facts and cite them. Gated to supported models only;
            # the caller gates WHO gets web_search (admin/ULTRA) — this only
            # decides whether the chosen model can carry the tool at all.
            if web_search and _WEB_SEARCH_RE.match(model_l):
                extra["tools"] = [{
                    "type": web_search_tool_type(model_l),
                    "name": "web_search",
                    "max_uses": max(1, int(web_search_max_uses)),
                }]

            async def _create(**kw):
                return await _anthropic_create(
                    client, config, system_content, messages, kw, on_delta)

            try:
                response = await _create(**extra)
            except Exception as _so_exc:
                # Future-proof net (mirrors the analyzer's temperature retry):
                # if a model unexpectedly rejects a NEWER parameter (the schema
                # via output_config.format, or the web_search tool), strip the
                # offending field and retry ONCE — a degraded plain answer beats
                # failing every call until a code change ships. Unrelated errors
                # (rate limits, auth) are re-raised untouched.
                _so_msg = str(_so_exc).lower()
                _retry = {k: (dict(v) if isinstance(v, dict) else v)
                          for k, v in extra.items()}
                _changed = False
                if _retry.get("tools") and ("web_search" in _so_msg
                                            or "tool" in _so_msg
                                            or "unsupported" in _so_msg):
                    _retry.pop("tools", None)
                    _changed = True
                if _retry.get("output_config", {}).get("format") and (
                        "output_config" in _so_msg or "json_schema" in _so_msg
                        or "structured" in _so_msg):
                    _retry["output_config"].pop("format", None)
                    if not _retry["output_config"]:
                        _retry.pop("output_config")
                    _changed = True
                if _changed:
                    response = await _create(**_retry)
                else:
                    raise
            # Fable/Mythos-class models can end with stop_reason="refusal" —
            # no usable content. Raise so the caller's existing failure path
            # (rule-based fallback) runs instead of treating "" as an answer.
            if getattr(response, "stop_reason", "") == "refusal":
                raise RuntimeError("LLM declined to answer (stop_reason=refusal)")
            # Extract the model's text. With web_search the answer spans
            # MULTIPLE text blocks interleaved with tool-use/result blocks, so
            # concatenate every text block in that mode; the plain path keeps
            # its long-standing first-text-block behaviour.
            raw_text = ""
            if response.content:
                if web_search:
                    parts = [b.text for b in response.content
                             if getattr(b, "type", "") == "text"
                             and getattr(b, "text", "")]
                    raw_text = "\n\n".join(parts).strip()
                else:
                    for block in response.content:
                        if getattr(block, "type", "") == "text":
                            raw_text = block.text
                            break
                if not raw_text and hasattr(response.content[0], "text"):
                    raw_text = response.content[0].text
            # Hand cited sources back to the caller (opt-in via citations_out).
            if citations_out is not None and web_search:
                try:
                    citations_out.extend(_collect_web_citations(response))
                except Exception:
                    pass
            # MEASURED usage, straight off the provider response. Discarding
            # it is why nobody could say what raising the universe 70->85 cost.
            try:
                from bot.llm import usage as _usage
                _usage.record_from_response(config.model, response)
                _hand_back_usage(usage_out, response)
            except Exception:
                pass
            return raw_text or ""

        else:
            # OpenAI-compatible format (works for OpenAI, Groq, Gemini, etc.)
            messages = [{"role": "system", "content": system_prompt}]
            if history:
                messages.extend(history)
            messages.append({"role": "user", "content": user_prompt})
            _oai_kwargs: dict = {}
            if config.top_p is not None:
                _oai_kwargs["top_p"] = config.top_p
            if json_schema:
                # Best available approximation on OpenAI-compatible providers:
                # json_object mode (the system prompt must mention "json",
                # which every schema-passing caller's prompt does). The
                # tolerant parser remains the validation layer.
                _oai_kwargs["response_format"] = {"type": "json_object"}
            response = await _openai_create(
                client, config, messages, _oai_kwargs, on_delta)
            # content can be None (content-filter finish, tool-call-only, or
            # empty completion); normalize to "" so callers that .strip() it
            # don't hit AttributeError — mirrors the Anthropic branch above.
            try:
                from bot.llm import usage as _usage
                _usage.record_from_response(config.model, response)
                _hand_back_usage(usage_out, response)
            except Exception:
                pass
            return response.choices[0].message.content or ""

    # Apply timeout — prevents hanging scan cycle
    return await asyncio.wait_for(_call(), timeout=config.timeout_seconds)


def stopped_at_cap(response) -> bool:
    """True when the provider says the reply stopped at its output cap:
    Anthropic's ``stop_reason == "max_tokens"``, an OpenAI-compatible
    ``finish_reason == "length"``. False for a reply that ended on its own
    and for one that says neither."""
    if getattr(response, "stop_reason", None) == "max_tokens":
        return True
    try:
        return getattr(response.choices[0], "finish_reason", None) == "length"
    except (AttributeError, IndexError, TypeError):
        return False


def _hand_back_usage(usage_out: dict | None, response) -> None:
    """Add a response's MEASURED usage into ``usage_out`` (accumulating, so a
    multi-round tool loop sums its rounds). Never writes zeros for a response
    that reported nothing: an absent key means "not measured", and the caller
    falls back to its estimate."""
    if usage_out is None:
        return
    # A REPLY CUT AT THE OUTPUT CAP IS NOT A WHOLE REPLY. The text comes back
    # the same either way, so without this the cut sentence was shown as the
    # answer (a Pi coach reply ended "... en NEW betekent", 22 Oct 2026; the
    # chat model's thinking counts toward the cap). Set per response, so in a
    # tool loop the last round, the one that answered, decides; a reply that
    # finished leaves no key, so the dict reads as it always did.
    if stopped_at_cap(response):
        usage_out["cut"] = True
    else:
        usage_out.pop("cut", None)
    try:
        from bot.llm.usage import usage_pair
        pair = usage_pair(response)
    except Exception:
        pair = None
    if pair is None:
        return
    usage_out["in"] = int(usage_out.get("in", 0)) + pair[0]
    usage_out["out"] = int(usage_out.get("out", 0)) + pair[1]
    usage_out["calls"] = int(usage_out.get("calls", 0)) + 1
    # The prompt cache's reads and writes, billed apart from the input
    # (`bot.core.cost.llm_call_cost`). Added only where the response reported
    # some: an absent key is a call that billed nothing apart from ``in``
    # (`bot.llm.usage.cache_kwargs`).
    from bot.llm.usage import cache_pair
    for key, count in zip(("cache_read", "cache_write"), cache_pair(response)):
        if count:
            usage_out[key] = int(usage_out.get(key, 0)) + count


async def _emit(listener, *args) -> None:
    """Deliver one event to an optional listener, sync or async. A listener
    observes a call; it is never allowed to break one."""
    if listener is None:
        return
    try:
        import inspect
        result = listener(*args)
        if inspect.isawaitable(result):
            await result
    except Exception:
        pass


async def _openai_create(client, config: LLMConfig, messages: list,
                         kwargs: dict, on_delta):
    """One chat.completions call, plain or streamed, answering the SAME shape
    either way: ``.choices[0].message`` with ``content`` and ``tool_calls``,
    and ``.usage`` when the provider reported it.

    Streamed, the text fragments go to ``on_delta`` as they arrive and the
    tool calls are reassembled from their argument fragments (the API sends
    a call's JSON arguments across many chunks, keyed by index). Usage rides
    the final chunk when ``stream_options.include_usage`` is honoured; a
    provider that rejects that field gets the request again without it,
    and then simply reports no usage — the caller's estimate stands in, as
    it does for any response without one.
    """
    base = dict(model=config.model, temperature=config.temperature,
                max_tokens=config.max_tokens, messages=messages, **kwargs)
    if on_delta is None:
        return await client.chat.completions.create(**base)

    async def _open(with_usage: bool):
        kw = dict(base, stream=True)
        if with_usage:
            kw["stream_options"] = {"include_usage": True}
        return await client.chat.completions.create(**kw)

    try:
        stream = await _open(True)
    except Exception as exc:
        msg_l = str(exc).lower()
        if "stream_options" in msg_l or "include_usage" in msg_l:
            stream = await _open(False)
        else:
            raise
    from types import SimpleNamespace
    parts: list[str] = []
    calls: dict[int, dict] = {}
    finish = None
    usage = None
    async for chunk in stream:
        u = getattr(chunk, "usage", None)
        if u is not None:
            usage = u
        choices = getattr(chunk, "choices", None) or []
        if not choices:
            continue
        choice = choices[0]
        delta = getattr(choice, "delta", None)
        if delta is not None:
            text = getattr(delta, "content", None)
            if text:
                parts.append(text)
                await _emit(on_delta, text)
            for tc in (getattr(delta, "tool_calls", None) or []):
                idx = getattr(tc, "index", None)
                acc = calls.setdefault(0 if idx is None else int(idx),
                                       {"id": "", "name": "", "arguments": ""})
                if getattr(tc, "id", None):
                    acc["id"] = tc.id
                fn = getattr(tc, "function", None)
                if fn is not None:
                    name = getattr(fn, "name", None)
                    if name and not acc["name"]:
                        acc["name"] = name
                    args = getattr(fn, "arguments", None)
                    if args:
                        acc["arguments"] += args
        if getattr(choice, "finish_reason", None):
            finish = choice.finish_reason
    tool_calls = [
        SimpleNamespace(id=c["id"] or f"call_{i}", type="function",
                        function=SimpleNamespace(name=c["name"],
                                                 arguments=c["arguments"]))
        for i, c in sorted(calls.items())
    ] or None
    message = SimpleNamespace(content="".join(parts) or None, tool_calls=tool_calls)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason=finish)],
        usage=usage)


async def _anthropic_create(client, config: LLMConfig, system_content: list,
                            messages: list, kw: dict, on_delta):
    """One messages call, plain or streamed, answering the final Message
    either way. Streamed, each text fragment goes to ``on_delta`` as it
    arrives; ``get_final_message()`` then carries the content blocks (tool
    use included), the stop reason and the measured usage exactly as the
    plain call would."""
    base = dict(model=config.model, max_tokens=config.max_tokens,
                system=system_content, messages=messages, **kw)
    if on_delta is None:
        return await client.messages.create(**base)
    async with client.messages.stream(**base) as stream:
        async for text in stream.text_stream:
            if text:
                await _emit(on_delta, text)
        return await stream.get_final_message()


def _anthropic_reasoning_extras(config: LLMConfig) -> dict:
    """The thinking / effort request fields for an Anthropic model, in one
    place so the plain and tool-calling paths cannot disagree about which
    family takes which parameter (see the notes on the two regexes above)."""
    model_l = (config.model or "").strip().lower()
    extra: dict = {}
    if _THINKING_ALWAYS_ON_RE.match(model_l):
        if config.effort:
            extra["output_config"] = {"effort": config.effort}
    elif "opus" in model_l:
        extra["thinking"] = {"type": "adaptive"}
    elif config.effort and _EFFORT_RE.match(model_l):
        extra["output_config"] = {"effort": config.effort}
    return extra


# ════════════════════════════════════════════════════════════
#  TOOL CALLING — the model asks, the runtime runs, the model reads
# ════════════════════════════════════════════════════════════

#: Cap on the characters of ONE tool result handed back to the model. The cut
#: is ANNOUNCED in the text rather than silent, for the reason
#: bot/nlp/skill_memory.py gives: seven rows presented as twelve is a partial
#: printed as a whole, and the model will describe the twelve.
TOOL_RESULT_MAX_CHARS = 3000

#: What the model reads when it names a tool that was never offered. Nothing
#: runs on a name the runtime did not put in front of it — fail-closed, the
#: same direction as permission_for().
_TOOL_NOT_OFFERED = ("UNAVAILABLE — no tool by that name is offered in this "
                     "conversation, so nothing ran and nothing was measured.")
_TOOL_BAD_ARGS = ("ERROR — the arguments were not a JSON object, so the tool "
                  "was not run and nothing was measured.")
_TOOL_RAISED = ("FAILED — the tool raised an error and returned no result. "
                "Nothing was measured.")
_TOOL_NO_OUTPUT = "NO OUTPUT — the tool returned nothing."


def _parse_tool_args(raw) -> dict | None:
    """A tool call's arguments as a dict, or None when they are not one."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        try:
            import json as _json
            parsed = _json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _returned_a_reading(out) -> bool:
    """Whether a tool's answer says it read something.

    The reading line the model is handed decides the mark. ``run_tool``
    RETURNS, rather than raises, for a timeout, a name not offered, a tool
    not wired up, bad arguments and a ticket the user did not ask for, each
    under a ``read_state`` other than ``read``. Counting every return as a
    success footed "read: get_portfolio" under a reply that said the book
    could not be read. An answer with no reading line is the executor's own
    text, and a return is all it can say.
    """
    from bot.nlp.tool_reading import parse_reading
    row = parse_reading(str(out)) if out is not None else None
    if not isinstance(row, dict):
        return True
    return row.get("read_state") == "read"


def _bound_tool_result(text: str) -> str:
    text = (text or "").strip()
    if not text:
        return _TOOL_NO_OUTPUT
    if len(text) > TOOL_RESULT_MAX_CHARS:
        return (f"[TRUNCATED — first {TOOL_RESULT_MAX_CHARS} of {len(text)} "
                f"characters; the rest is not shown]\n"
                + text[:TOOL_RESULT_MAX_CHARS])
    return text


async def llm_complete_with_tools(
    client,
    config: LLMConfig,
    system_prompt: str,
    user_prompt: str,
    tools: list[dict],
    tool_executor,
    history: list[dict] | None = None,
    max_rounds: int = 3,
    web_search: bool = False,
    web_search_max_uses: int = 4,
    citations_out: list | None = None,
    usage_out: dict | None = None,
    events_out: list | None = None,
    on_delta=None,
    on_tool=None,
) -> str:
    """One chat turn in which the model may CALL TOOLS before it answers.

    ``on_delta(text)`` receives the model's text as it is produced, on every
    round (see ``llm_complete``); ``on_tool(name, phase, ok)`` is told when a
    tool starts (``phase="start"``) and when it is done, so a surface can
    say "reading portfolio…" while the user waits. Both are optional and
    both are observers: neither can break the turn.

    ``tools`` are provider-neutral: ``{"name", "description", "parameters"}``
    with ``parameters`` a JSON-schema object. This function renders them into
    the OpenAI ``function`` shape or the Anthropic ``input_schema`` shape,
    runs the request/execute/append loop for up to ``max_rounds`` tool rounds,
    and returns the model's final text. Independent calls in one round run
    concurrently; their results go back in the order the model asked. The
    round cap is unchanged. The final round is always made WITHOUT tools on
    offer, so a model that keeps asking is made to answer with what it has
    rather than looping until the deadline.

    ``tool_executor(name, args) -> str`` is the caller's — this module knows
    nothing about skills, permissions or memory. It decides WHICH names exist;
    a name the model invents is answered with an UNAVAILABLE line and never
    reaches the executor. Executor exceptions become a FAILED line, so one
    broken tool cannot take the whole reply down, and the model is told
    plainly that nothing was measured rather than handed a blank to fill.

    ``events_out`` collects ``{"name", "args", "ok", "ms", "result"}`` per
    call, in the order the model asked, so the caller can show what ran and
    check figures against the result. ``usage_out`` sums the measured tokens
    across every round (see ``llm_complete``).

    The whole loop runs under ``config.timeout_seconds``, the same ceiling
    ``llm_complete`` applies to one call — a tool turn is one attempt in the
    caller's chain, not several.
    """
    import asyncio
    import time as _time

    sdk = config.sdk_type()
    history = list(history or [])
    offered = {t["name"]: t for t in tools}
    max_rounds = max(0, int(max_rounds))

    async def _run(name: str, raw_args) -> tuple[str, dict]:
        ev: dict = {"name": str(name), "args": {}, "ok": False, "ms": 0,
                    "result": ""}
        t0 = _time.monotonic()
        text = _TOOL_RAISED
        try:
            if name not in offered:
                text = _TOOL_NOT_OFFERED
            else:
                args = _parse_tool_args(raw_args)
                if args is None:
                    text = _TOOL_BAD_ARGS
                else:
                    ev["args"] = args
                    await _emit(on_tool, str(name), "start", None)
                    try:
                        out = await tool_executor(name, args)
                    except Exception:
                        text = _TOOL_RAISED
                    else:
                        ev["ok"] = _returned_a_reading(out)
                        text = _bound_tool_result(
                            str(out) if out is not None else "")
            return text, ev
        finally:
            ev["result"] = text
            ev["ms"] = int((_time.monotonic() - t0) * 1000)
            if name in offered and ev["args"] is not None:
                await _emit(on_tool, str(name), "done", bool(ev["ok"]))

    async def _run_all(items: list[tuple[str, object]]) -> list[str]:
        """One round, concurrent. Results stay in the order the model asked."""
        if not items:
            return []
        pairs = await asyncio.gather(*(_run(n, a) for n, a in items))
        texts: list[str] = []
        for text, ev in pairs:
            if events_out is not None:
                events_out.append(ev)
            texts.append(text)
        return texts

    async def _openai_loop() -> str:
        messages: list[dict] = [{"role": "system", "content": system_prompt}]
        messages.extend(history)
        messages.append({"role": "user", "content": user_prompt})
        oai_tools = [{
            "type": "function",
            "function": {"name": t["name"], "description": t["description"],
                         "parameters": t["parameters"]},
        } for t in tools]
        kwargs: dict = {}
        if config.top_p is not None:
            kwargs["top_p"] = config.top_p
        rounds = 0
        while True:
            offer = rounds < max_rounds and bool(oai_tools)
            kw = dict(kwargs)
            if offer:
                kw["tools"] = oai_tools
                kw["tool_choice"] = "auto"
            response = await _openai_create(client, config, messages, kw, on_delta)
            try:
                from bot.llm import usage as _usage
                _usage.record_from_response(config.model, response)
                _hand_back_usage(usage_out, response)
            except Exception:
                pass
            msg = response.choices[0].message
            calls = list(getattr(msg, "tool_calls", None) or []) if offer else []
            if not calls:
                content = getattr(msg, "content", None)
                return str(content) if content else ""
            rounds += 1
            messages.append({
                "role": "assistant",
                "content": getattr(msg, "content", None) or "",
                "tool_calls": [{
                    "id": c.id, "type": "function",
                    "function": {"name": c.function.name,
                                 "arguments": c.function.arguments or "{}"},
                } for c in calls],
            })
            texts = await _run_all([
                (c.function.name, c.function.arguments) for c in calls])
            for c, result in zip(calls, texts):
                messages.append({"role": "tool", "tool_call_id": c.id,
                                 "content": result})

    async def _anthropic_loop() -> str:
        messages: list = list(history)
        messages.append({"role": "user", "content": user_prompt})
        system_content = [{"type": "text", "text": system_prompt,
                           "cache_control": {"type": "ephemeral"}}]
        anth_tools = [{"name": t["name"], "description": t["description"],
                       "input_schema": t["parameters"]} for t in tools]
        model_l = (config.model or "").strip().lower()
        search_tool = None
        if web_search and _WEB_SEARCH_RE.match(model_l):
            search_tool = {"type": web_search_tool_type(model_l), "name": "web_search",
                           "max_uses": max(1, int(web_search_max_uses))}
        extra = _anthropic_reasoning_extras(config)

        async def _create(tool_list):
            kw = dict(extra)
            if tool_list:
                kw["tools"] = tool_list
            return await _anthropic_create(
                client, config, system_content, messages, kw, on_delta)

        rounds = 0
        while True:
            offer = rounds < max_rounds and bool(anth_tools)
            tool_list = list(anth_tools) if offer else []
            if search_tool is not None:
                tool_list.append(search_tool)
            try:
                response = await _create(tool_list)
            except Exception as exc:
                # Mirror llm_complete's strip-and-retry: a model that rejects
                # the tools parameter still answers plainly rather than
                # failing every chat turn until a code change ships.
                msg_l = str(exc).lower()
                if tool_list and ("tool" in msg_l or "unsupported" in msg_l):
                    response = await _create([])
                    offer = False
                else:
                    raise
            try:
                from bot.llm import usage as _usage
                _usage.record_from_response(config.model, response)
                _hand_back_usage(usage_out, response)
            except Exception:
                pass
            if getattr(response, "stop_reason", "") == "refusal":
                raise RuntimeError("LLM declined to answer (stop_reason=refusal)")
            content = list(getattr(response, "content", None) or [])
            uses = ([b for b in content if getattr(b, "type", "") == "tool_use"]
                    if offer else [])
            if not uses:
                parts = [b.text for b in content
                         if getattr(b, "type", "") == "text"
                         and getattr(b, "text", "")]
                if citations_out is not None and search_tool is not None:
                    try:
                        citations_out.extend(_collect_web_citations(response))
                    except Exception:
                        pass
                return "\n\n".join(parts).strip()
            rounds += 1
            # The SDK accepts the response's own content blocks as the
            # assistant turn, server-tool blocks included, which is what keeps
            # a web_search round intact across the loop.
            messages.append({"role": "assistant", "content": content})
            texts = await _run_all([
                (getattr(b, "name", ""), dict(getattr(b, "input", None) or {}))
                for b in uses])
            results = [{"type": "tool_result",
                        "tool_use_id": getattr(b, "id", ""),
                        "content": result}
                       for b, result in zip(uses, texts)]
            messages.append({"role": "user", "content": results})

    loop = _anthropic_loop if sdk == "anthropic" else _openai_loop
    return await asyncio.wait_for(loop(), timeout=config.timeout_seconds)


# ════════════════════════════════════════════════════════════
#  BYOK — RUNTIME KEY INJECTION (via Telegram /setllm)
# ════════════════════════════════════════════════════════════

class BYOKManager:
    """
    Manage BYOK (Bring Your Own Key) runtime configuration.
    Keys are stored in memory only — never persisted to disk or logs.
    
    Telegram commands:
        /setllm openai sk-abc123           → set OpenAI key at runtime
        /setllm groq gsk_abc123            → switch to Groq
        /setllm ollama                     → switch to local Ollama (no key)
        /setllm deepseek sk-abc123         → switch to DeepSeek
        /llmstatus                         → show current provider + key fingerprint
        /llmreset                          → clear runtime key, revert to .env
    """

    def __init__(self) -> None:
        self._runtime_config: Optional[LLMConfig] = None

    def set_provider(
        self,
        provider_str: str,
        api_key: str = "",
        model: str = "",
        base_url: str = "",
    ) -> tuple[bool, str]:
        """
        Set a new LLM provider at runtime.
        Returns (success, message).
        """
        # Validate provider
        try:
            provider = LLMProvider(provider_str.lower())
        except ValueError:
            valid = ", ".join(p.value for p in LLMProvider)
            return False, f"Unknown provider '{provider_str}'. Valid: {valid}"

        # Validate API key format (basic sanity check)
        if api_key and not self._validate_key_format(provider, api_key):
            return False, f"API key format looks wrong for {provider.value}. Check and retry."

        # Resolve model
        catalog = PROVIDER_CATALOG.get(provider, {})
        resolved_model = model or catalog.get("default_model", "gpt-4o")
        resolved_url = base_url or catalog.get("base_url", "")

        # If no key provided, try env variable for this provider
        if not api_key:
            # Was a local copy of 7 of the 11. A client built for Grok,
            # Mistral, OpenRouter or Together came up keyless here even with
            # its key in the environment.
            env_var = _PROVIDER_KEY_ENV.get(provider, "")
            api_key = os.getenv(env_var, "") if env_var else ""

        self._runtime_config = LLMConfig(
            provider=provider,
            api_key=api_key,
            model=resolved_model,
            base_url=resolved_url,
        )

        # Verify client can be created
        try:
            client = create_llm_client(self._runtime_config)
            if client is None and provider not in (LLMProvider.OLLAMA,
                                                   LLMProvider.RUNECLAW):
                return False, "No API key provided and provider requires one."
        except ImportError as e:
            return False, str(e)

        fingerprint = self._runtime_config.key_fingerprint()
        return True, (
            f"✅ LLM switched to {provider.value.upper()}\n"
            f"Model: {resolved_model}\n"
            f"Key: {fingerprint}\n"
            f"Note: key stored in memory only. Not saved to disk."
        )

    def get_active_config(self, fallback: LLMConfig) -> LLMConfig:
        """Return runtime config if set, else fall back to .env config."""
        return self._runtime_config or fallback

    def reset(self) -> str:
        """Clear runtime config, revert to .env settings."""
        self._runtime_config = None
        return "🔄 LLM config reset. Using .env settings."

    def status(self, fallback: LLMConfig) -> str:
        """Return human-readable status for /llmstatus command."""
        cfg = self.get_active_config(fallback)
        source = "runtime (BYOK)" if self._runtime_config else ".env file"
        catalog = PROVIDER_CATALOG.get(cfg.provider, {})

        lines = [
            "🤖 **LLM Status**",
            f"Provider: `{cfg.provider.value.upper()}`",
            f"Model: `{cfg.model}`",
            f"Key: `{cfg.key_fingerprint()}`",
            f"Source: {source}",
            f"Speed: {catalog.get('speed', '?')}",
            f"Cost: {catalog.get('cost', '?')}",
            f"Free tier: {catalog.get('free_tier', '?')}",
        ]
        # THE THIRD SURFACE MAKING THIS CLAIM, and the last one still asking
        # the scoring function. `is_configured()` returns True unconditionally
        # for RUNECLAW and OLLAMA, so a keyless config against a REMOTE tunnel
        # printed `Key: NOT SET` with no warning at all — beside catalog lines
        # reading "Cost: zero" and "Free tier: True", which read as
        # confirmation that NOT SET is normal for this provider. It is not: the
        # client is built with `api_key or "not-needed"` and every call 401s.
        #
        # The fallback sentence stays pinned to `missing` ALONE. For
        # keyless_remote the client IS built and calls ARE attempted, so
        # "using rule-based fallback" would be a new false claim replacing the
        # old silent one.
        _icon, _text = KEY_STATE_TEXT.get(cfg.key_state(), ("", ""))
        if cfg.key_state() == "missing":
            lines.append("⚠️ No key set — using rule-based fallback")
        elif cfg.key_state() == "keyless_remote":
            lines.append(f"{_icon} {_text} — calls will be attempted anyway")
        return "\n".join(lines)

    @staticmethod
    def _validate_key_format(provider: LLMProvider, key: str) -> bool:
        """A MINIMAL sanity check — deliberately NOT a per-provider validator.

        Provider key formats drift constantly and a hard per-provider regex here
        only produces FALSE REJECTIONS of perfectly valid keys: OpenAI now issues
        ``sk-proj-``/``sk-svcacct-``/``sk-admin-`` keys, Google issues Gemini keys
        that do not all carry the ``AIza`` prefix, OpenRouter uses ``sk-or-v1-``,
        Mistral keys are bare 32-char tokens with no prefix, and so on. The real
        source of truth is the provider's own API the first time the key is used —
        so we accept anything that looks like a plausible opaque token and let the
        live call be the arbiter. We reject only the obviously-broken: empty, too
        short/long, or carrying whitespace or control characters (a pasted key
        with a stray newline/space is the one thing worth catching early).

        The ``provider`` argument is kept for signature stability and future
        per-provider hints; it intentionally does not gate acceptance today.
        """
        k = (key or "").strip()
        if not (8 <= len(k) <= 512):
            return False
        # A real API key is one opaque token — no internal spaces/tabs/newlines…
        if any(ch.isspace() for ch in k):
            return False
        # …and no control characters (catches mangled copy/paste).
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in k):
            return False
        return True


# Singleton for use across the app
BYOK = BYOKManager()


# ════════════════════════════════════════════════════════════
#  .env.example ADDITIONS  (print to show operator)
# ════════════════════════════════════════════════════════════

ENV_ADDITIONS = """
# ── LLM Provider (BYOK — Bring Your Own Key) ──────────────────────
# Choose ONE provider. Each provider needs its own API key.
# Leave LLM_API_KEY blank to use the rule-based fallback (no AI calls).
#
# PROVIDER OPTIONS:
#   openai      → GPT-4o, GPT-4-turbo, o1-mini  (best reasoning, paid)
#   anthropic   → Claude Sonnet/Opus            (great safety, paid)
#   gemini      → Gemini 2.0 Flash              (free tier available!)
#   groq        → Llama3, Mixtral               (fastest, free tier!)
#   mistral     → Mistral Large                 (cheap, fast, EU)
#   deepseek    → DeepSeek Chat                 (extremely cheap)
#   together    → 100+ open models              ($5 free credits)
#   ollama      → Local models (Llama3, Mistral) (free, private, no key)
#   openrouter  → Routes to 100+ models         (free models available)
#   custom      → Any OpenAI-compatible endpoint

LLM_PROVIDER=groq                          # ← Recommended for hackathon (free + fast)
LLM_API_KEY=gsk_your_groq_key_here         # Get free key: https://console.groq.com/keys
LLM_MODEL=llama-3.3-70b-versatile          # Auto-selected if left blank
LLM_BASE_URL=                              # Only needed for CUSTOM or Ollama non-default port

# Groq free key: https://console.groq.com/keys
# OpenAI key:    https://platform.openai.com/api-keys
# Anthropic key: https://console.anthropic.com/
# Gemini key:    https://aistudio.google.com/apikey
# DeepSeek key:  https://platform.deepseek.com/api_keys
# OpenRouter:    https://openrouter.ai/keys
# Ollama local:  https://ollama.com/download  (no API key needed)
"""

if __name__ == "__main__":
    # Quick test
    print("RUNECLAW LLM Provider System")
    print("=" * 50)
    print(f"Supported providers: {[p.value for p in LLMProvider]}")
    print("\nProvider Catalog:")
    for provider, info in PROVIDER_CATALOG.items():
        free = "✅ FREE TIER" if info.get("free_tier") else "💳 PAID"
        speed = info.get("speed", "?")
        print(f"  {provider.value:<12} | {free} | Speed: {speed:<10} | {info.get('default_model', '')}")
    print("\n.env additions:")
    print(ENV_ADDITIONS)
