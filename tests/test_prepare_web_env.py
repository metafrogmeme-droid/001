from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "prepare_web_env.py"
SPEC = importlib.util.spec_from_file_location("prepare_web_env", SCRIPT)
assert SPEC and SPEC.loader
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)


def _bot_env(**overrides: str) -> dict[str, str]:
    values = {
        "PUBLIC_GATEWAY_URL": "https://gateway.example.test/",
        "BOT_GATEWAY_URL": "http://127.0.0.1:8080",
        "BOT_SYNC_SECRET": "s" * 32,
        "WEB_GATEWAY_SECRET": "g" * 32,
        "WEB_CREDS_KEY": "0123456789abcdef" * 4,
        "JWT_SECRET": "j" * 32,
        "APP_BASE_URL": "https://app.example.test",
    }
    values.update(overrides)
    return values


def test_both_web_links_are_derived_from_the_public_tunnel():
    out = mod.build_web_env(_bot_env(), {})
    assert out["BOT_GATEWAY_URL"] == "https://gateway.example.test"
    assert out["BOT_API_URL"] == "https://gateway.example.test"
    assert "127.0.0.1" not in out["BOT_GATEWAY_URL"]


def test_current_checkout_replaces_stale_web_provenance():
    provenance = mod.source_provenance(SCRIPT.parents[1])
    assert provenance["SOURCE_COMMIT"]
    out = mod.build_web_env(_bot_env(), {
        "BUILD_SHA": "a" * 40,
        "SOURCE_COMMIT": "b" * 40,
        "BUILD_TIME": "2026-08-19T00:00:00Z",
    }, provenance)
    assert "BUILD_SHA" not in out
    assert out["SOURCE_COMMIT"] == provenance["SOURCE_COMMIT"]
    assert out["BUILD_TIME"] == provenance["BUILD_TIME"]


def test_unresolved_provenance_is_unknown_not_stale():
    out = mod.build_web_env(_bot_env(), {
        "SOURCE_COMMIT": "b" * 40,
        "BUILD_TIME": "2026-08-19T00:00:00Z",
    })
    assert "SOURCE_COMMIT" not in out
    assert "BUILD_TIME" not in out


def test_existing_web_only_settings_survive_regeneration():
    out = mod.build_web_env(_bot_env(), {
        "DATABASE_URL": "mysql://managed-by-the-page",
        "SOCIAL_X_URL": "https://social.example.test",
        "BOT_API_URL": "http://localhost:8000",
    })
    assert out["DATABASE_URL"] == "mysql://managed-by-the-page"
    assert out["SOCIAL_X_URL"] == "https://social.example.test"
    assert out["BOT_API_URL"] == "https://gateway.example.test"


@pytest.mark.parametrize("url", [
    "http://gateway.example.test",
    "https://127.0.0.1:8080",
    "https://localhost:8080",
    "https://10.0.0.2",
    "not-a-url",
])
def test_non_public_gateway_is_refused(url):
    with pytest.raises(ValueError):
        mod.build_web_env(_bot_env(PUBLIC_GATEWAY_URL=url), {})


def test_write_is_private_and_atomic(tmp_path):
    destination = tmp_path / "web.env"
    mod.write_atomic(destination, {"B": "2", "A": "1"})
    assert destination.read_text(encoding="utf-8") == "A=1\nB=2\n"
    assert os.stat(destination).st_mode & 0o777 == 0o600


def test_every_bot_deploy_regenerates_the_persistent_web_environment():
    deploy = (SCRIPT.parents[1] / "deploy.sh").read_text(encoding="utf-8")
    assert "scripts/prepare_web_env.py" in deploy
    assert '"$PERSIST_DIR/web.env"' in deploy


# ── Log in with Telegram: the key, never the token ─────────────────────────
# The website verifies the Login Widget's signature with SHA-256 of the bot
# token (app/lib/telegram_login.js). This build derives that key from the
# bot's .env, so the internet-facing web container holds a key that can check
# a login and cannot run the bot. The switch, TELEGRAM_LOGIN_ENABLED, is the
# operator's own line in web.env and survives every rebuild.

# Not a real token, and not the shape of one (bot/utils/secret_shapes.py).
_TOKEN = "4242:not-a-real-bot-token"


