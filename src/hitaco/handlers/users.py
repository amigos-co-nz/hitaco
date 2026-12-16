"""Deactivate people who leave the workspace (and reactivate returners)."""

import logging

from ..db import Database
from ..slack_lookup import SlackLookup

log = logging.getLogger(__name__)


async def sync_users(client, db: Database) -> None:
    """Catch departures that happened while the bot was offline."""
    known = db.known_user_ids()
    log.debug("Syncing %d known users", len(known))
    async for page in await client.users_list(limit=200):
        for member in page["members"]:
            if member["id"] in known:
                db.set_user_active(member["id"], not member.get("deleted", False))
    log.info("Synced %d known users", len(known))


def register(app, db: Database, lookup: SlackLookup) -> None:
    @app.event("user_change")
    async def on_user_change(event):
        user = event["user"]
        log.debug("user_change for %s (deleted=%s)", user["id"], user.get("deleted", False))
        lookup.remember(user)
        db.set_user_active(user["id"], not user.get("deleted", False))
