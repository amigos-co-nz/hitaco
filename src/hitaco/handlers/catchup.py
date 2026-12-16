"""Record gifts posted in #tacos while the bot was offline."""

import logging
import time

from slack_sdk.errors import SlackApiError

from ..config import TACO_CHANNEL
from ..db import Database
from ..logging_setup import SESSION
from ..slack_lookup import SlackLookup
from .giving import handle_message

log = logging.getLogger(__name__)


async def _pages(call, key: str, **kwargs):
    cursor = None
    while True:
        response = await call(**kwargs, **({"cursor": cursor} if cursor else {}))
        for item in response.get(key, []):
            yield item
        cursor = (response.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            return


async def catch_up(client, db: Database, lookup: SlackLookup, team_id: str, app_id: str) -> int:
    token = SESSION.set("catchup")  # replayed gifts share one session in the logs
    try:
        return await _catch_up(client, db, lookup, team_id, app_id)
    finally:
        SESSION.reset(token)


async def _catch_up(client, db: Database, lookup: SlackLookup, team_id: str, app_id: str) -> int:
    """Replay #tacos messages newer than the last one handled, oldest first. Returns how many
    messages were replayed. Safe to repeat: a message already recorded counts once. The first
    ever run starts from now rather than replaying the channel's whole history."""
    since = db.last_seen_ts()
    if since is None:
        log.info("First run: starting from now, no history replayed")
        db.mark_seen(f"{time.time():.6f}")
        return 0
    channel = await lookup.channel_id(TACO_CHANNEL)
    if not channel:
        log.warning("Not in #%s, so nothing to catch up on", TACO_CHANNEL)
        return 0

    log.info("Catching up on #%s since %s", TACO_CHANNEL, since)
    found: dict[str, dict] = {}
    async for message in _pages(
        client.conversations_history, "messages", channel=channel, oldest=since, limit=200
    ):
        found[message["ts"]] = message
        if message.get("reply_count"):  # replies inside threads aren't in the history
            async for reply in _pages(
                client.conversations_replies,
                "messages",
                channel=channel,
                ts=message["ts"],
                oldest=since,
                limit=200,
            ):
                found[reply["ts"]] = reply
    newer = [m for ts, m in found.items() if float(ts) > float(since)]
    for message in sorted(newer, key=lambda m: float(m["ts"])):
        message = {**message, "channel": channel}
        try:
            await handle_message(client, db, lookup, message, team_id, app_id, live=False)
        except SlackApiError:
            log.exception("Could not replay message %s; stopping here", message["ts"])
            return len(newer)  # leave the marker so the next start retries from here
        db.mark_seen(message["ts"])
    log.info("Caught up on %d message(s) from #%s", len(newer), TACO_CHANNEL)
    return len(newer)
