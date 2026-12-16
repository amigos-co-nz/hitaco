"""Checks run once at startup, each logged as one line, so a misconfiguration shows up
immediately and clearly instead of as odd behaviour later.

Fatal (the service exits, since retrying can't fix it): a damaged or unwritable database, or a
Slack token Slack rejects. Everything else is a warning: Slack being unreachable right now,
missing OAuth scopes, or the bot not being in #tacos."""

import logging
import sqlite3
from dataclasses import dataclass, field

from slack_sdk.errors import SlackApiError

from .config import TACO_CHANNEL
from .db import Database
from .handlers.giving import home_link
from .slack_lookup import SlackLookup

log = logging.getLogger("hitaco.selfcheck")

# Kept in step with manifest.yaml by a test.
REQUIRED_SCOPES = frozenset(
    {
        "chat:write",
        "channels:history",
        "channels:read",
        "groups:history",
        "groups:read",
        "users:read",
    }
)
# Errors that retrying can't fix: the token is wrong, revoked or the app is gone.
FATAL_AUTH_ERRORS = frozenset(
    {"invalid_auth", "not_authed", "account_inactive", "token_revoked", "token_expired"}
)


class StartupError(Exception):
    """Something is wrong that restarting won't fix."""


@dataclass(frozen=True)
class Identity:
    team_id: str
    app_id: str

    @property
    def link(self) -> str:
        return home_link(self.team_id, self.app_id)


@dataclass
class SelfCheck:
    identity: Identity | None = None
    warnings: list[str] = field(default_factory=list)

    def warn(self, message: str) -> None:
        log.warning("Self-check: %s", message)
        self.warnings.append(message)


def granted_scopes(response) -> set[str] | None:
    """The scopes on the token, from the `x-oauth-scopes` header of a Web API response."""
    headers = getattr(response, "headers", None) or {}
    for key, value in headers.items():
        if str(key).lower() == "x-oauth-scopes":
            text = value[0] if isinstance(value, list | tuple) else value
            return {s.strip() for s in str(text).split(",") if s.strip()}
    return None


async def identify(client) -> tuple[Identity, set[str] | None]:
    """Which workspace and app this token belongs to, and its scopes if Slack says."""
    who = await client.auth_test()
    bot = await client.bots_info(bot=who.get("bot_id"))
    team_id = str(who.get("team_id") or "")
    app_id = str((bot.get("bot") or {}).get("app_id") or "")
    if not team_id or not app_id:
        raise RuntimeError("Slack did not say which workspace and app this is")
    return Identity(team_id, app_id), granted_scopes(who)


def open_database(path: str) -> Database:
    """Open the database, turning "can't open it" into a clear, actionable message."""
    try:
        return Database(path)
    except (sqlite3.Error, OSError) as error:
        raise StartupError(
            f"cannot open the database at {path!r} ({error}). Check HITACO_DB: its folder must "
            "exist and be writable by this user. The production paths (/var/lib/hitaco, "
            "/var/log/hitaco) only work on the server; see the dev values in .env.example."
        ) from error


def check_database(db: Database) -> None:
    problems = db.integrity_problems()
    if problems:
        raise StartupError(
            "database integrity check FAILED, restore from a backup: " + "; ".join(problems[:5])
        )
    log.info("Self-check: database integrity ok")
    try:
        db.check_writable()
    except sqlite3.Error as error:
        raise StartupError(f"database is not writable: {error}") from error
    log.info("Self-check: database is writable")


async def run_self_check(client, db: Database, lookup: SlackLookup) -> SelfCheck:
    result = SelfCheck()
    check_database(db)
    if orphans := db.foreign_key_problems():
        result.warn(f"{len(orphans)} row(s) reference missing data, e.g. {orphans[0]}")

    try:
        result.identity, scopes = await identify(client)
        log.info(
            "Self-check: Slack token ok (workspace %s, app %s)",
            result.identity.team_id,
            result.identity.app_id,
        )
        if scopes is None:
            log.info("Self-check: Slack did not report token scopes; not checked")
        elif missing := REQUIRED_SCOPES - scopes:
            result.warn(f"token is missing scopes: {', '.join(sorted(missing))}")
        else:
            log.info("Self-check: all required scopes granted")
    except SlackApiError as error:
        code = error.response.get("error") if error.response else None
        if code in FATAL_AUTH_ERRORS:
            raise StartupError(f"Slack rejected the bot token ({code})") from error
        result.warn(f"Slack refused the token check ({code}); will keep trying")
    except Exception as error:
        result.warn(f"could not reach Slack ({type(error).__name__}); will keep trying")

    if result.identity is not None:
        try:
            if await lookup.channel_id(TACO_CHANNEL) is None:
                result.warn(f"the bot is not in #{TACO_CHANNEL}: invite it with /invite @HiTaco")
            else:
                log.info("Self-check: bot is in #%s", TACO_CHANNEL)
        except Exception as error:
            result.warn(f"could not look up #{TACO_CHANNEL} ({type(error).__name__})")

    if result.warnings:
        log.warning(
            "Self-check finished with %d warning(s): HiTaco may not work fully",
            len(result.warnings),
        )
    else:
        log.info("Self-check passed: ready")
    return result
