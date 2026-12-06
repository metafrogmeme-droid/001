"""Where general copy says the server never holds a key, the one exception is said beside it.

The owner approved the exception on 5 December 2026: an allowlisted admin's
own Bitget API key may sign that admin's own orders on the admin v2.1 path.
A page that keeps the absolute sentence and loses the caveat is a stale
claim, so each of the five places that state the general rule is held to
both. Mint, swap and anchor copy states its own feature's rule, is not in
this list, and did not change.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from bot.core.v21_trade import flags
from bot.web import mainnet_guard

ROOT = Path(__file__).resolve().parents[1]

#: file -> the sentence in it that states the general rule.
GENERAL_RULE = {
    "CLAUDE.md": "On mainnet the server never holds keys and never signs.",
    "docs/ANCHORS.md": "On mainnet the server never holds a key and never signs.",
    "app/docs/GOLIVE_RUNBOOK.md":
        "The server never holds keys, never signs transactions, never sends them.",
    "docs/INTEROP.md": "**Non-custodial authority envelope.**",
    "app/lib/email_templates/copy.en.js":
        "The server never holds mainnet keys or signs for users. You hold the keys.",
}
#: What a caveat has to say, in every one of them.
CAVEAT_SAYS = ("API key", "encrypted", "trade-only", "withdrawals off")

_OPENS = re.compile(r"\b(One exception|One caveat|Caveat)\b")
#: Where a block of prose ends: a blank line, the next bullet, or the end of a JS string.
_BLOCK_END = re.compile(r"\n\n|\n- |',\n")


def _caveat(rel: str, root: Path = ROOT) -> tuple[str, str]:
    """(what stands between the rule and its caveat, the caveat's own block)."""
    text = (root / rel).read_text(encoding="utf-8")
    rule = GENERAL_RULE[rel]
    assert text.count(rule) == 1, f"{rel} states the general rule {text.count(rule)} times"
    after = text[text.index(rule) + len(rule):]
    opened = _OPENS.search(after)
    assert opened is not None, f"{rel} states the general rule and no caveat follows it"
    block = after[opened.start():]
    ended = _BLOCK_END.search(block)
    return after[:opened.start()], block[:ended.start()] if ended else block


@pytest.mark.parametrize("rel", sorted(GENERAL_RULE))
def test_the_caveat_is_beside_the_general_rule_and_says_what_the_key_may_do(rel):
    between, caveat = _caveat(rel)
    assert len(_BLOCK_END.findall(between)) <= 1, (
        f"{rel}: the caveat is not beside the rule; this stands between them: {between!r}")
    said = " ".join(caveat.split())
    for words in CAVEAT_SAYS:
        assert words in said, f"{rel}: the caveat does not say {words!r}"
    assert "5 Dec" in said or rel.endswith(".js"), f"{rel}: the caveat does not date the approval"


def test_the_public_email_states_the_caveat_without_naming_the_admin_path():
    """The welcome email is public. It says what kind of key the server keeps,
    and names no admin feature, switch or internal path."""
    _, caveat = _caveat("app/lib/email_templates/copy.en.js")
    for internal in ("admin", "v2.1", "Bitget", "ADMIN_", "bot/", "mainnet_guard"):
        assert internal not in caveat, internal
    assert "wallet key" in caveat and "your own exchange account" in caveat


def test_the_agent_guide_names_the_door_and_the_switches_that_exist():
    """A guide that names a door claims the door is there."""
    _, caveat = _caveat("CLAUDE.md")
    said = " ".join(caveat.split())
    assert "`admin_bitget_live_refusal`" in said
    assert callable(mainnet_guard.admin_bitget_live_refusal)
    assert "`bot/web/mainnet_guard.py`" in said and (ROOT / "bot/web/mainnet_guard.py").is_file()
    assert "`bot/core/v21_trade/`" in said and (ROOT / "bot/core/v21_trade").is_dir()
    for switch in (flags.FLAG_ENABLED, flags.FLAG_LIVE):
        assert f"`{switch}`" in said, switch
    assert "signs no chain transaction" in said


def test_a_rule_that_lost_its_caveat_is_caught(tmp_path):
    """The reader above has both arms: the rule alone, and a caveat that drifted away."""
    rel = "docs/ANCHORS.md"
    rule = GENERAL_RULE[rel]
    (tmp_path / "docs").mkdir()
    page = tmp_path / rel

    page.write_text(f"## Signing\n\n{rule} No anchor adds a key.\n\nBitcoin is different.\n")
    with pytest.raises(AssertionError, match="no caveat follows"):
        _caveat(rel, tmp_path)

    page.write_text(f"{rule}\n\nBitcoin is different.\n\nMore.\n\nOne caveat: an API key.\n")
    between, _ = _caveat(rel, tmp_path)
    assert len(_BLOCK_END.findall(between)) > 1, "a caveat three paragraphs on is not beside it"

    page.write_text(f"{rule}\n\nOne caveat: an API key, encrypted.\n\nElsewhere: trade-only.\n")
    _, caveat = _caveat(rel, tmp_path)
    assert "encrypted" in caveat and "trade-only" not in caveat, (
        "words in a later paragraph are not the caveat's")

    page.write_text(f"{rule}\n\n{rule}\n\nOne caveat: an API key.\n")
    with pytest.raises(AssertionError, match="2 times"):
        _caveat(rel, tmp_path)