def test_the_login_key_is_derived_from_the_bot_token():
    import hashlib
    out = mod.build_web_env(_bot_env(TELEGRAM_BOT_TOKEN=_TOKEN), {})
    assert out["TELEGRAM_LOGIN_KEY"] == hashlib.sha256(_TOKEN.encode()).hexdigest()
    assert len(out["TELEGRAM_LOGIN_KEY"]) == 64


def test_the_bot_token_itself_never_reaches_the_web_env():
    out = mod.build_web_env(_bot_env(TELEGRAM_BOT_TOKEN=_TOKEN),
                            {"TELEGRAM_BOT_TOKEN": _TOKEN, "BOT_TOKEN": _TOKEN})
    assert "TELEGRAM_BOT_TOKEN" not in out and "BOT_TOKEN" not in out, (
        "a copy left in web.env by hand is removed: the web needs the key only")
    assert _TOKEN not in "\n".join(out.values())


def test_the_operators_switch_survives_regeneration():
    out = mod.build_web_env(_bot_env(TELEGRAM_BOT_TOKEN=_TOKEN),
                            {"TELEGRAM_LOGIN_ENABLED": "1", "TELEGRAM_BOT_USERNAME": "ForkBot"})
    assert out["TELEGRAM_LOGIN_ENABLED"] == "1"
    assert out["TELEGRAM_BOT_USERNAME"] == "ForkBot"


def test_the_switch_is_never_turned_on_by_the_build():
    out = mod.build_web_env(_bot_env(TELEGRAM_BOT_TOKEN=_TOKEN), {})
    assert "TELEGRAM_LOGIN_ENABLED" not in out, "off is the default; only the operator turns it on"


def test_no_bot_token_leaves_no_stale_key():
    out = mod.build_web_env(_bot_env(), {"TELEGRAM_LOGIN_KEY": "a" * 64})
    assert "TELEGRAM_LOGIN_KEY" not in out, (
        "a key for a token the bot no longer holds verifies a login the bot cannot back")


# ── Log in with Telegram: the bot's public id ──────────────────────────────
# The website opens Telegram's login popup with the bot's numeric id
# (Telegram.Login.auth needs it; app/lib/telegram_login.js botId). That id is
# the part of the token before the colon: it names the bot and is not enough
# to act as it. The secret is the part after the colon, which never reaches
# the web env.


def test_the_bot_id_is_the_digits_before_the_colon():
    out = mod.build_web_env(_bot_env(TELEGRAM_BOT_TOKEN=_TOKEN), {})
    assert out["TELEGRAM_BOT_ID"] == "4242"
    assert "not-a-real-bot-token" not in "\n".join(out.values()), "the secret half reached the web env"


def test_no_bot_token_leaves_no_stale_bot_id():
    out = mod.build_web_env(_bot_env(), {"TELEGRAM_BOT_ID": "4242"})
    assert "TELEGRAM_BOT_ID" not in out, "an id for a bot this deploy no longer names"


@pytest.mark.parametrize("token", [
    "not-a-token",            # no colon: the whole value is the secret
    "12ab:not-a-real-bot-token",
    ":not-a-real-bot-token",
    "\u0664\u0662\u0664\u0662:not-a-real-bot-token",  # digits, but not ASCII ones
])
def test_a_token_with_no_numeric_id_writes_no_id(token):
    out = mod.build_web_env(_bot_env(TELEGRAM_BOT_TOKEN=token), {"TELEGRAM_BOT_ID": "4242"})
    assert "TELEGRAM_BOT_ID" not in out
    assert token not in "\n".join(out.values())


def test_the_build_prints_nothing_of_the_token(tmp_path, capsys):
    source = tmp_path / "bot.env"
    source.write_text("\n".join(f"{k}={v}" for k, v in
                                _bot_env(TELEGRAM_BOT_TOKEN=_TOKEN).items()) + "\n", encoding="utf-8")
    assert mod.main(["prepare_web_env.py", str(source), str(tmp_path / "web.env")]) == 0
    printed = capsys.readouterr()
    assert "not-a-real-bot-token" not in printed.out + printed.err
    written = (tmp_path / "web.env").read_text(encoding="utf-8")
    assert "TELEGRAM_BOT_ID=4242\n" in written
