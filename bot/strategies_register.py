"""Telegram renderer for the canonical RUNECLAW Top-10 Strategy Register.

Single source of truth: bot/data/register.json (Phase 1 canonical register).
Read-only informational cards only — no trade calls framed as advice, no return
promises, no "AI edge" claims, no mule.page references.
"""

from __future__ import annotations

import html
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

DEFAULT_REGISTER_PATH: Path = Path(__file__).resolve().parent / "data" / "register.json"
CANONICAL_WEB_URL = "https://humanoid-traders.com/strategies"


@lru_cache(maxsize=4)
def load_register(path: Path = DEFAULT_REGISTER_PATH) -> dict[str, Any]:
    """Load and parse register.json from disk."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def _fmt_num(val: Any, suffix: str = "", signed: bool = False) -> str:
    if val is None:
        return "n/a"
    try:
        f = float(val)
    except (TypeError, ValueError):
        return html.escape(str(val))
    sign = "+" if signed and f > 0 else ""
    return f"{sign}{f:.2f}{suffix}"


def _status_label(card: dict[str, Any], *, is_live_ref: bool = False) -> str:
    if is_live_ref:
        return "LIVE REFERENCE"
    return str(card.get("status") or "UNKNOWN").upper()


def list_valid_ids(register: dict[str, Any] | None = None) -> list[str]:
    """Return all canonical strategy IDs (live reference + top_10)."""
    reg = register if register is not None else load_register()
    ids: list[str] = []
    live_ref = reg.get("live_reference")
    if isinstance(live_ref, dict) and live_ref.get("id"):
        ids.append(str(live_ref["id"]))
    for card in reg.get("top_10") or []:
        if isinstance(card, dict) and card.get("id"):
            ids.append(str(card["id"]))
    return ids


def find_strategy(
    query: str, register: dict[str, Any] | None = None
) -> tuple[dict[str, Any], bool] | None:
    """Case-insensitive lookup by canonical id or canonical_primary_candidate_id.

    Returns (card_dict, is_live_ref) or None if not found.
    """
    needle = query.strip().lower()
    if not needle:
        return None
    reg = register if register is not None else load_register()

    live_ref = reg.get("live_reference")
    if isinstance(live_ref, dict):
        keys = {
            str(live_ref.get("id") or "").lower(),
            str(live_ref.get("canonical_primary_candidate_id") or "").lower(),
        }
        if needle in keys:
            return live_ref, True

    for card in reg.get("top_10") or []:
        if not isinstance(card, dict):
            continue
        keys = {
            str(card.get("id") or "").lower(),
            str(card.get("canonical_primary_candidate_id") or "").lower(),
        }
        if needle in keys:
            return card, False

    return None


def _summary_line(card: dict[str, Any], *, is_live_ref: bool = False) -> str:
    cid = html.escape(str(card.get("id") or ""))
    name = html.escape(str(card.get("name") or ""))
    status = html.escape(_status_label(card, is_live_ref=is_live_ref))
    tier = html.escape(str(card.get("tier") or "?"))
    rm = card.get("ranking_metrics") or {}
    n_days = rm.get("n_days", "?")
    d_start = html.escape(str(rm.get("date_start_utc") or "?"))
    d_end = html.escape(str(rm.get("date_end_utc") or "?"))
    sharpe = _fmt_num(rm.get("net_sharpe"))
    ret = _fmt_num(rm.get("total_return_pct"), "%", signed=True)
    mdd = _fmt_num(rm.get("max_dd_pct"), "%")
    return (
        f"• <b>{cid}</b> [{status} | Tier {tier}] — {name}\n"
        f"  {n_days}d ({d_start}..{d_end}) | Net Sharpe <code>{sharpe}</code> | "
        f"Ret <code>{ret}</code> | MaxDD <code>{mdd}</code>"
    )


def render_strategies_summary(register: dict[str, Any] | None = None) -> str:
    """Render /strategies overview: RC-REF-01 + Top-10 cards from register.json."""
    reg = register if register is not None else load_register()
    meta = reg.get("metadata") or {}
    trial_n = meta.get("trial_count_n", 1218)
    live_ref = reg.get("live_reference") or {}
    top_10 = reg.get("top_10") or []

    lines: list[str] = [
        "<b>RUNECLAW Canonical Top-10 Strategy Register</b>",
        (
            f"<i>Read-only register · DSR N={trial_n:,} "
            "(nothing clears catalog-wide DSR today) · backtest ≠ live</i>"
        ),
        "",
        "<b>Live Reference</b>",
        _summary_line(live_ref, is_live_ref=True),
        "",
        "<b>Top-10 Ranked Candidates (net of costs)</b>",
    ]
    for card in top_10:
        lines.append(_summary_line(card, is_live_ref=False))

    lines.extend([
        "",
        (
            # /strategies <ID>, not /strategy <ID>: this card is shown to every
            # member, and /strategy is the operator's command, which answers
            # nobody else. A card names only a door its reader can open.
            "Run <code>/strategies &lt;ID&gt;</code> (e.g. <code>/strategies RC-S01</code> "
            "or <code>/strategies RC-REF-01</code>) for full card details."
        ),
        f"Web register: {CANONICAL_WEB_URL}",
        "<i>Not financial advice. Informational status cards only — backtest ≠ live.</i>",
    ])
    return "\n".join(lines)


def render_strategy_detail(query: str, register: dict[str, Any] | None = None) -> str:
    """Render /strategy <ID> full card, or a clean list of valid IDs if unknown."""
    reg = register if register is not None else load_register()
    found = find_strategy(query, reg)
    if found is None:
        valid = ", ".join(f"<code>{html.escape(i)}</code>" for i in list_valid_ids(reg))
        return (
            f"Unknown strategy ID: <code>{html.escape(query.strip())}</code>.\n"
            f"Valid IDs: {valid}\n"
            "Use <code>/strategies</code> to view the full register.\n"
            "<i>Not financial advice.</i>"
        )

    card, is_live_ref = found
    cid = html.escape(str(card.get("id") or ""))
    cand_id = html.escape(str(card.get("canonical_primary_candidate_id") or ""))
    name = html.escape(str(card.get("name") or ""))
    status = html.escape(_status_label(card, is_live_ref=is_live_ref))
    tier = html.escape(str(card.get("tier") or "?"))
    venue = html.escape(str(card.get("venue_universe") or "n/a"))
    tf = html.escape(str(card.get("timeframe") or "n/a"))
    entry = html.escape(str(card.get("entry") or "n/a"))
    exit_rule = html.escape(str(card.get("exit") or "n/a"))
    stop = html.escape(str(card.get("stop") or "n/a"))
    sizing = html.escape(str(card.get("sizing_leverage") or "n/a"))
    cost_basis = html.escape(str(card.get("cost_basis") or "n/a"))
    gate = html.escape(str(card.get("gate_to_next_stage") or "n/a"))
    where = html.escape(str(card.get("where_it_runs") or "n/a"))

    rm = card.get("ranking_metrics") or {}
    n_days = rm.get("n_days", "?")
    d_start = html.escape(str(rm.get("date_start_utc") or "?"))
    d_end = html.escape(str(rm.get("date_end_utc") or "?"))
    sharpe = _fmt_num(rm.get("net_sharpe"))
    p05 = _fmt_num(rm.get("boot_p05_sharpe"))
    ret = _fmt_num(rm.get("total_return_pct"), "%", signed=True)
    mdd = _fmt_num(rm.get("max_dd_pct"), "%")

    ev_lines: list[str] = []
    for row in card.get("evidence_table") or []:
        if not isinstance(row, dict):
            continue
        fp = row.get("file_path")
        sha = row.get("sha256")
        stage = row.get("stage") or "stage"
        if fp and sha:
            fname = html.escape(Path(str(fp)).name)
            ev_lines.append(
                f"  • {html.escape(str(stage))}: <code>{html.escape(str(sha)[:16])}…</code> ({fname})"
            )
    if not ev_lines:
        ev_lines.append("  • n/a")

    risks = card.get("known_risks")
    if isinstance(risks, list):
        risk_str = "; ".join(html.escape(str(r)) for r in risks if r)
    else:
        risk_str = html.escape(str(risks or "n/a"))

    metrics_line = (
        f"Metrics (net): Sharpe <code>{sharpe}</code> | Boot p05 <code>{p05}</code> | "
        f"Ret <code>{ret}</code> | MaxDD <code>{mdd}</code>"
    )
    lines = [
        f"<b>{cid} — {name}</b>",
        f"Status: <b>{status}</b> | Tier: <b>{tier}</b> | Candidate: <code>{cand_id}</code>",
        f"Venue/Universe: {venue}",
        f"Timeframe: {tf}",
        f"Window: {n_days}d ({d_start} .. {d_end} UTC)",
        metrics_line,
        f"Cost basis: {cost_basis}",
        f"Entry: {entry}",
        f"Exit: {exit_rule}",
        f"Stop: {stop}",
        f"Sizing: {sizing}",
        f"Where it runs: {where}",
        f"Known risks: {risk_str}",
        f"Gate to next stage: {gate}",
        "Evidence hashes:",
        *ev_lines,
        "",
        "<i>backtest ≠ live · Not financial advice. Informational card only.</i>",
    ]
    return "\n".join(lines)
