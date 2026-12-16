"""Names for the audit log's admin filter."""

import logging

from slack_sdk.errors import SlackApiError

from . import audit
from .db import Database
from .slack_lookup import SlackLookup, display_name

log = logging.getLogger(__name__)


async def filter_labels(db: Database, lookup: SlackLookup) -> dict[str, str]:
    """{user_id: label} for the audit log's admin filter: current, former and deactivated."""
    current = set(await lookup.admin_ids())
    everyone = current | set(db.admin_roster()) | db.audit_people(audit.HIDDEN)
    labels = {}
    for user_id in everyone:
        try:
            user = await lookup.user(user_id)
        except SlackApiError:
            log.warning("Could not look up %s", user_id)
            user = {}
        name = display_name(user, user_id)
        if user.get("deleted"):
            name += " (deactivated)"
        elif user_id not in current:
            name += " (former admin)"
        labels[user_id] = name
    return labels
