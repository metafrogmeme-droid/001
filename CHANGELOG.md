# Changelog

All notable changes to RUNECLAW will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/).

## Unreleased

- Claw Guard: `bot/claw_guard/admin_calls.py` finds upgrade and admin-key calls (proxy upgrades,
  admin and owner changes, multisig signer changes, delegatecall, EIP-7702 delegations),
  including inside multicall and batch calls, and blocks them unless the user's own rule
  allows them. A library only: not wired to the order path or any route.
  See `docs/CLAW_GUARD_ADMIN_CALLS.md`.
- Claw Guard: `bot/claw_guard/erc8481.py` writes an ERC-8481 (draft) pre-sign risk report from
  the admin-call check's answer: EIP-712 typed data bound to the exact request, typed findings,
  coverage gaps, no score and no verdict. Off by default (`CLAW_GUARD_ERC8481`), signs only through
  an injected signer, not wired to any route. Checked against the draft's test vectors, including
  the `on-list` set credited to RUNECLAW. See `docs/CLAW_GUARD_ERC8481.md`.
- Claude Security workflow (`.github/workflows/claude-security.yml`,
  `docs/CLAUDE_SECURITY.md`): on `pull_request` only, fails on high, and
  posts one comment review. The action is referenced at pin
  `d0d514288960e7a78e1a76e4a3ec694416458726` (v0.13.0), not vendored.
  The scan runs only when the `ANTHROPIC_API_KEY` repository secret is set;
  without it the job succeeds and reports that it skipped. Adding a key
  is Patrick's step (its own Claude Console workspace with a spend limit).
  This does not change branch protection.
- Deep Audit V6 (`docs/AUDIT_REPORT_V6.md`): 18 findings (5 fixed, 13 documented).
  Fixes: enforced `PatternRecord.may_override_risk` on assignment (was
  construction-only); made the compliance restricted-jurisdiction block
  casing/whitespace-insensitive; fixed a `BacktestValidationGate` re-entrant-lock
  deadlock that hung the test suite; made `MultiUserPortfolio` keys canonical so a
  portfolio is never silently recreated; armed the per-symbol cooldown on
  liquidation. Adds `tests/test_audit_v6_fixes.py`.
- Claw Guard: `bot/claw_guard/outbound_exfil.py` treats a tool or web reply as
  data and blocks a request or tool call that carries agent settings (system
  prompt, tool list, environment values, git identity, keys, instance details),
  also when percent-, base64- or hex-encoded. No model is asked. Wired only in
  the chat tool executor, behind `CLAW_GUARD_OUTBOUND_ENABLED` (off by default).
  Not on the order path. See `docs/CLAW_GUARD_OUTBOUND.md`.
- Initial open-source release for Bitget AI Base Camp Hackathon S1.
