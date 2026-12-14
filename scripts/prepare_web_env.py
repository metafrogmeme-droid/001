#!/usr/bin/env python3
"""Build the persistent web .env without copying bot-local URLs.

The bot and API bridge listen on loopback on the bot box.  The web container
must reach both through the public tunnel, so both web URL variables are
derived from PUBLIC_GATEWAY_URL.  Existing web-only keys are preserved,
except a copy of the bot token: the website's Telegram login needs only the
key derived from it (TELEGRAM_LOGIN_KEY) and the bot's public id
(TELEGRAM_BOT_ID), which this writes.
"""
from __future__ import annotations

import hashlib
import ipaddress
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

PROVENANCE_KEYS = ("BUILD_SHA", "SOURCE_COMMIT", "BUILD_TIME")

SHARED_KEYS = (
    "APP_BASE_URL",
    "BOT_SYNC_SECRET",
    "JWT_SECRET",
    "WEB_CREDS_KEY",
    "WEB_GATEWAY_SECRET",
)

# Log in with Telegram (app/lib/telegram_login.js) verifies the Login Widget's
# signature with SHA-256 of the bot token. This build derives that key from
# the bot's .env, so the internet-facing web container holds a key that can
# check a login and cannot run the bot, and it removes a bot token copied into
# web.env by hand. The switch, TELEGRAM_LOGIN_ENABLED, is the operator's own
# line in web.env: it is preserved like any web-only key and never set here.
TELEGRAM_LOGIN_KEY = "TELEGRAM_LOGIN_KEY"
BOT_TOKEN_KEYS = ("TELEGRAM_BOT_TOKEN", "BOT_TOKEN")
# The page opens Telegram's login popup with the bot's numeric id
# (Telegram.Login.auth). It is the part of the token before the colon: it names
# the bot and cannot act as it. The part after the colon is the secret and is
# never written. Whether the id has a valid length is the app's reading
# (app/lib/telegram_login.js botId); this writes ASCII digits or nothing.
TELEGRAM_BOT_ID = "TELEGRAM_BOT_ID"


def telegram_login_key(bot_token: str) -> str:
    """SHA-256 of the bot token, hex: the key Telegram's login check uses."""
    return hashlib.sha256(bot_token.encode("utf-8")).hexdigest()


def telegram_bot_id(bot_token: str) -> str | None:
    """The digits before the token's colon, or None when there are none.

    A value with no colon is all secret, so nothing of it is returned.
    """
    head, sep, _secret = bot_token.partition(":")
    if not sep or not head.isascii() or not head.isdigit():
        return None
    return head


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or not key.replace("_", "a").isalnum() or not key[0].isalpha():
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def public_gateway(value: str) -> str:
    value = value.strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username:
        raise ValueError("PUBLIC_GATEWAY_URL must be a public https URL")
    host = parsed.hostname.lower()
    if host in {"localhost", "::1"} or host.endswith((".local", ".internal")):
        raise ValueError("PUBLIC_GATEWAY_URL must not be loopback or internal")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None  # a DNS hostname, which is the normal case
    if address is not None:
        if address.is_private or address.is_loopback:
            raise ValueError("PUBLIC_GATEWAY_URL must not be a private address")
    return value


def source_provenance(repo: Path) -> dict[str, str]:
    """Return real checkout metadata, or nothing rather than a stale label."""
    def git_value(*args: str) -> str:
        try:
            result = subprocess.run(
                ["git", "-C", str(repo), *args],
                check=True,
                capture_output=True,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return result.stdout.strip()

    sha = git_value("rev-parse", "HEAD").lower()
    if len(sha) != 40 or any(ch not in "0123456789abcdef" for ch in sha):
        return {}
    out = {"SOURCE_COMMIT": sha}
    committed_at = git_value("show", "-s", "--format=%cI", "HEAD")
    if committed_at:
        out["BUILD_TIME"] = committed_at
    return out


def build_web_env(
    bot: dict[str, str],
    existing: dict[str, str],
    provenance: dict[str, str] | None = None,
) -> dict[str, str]:
    missing = [key for key in ("PUBLIC_GATEWAY_URL", *SHARED_KEYS) if not bot.get(key)]
    if missing:
        raise ValueError("bot environment is missing required keys: " + ", ".join(missing))
    if len(bot["BOT_SYNC_SECRET"]) < 32:
        raise ValueError("BOT_SYNC_SECRET is shorter than 32 characters")
    if len(bot["WEB_GATEWAY_SECRET"]) < 32:
        raise ValueError("WEB_GATEWAY_SECRET is shorter than 32 characters")

    endpoint = public_gateway(bot["PUBLIC_GATEWAY_URL"])
    out = dict(existing)
    # Never preserve an older deploy's label. Missing provenance is reported as
    # unknown by the app, which is safer than confidently naming stale code.
    for key in PROVENANCE_KEYS:
        out.pop(key, None)
    for key in SHARED_KEYS:
        out[key] = bot[key]
    for key in BOT_TOKEN_KEYS:
        out.pop(key, None)
    bot_token = bot.get("TELEGRAM_BOT_TOKEN", "").strip()
    if bot_token:
        out[TELEGRAM_LOGIN_KEY] = telegram_login_key(bot_token)
    else:
        # A key for a token the bot no longer holds would verify logins the
        # bot cannot back; with no token the login is off, as the app reads it.
        out.pop(TELEGRAM_LOGIN_KEY, None)
    bot_id = telegram_bot_id(bot_token) if bot_token else None
    if bot_id is not None:
        out[TELEGRAM_BOT_ID] = bot_id
    else:
        # Rebuilt every deploy, like the key: an id typed by hand, or left by
        # an older token, would open the popup for a bot this deploy does not
        # name.
        out.pop(TELEGRAM_BOT_ID, None)
    out.update({
        "NODE_ENV": "production",
        "PORT": "3000",
        "BOT_GATEWAY_URL": endpoint,
        "BOT_API_URL": endpoint,
    })
    if provenance:
        out.update(provenance)
    return out


def write_atomic(path: Path, values: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    for key, value in values.items():
        if "\n" in value or "\r" in value:
            raise ValueError(f"{key} contains a newline")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for key in sorted(values):
                handle.write(f"{key}={values[key]}\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def main(argv: list[str]) -> int:
    source = Path(argv[1]) if len(argv) > 1 else Path(".env")
    destination = (Path(argv[2]) if len(argv) > 2
                   else Path.home() / "runeclaw-persist" / "web.env")
    try:
        repo = Path(__file__).resolve().parents[1]
        values = build_web_env(
            read_env(source), read_env(destination), source_provenance(repo)
        )
        write_atomic(destination, values)
    except (OSError, ValueError) as exc:
        print(f"prepare_web_env: {exc}", file=sys.stderr)
        return 1
    print(f"web environment ready: {destination} (BOT gateway + API bridge use PUBLIC_GATEWAY_URL)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
