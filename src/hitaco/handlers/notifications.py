"""DMs about redemptions: to handlers, and to the person who redeemed."""

import logging
from datetime import UTC, datetime, timedelta

from slack_sdk.errors import SlackApiError

from ..db import Database, Redemption
from ..slack_lookup import SlackLookup
from ..ui import _slack_date, escape, item_text

log = logging.getLogger(__name__)


def new_admin_text(link: str) -> str:
    return "\n".join(
        [
            "👋 *You've been made a HiTaco admin.*",
            "",
            "From the HiTaco home page you can now:",
            "• add, edit, hide and remove rewards",
            "• complete or refund redemptions",
            "• give bonus tacos",
            "• view the audit log",
            "",
            "📝 *Please note: every action you take as an admin is logged*, with your name "
            "and the time, and other admins can see it.",
            "",
            f"<{link}|Open the HiTaco home page>",
        ]
    )


def pending_text(r: Redemption, link: str) -> str:
    lines = [
        "🔔 *New pending redemption*",
        f"*#{r.id}* <@{r.user_id}> redeemed *{item_text(r.reward_name, r.variant_name)}* "
        f"for {r.cost} 🌮",
    ]
    if r.note:
        lines.append(f"Note: {escape(r.note)}")
    lines.append(f"An admin can complete it from the *Redemptions* page in <{link}|HiTaco>.")
    return "\n".join(lines)


def completed_text(r: Redemption, admin_id: str, locations: list[str]) -> str:
    lines = [
        f"✅ Your redemption of *{item_text(r.reward_name, r.variant_name)}* is ready: "
        f"<@{admin_id}> marked it complete."
    ]
    if locations:
        lines.append("📍 " + ", ".join(escape(name) for name in locations))
    return "\n".join(lines)


async def notify_completed(client, db: Database, redemption_id: int, admin_id: str) -> bool:
    """Tell the person their redemption was fulfilled. Never raises: a person who can't be
    messaged (left the workspace, deactivated) mustn't break the admin's click."""
    redemption = db.get_redemption(redemption_id)
    if redemption is None:
        log.warning("Completed redemption #%d vanished before the person was told", redemption_id)
        return False
    text = completed_text(redemption, admin_id, db.redemption_locations(redemption_id))
    try:
        await client.chat_postMessage(channel=redemption.user_id, text=text)
    except SlackApiError:
        log.exception(
            "Could not tell %s redemption #%d is complete", redemption.user_id, redemption_id
        )
        return False
    log.info("Told %s redemption #%d is complete", redemption.user_id, redemption_id)
    return True


async def notify_handlers(
    client, db: Database, lookup: SlackLookup, text: str, locations: list[str] | None = None
) -> None:
    """Message the global handlers and those dedicated to the reward's locations; if none
    can be reached, every admin. One failed lookup or DM doesn't stop the others."""
    handlers = []
    for user_id in db.handlers_for(locations or []):
        try:
            if _reachable(await lookup.user(user_id)):
                handlers.append(user_id)
        except SlackApiError:
            log.exception("Could not look up handler %s", user_id)
    try:
        recipients = handlers or await lookup.admin_ids()
    except SlackApiError:
        log.exception("Could not list who to message")
        return
    if not handlers:
        log.warning(
            "No reachable handler for %s: messaging all admins", locations or "any location"
        )
    log.info("Notifying %d recipient(s): %s", len(recipients), recipients)
    for user_id in recipients:
        try:
            await client.chat_postMessage(channel=user_id, text=text)
        except SlackApiError:
            log.exception("Could not message %s", user_id)


def _reachable(user: dict) -> bool:
    return not (user.get("is_bot") or user.get("deleted"))


REMIND_AFTER = timedelta(days=3)
MAX_REMINDER_LINES = 15


def reminder_text(redemptions: list[Redemption], link: str) -> str:
    lines = ["⏰ *Redemptions still waiting after 3 days*"]
    for r in redemptions[:MAX_REMINDER_LINES]:
        lines.append(
            f"• *#{r.id}* <@{r.user_id}>: *{item_text(r.reward_name, r.variant_name)}*, "
            f"asked {_slack_date(r.created_at)}"
        )
    if len(redemptions) > MAX_REMINDER_LINES:
        lines.append(f"…and {len(redemptions) - MAX_REMINDER_LINES} more")
    lines.append(f"Complete or refund them from the *Redemptions* page in <{link}|HiTaco>.")
    return "\n".join(lines)


async def remind_stale(client, db: Database, lookup: SlackLookup, link: str, now: float) -> int:
    """Remind each reward's handlers, once, about redemptions pending for 3 days or more.
    Redemptions for rewards with the same handlers share one message. Returns how many
    redemptions were reminded about."""
    cutoff = datetime.fromtimestamp(now, UTC) - REMIND_AFTER
    stale = db.stale_pending(cutoff.strftime("%Y-%m-%d %H:%M:%S"))
    log.debug("Reminder check: %d stale redemption(s)", len(stale))
    groups: dict[tuple[str, ...], list[Redemption]] = {}
    for r in stale:
        where = tuple(sorted(loc.casefold() for loc in db.redemption_locations(r.id)))
        groups.setdefault(where, []).append(r)
    for group in groups.values():
        log.info("Reminding handlers about redemptions %s", [r.id for r in group])
        locations = db.redemption_locations(group[0].id)
        await notify_handlers(client, db, lookup, reminder_text(group, link), locations)
        db.mark_reminded([r.id for r in group])
    return len(stale)
