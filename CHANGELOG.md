# Changelog

All notable changes to RUNECLAW will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/).

## Unreleased

- Claude Security workflow (`.github/workflows/claude-security.yml`,
  `docs/CLAUDE_SECURITY.md`): on `pull_request` only, fails on high, and
  posts one comment review. The action is referenced at pin
  `d0d514288960e7a78e1a76e4a3ec694416458726` (v0.13.0), not vendored.
  The `ANTHROPIC_API_KEY` repository secret is Patrick's step (its own
  Claude Console workspace with a spend limit). GitHub Actions billing
  must be fixed before the job can run. This does not change branch
  protection.
- Deep Audit V6 (`docs/AUDIT_REPORT_V6.md`): 18 findings (5 fixed, 13 documented).
  Fixes: enforced `PatternRecord.may_override_risk` on assignment (was
  construction-only); made the compliance restricted-jurisdiction block
  casing/whitespace-insensitive; fixed a `BacktestValidationGate` re-entrant-lock
  deadlock that hung the test suite; made `MultiUserPortfolio` keys canonical so a
  portfolio is never silently recreated; armed the per-symbol cooldown on
  liquidation. Adds `tests/test_audit_v6_fixes.py`.
- Initial open-source release for Bitget AI Base Camp Hackathon S1.
