"""Announce the year's top giver and receiver once the year's last taco day has ended."""

import logging

from . import tacotime
from .config import TACO_CHANNEL
from .db import Database

log = logging.getLogger(__name__)

# If the bot is down at the rollover it still announces within this many days.
CATCH_UP_DAYS = 7


def due_year(now: float) -> int | None:
    """The year to announce, from the rollover hour (NZ) on 1 January."""
    day = tacotime.taco_day(now)
    if day.month == 1 and day.day <= CATCH_UP_DAYS:
        return day.year - 1
    return None


def _winner_line(label: str, winners: tuple[list[str], int], verb: str) -> str:
    users, total = winners
    names = " and ".join(f"<@{u}>" for u in users)
    plural = "taco" if total == 1 else "tacos"
    each = " each" if len(users) > 1 else ""
    return f"{label}{'s' if len(users) > 1 else ''}:* {names}, with {total} {plural} {verb}{each}"


def announcement_text(year: int, winners: dict[str, tuple[list[str], int]]) -> str:
    return "\n".join(
        [
            "🎉 *Happy New Year, everyone!* 🌮",
            "",
            f"Thank you for all the appreciation you shared in {year}. Here's who stood out:",
            "",
            "🏆 " + _winner_line("*Top giver", winners["given"], "given"),
            "🌟 " + _winner_line("*Top receiver", winners["received"], "received"),
            "",
            f"Congratulations, and here's to a taco-filled {year + 1}!",
        ]
    )


async def announce_if_due(client, db: Database, lookup, now: float) -> bool:
    year = due_year(now)
    if year is None or db.is_announced(year):
        return False
    winners = db.year_winners(year)
    if winners is None:
        log.info("Year %d is due for announcement but nobody gave or received tacos", year)
        return False
    log.info("Announcing the %d winners in #%s", year, TACO_CHANNEL)
    channel = await lookup.channel_id(TACO_CHANNEL)
    if channel is None:
        log.error("#%s not found; will retry the year-end announcement", TACO_CHANNEL)
        return False
    # Marked only after posting, so a failed post is retried.
    await client.chat_postMessage(channel=channel, text=announcement_text(year, winners))
    db.mark_announced(year)
    return True
