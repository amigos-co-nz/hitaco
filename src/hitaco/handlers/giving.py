import logging

from slack_sdk.errors import SlackApiError

from ..config import TACO_CHANNEL
from ..db import Database
from ..parser import parse_gifts
from ..slack_lookup import SlackLookup
from ..tacotime import next_reset

log = logging.getLogger(__name__)

# Edits and deletions arrive with other subtypes and are deliberately ignored.
ALLOWED_SUBTYPES = {None, "thread_broadcast", "file_share"}


async def eligible_recipients(
    gifts: dict[str, int], giver: str, db: Database, lookup: SlackLookup
) -> dict[str, int]:
    """Drop self-gifts, bots and deactivated users."""
    result = {}
    for user_id, quantity in gifts.items():
        if user_id in (giver, "USLACKBOT") or not db.is_active(user_id):
            continue
        user = await lookup.user(user_id)
        if not (user.get("is_bot") or user.get("deleted")):
            result[user_id] = quantity
    return result


def home_link(team_id: str, app_id: str) -> str:
    """Link to the app's Home tab. An https link rather than `slack://`, which only works in the
    desktop and mobile apps and fails to load when Slack is open in a browser."""
    return f"https://slack.com/app_redirect?app={app_id}&team={team_id}&tab=home"


YEAR_END_NOTE = (
    "At the end of every year, the person who has given the most tacos and the person "
    "who has received the most tacos are rewarded. 🏆"
)


def welcome_text(team_id: str, app_id: str, giver: str) -> str:
    link = home_link(team_id, app_id)
    return (
        f"🌮 You just received your first taco, from <@{giver}>!\n"
        f"<{link}|Open the HiTaco home page> to see the rewards and redeem them.\n\n"
        f"{YEAR_END_NOTE}"
    )


async def handle_message(
    client, db: Database, lookup: SlackLookup, event: dict, team_id: str, app_id: str, live: bool
) -> None:
    """Record the gifts in one #tacos message. `live` is False when replaying history after
    downtime: then nobody is told about it (the moment has passed), but first-taco
    welcomes are still sent."""
    giver = event.get("user")
    if event.get("subtype") not in ALLOWED_SUBTYPES or not giver or event.get("bot_id"):
        log.debug("Ignoring message %s (subtype %s)", event.get("ts"), event.get("subtype"))
        return
    gifts = parse_gifts(event.get("text", ""))
    if not gifts:
        log.debug("Message %s from %s has no gifts", event.get("ts"), giver)
        return
    giver_info = await lookup.user(giver)
    if giver_info.get("is_bot"):
        log.debug("Ignoring gift message %s from bot %s", event.get("ts"), giver)
        return
    # They are clearly active if they're posting.
    db.set_user_active(giver, True)

    async def tell_giver(text: str) -> None:
        if live:
            await client.chat_postEphemeral(
                channel=event["channel"],
                user=giver,
                text=text,
                thread_ts=event.get("thread_ts"),
            )

    requested = len(gifts)
    gifts = await eligible_recipients(gifts, giver, db, lookup)
    if len(gifts) < requested:
        log.info(
            "Message %s from %s: %d of %d recipient(s) skipped (self, bots, ex-members)",
            event["ts"],
            giver,
            requested - len(gifts),
            requested,
        )
    if not gifts:
        return

    limit = await lookup.daily_limit(giver)
    result = db.give(giver, gifts, event["ts"], limit)
    if result.status == "duplicate":
        log.debug("Message %s already counted", event["ts"])
        return
    if result.status == "over_limit":
        reset = next_reset(float(event["ts"]))
        await tell_giver(
            f"No tacos sent. That message needs {sum(gifts.values())} but you have "
            f"{result.remaining} of {limit} left. They reset "
            f"<!date^{reset}^{{date_short_pretty}} at {{time}}|at 6am NZ time>."
        )
        return

    for recipient in result.first_timers:
        try:
            await client.chat_postMessage(
                channel=recipient, text=welcome_text(team_id, app_id, giver)
            )
        except SlackApiError:
            log.exception("Welcome DM to %s failed", recipient)
            db.release_welcome(recipient)


def register(app, db: Database, lookup: SlackLookup) -> None:
    @app.event("message")
    async def on_message(event, body, client):
        if event.get("channel") != await lookup.channel_id(TACO_CHANNEL):
            log.debug("Ignoring message in another channel (%s)", event.get("channel"))
            return
        log.debug("Handling #%s message %s", TACO_CHANNEL, event.get("ts"))
        await handle_message(
            client, db, lookup, event, body["team_id"], body["api_app_id"], live=True
        )
        if event.get("ts"):
            db.mark_seen(event["ts"])
