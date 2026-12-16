"""Admins giving tacos directly to someone."""

import logging

from slack_sdk.errors import SlackApiError

from .. import forms
from ..db import Database
from ..slack_lookup import SlackLookup
from ..ui import HomeState, bonus_modal, escape, notice_modal
from .giving import YEAR_END_NOTE, home_link
from .home import publish_home, state_of

log = logging.getLogger(__name__)


def bonus_text(admin_id: str, quantity: int, reason: str, link: str, first: bool) -> str:
    plural = "taco" if quantity == 1 else "tacos"
    lines = [f"🌮 <@{admin_id}> gave you {quantity} bonus {plural}!"]
    if reason:
        lines.append(f"Reason: {escape(reason)}")
    intro = "That's your first taco. " if first else ""
    lines.append(f"{intro}<{link}|Open the HiTaco home page> to see the rewards and redeem them.")
    if first:
        lines += ["", YEAR_END_NOTE]
    return "\n".join(lines)


def register(app, db: Database, lookup: SlackLookup) -> None:
    @app.action("bonus_open")
    async def on_open(ack, body, client):
        await ack()
        user_id = body["user"]["id"]
        if not await lookup.is_admin(user_id):
            log.warning("Non-admin %s tried to open the bonus form", user_id)
            await publish_home(client, db, lookup, user_id, HomeState())
            return
        await client.views_open(
            trigger_id=body["trigger_id"], view=bonus_modal(state_of(body).dump())
        )

    @app.view("bonus_submit")
    async def on_submit(ack, body, view, client):
        admin_id = body["user"]["id"]
        values = view["state"]["values"]
        recipient = values["recipient"]["value"]["selected_user"]
        reason = (values["reason"]["value"].get("value") or "").strip()

        if not await lookup.is_admin(admin_id):
            log.warning("Non-admin %s tried to give bonus tacos", admin_id)
            await ack(response_action="update", view=notice_modal("Not allowed", "Admins only."))
            return

        errors: dict[str, str] = {}
        quantity = 0
        try:
            quantity = forms.parse_bonus(values["quantity"]["value"].get("value") or "")
        except ValueError as error:
            errors["quantity"] = str(error)
        if recipient == admin_id:
            errors["recipient"] = "You can't give bonus tacos to yourself."
        else:
            user = await lookup.user(recipient)
            if (
                recipient == "USLACKBOT"
                or user.get("is_bot")
                or user.get("deleted")
                or not db.is_active(recipient)
            ):
                errors["recipient"] = "Pick an active person, not a bot or an ex-member."
        if errors:
            log.debug("Bonus form from %s has errors in: %s", admin_id, sorted(errors))
            await ack(response_action="errors", errors=errors)
            return

        created, first = db.give_bonus(admin_id, recipient, quantity, reason, key=view["id"])
        await ack(
            response_action="update",
            view=notice_modal("Bonus sent 🌮", f"<@{recipient}> received {quantity}."),
        )
        if not created:
            log.debug("Bonus form %s was submitted twice", view["id"])
            return

        link = home_link(body["team"]["id"], body["api_app_id"])
        try:
            await client.chat_postMessage(
                channel=recipient,
                text=bonus_text(admin_id, quantity, reason, link, first),
            )
        except SlackApiError:
            log.exception("Bonus message to %s failed", recipient)
            if first:
                db.release_welcome(recipient)
        # Show the new balances straight away.
        # The admin stays on the screen they were on (usually Users).
        await publish_home(client, db, lookup, recipient, HomeState())
        await publish_home(
            client, db, lookup, admin_id, HomeState.load(view.get("private_metadata"))
        )
