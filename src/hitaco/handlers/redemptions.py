import json
import logging
import re

from slack_sdk.errors import SlackApiError

from ..db import Database, RedemptionError
from ..slack_lookup import SlackLookup
from ..ui import (
    HomeState,
    escape,
    item_text,
    notice_modal,
    redeem_modal,
    refund_modal,
)
from .giving import home_link
from .home import publish_home, state_of
from .notifications import notify_completed, notify_handlers, pending_text

log = logging.getLogger(__name__)


def register(app, db: Database, lookup: SlackLookup) -> None:
    @app.action(re.compile(r"^redeem:\d+$"))
    async def on_redeem_click(ack, body, action, client):
        await ack()
        user_id, variant_id = body["user"]["id"], int(action["value"])
        item = db.get_redeemable(variant_id)
        log.info("%s opened redeem form for variant %s", user_id, variant_id)
        if item is None:
            log.info("Variant %s is no longer available to %s", variant_id, user_id)
            view = notice_modal("Unavailable", "That reward is no longer available.")
        else:
            view = redeem_modal(item, variant_id, db.balance(user_id), state_of(body).dump())
        await client.views_open(trigger_id=body["trigger_id"], view=view)

    @app.view("redeem_submit")
    async def on_redeem_submit(ack, body, view, client):
        user_id = body["user"]["id"]
        meta = json.loads(view["private_metadata"])
        note = (view["state"]["values"]["note"]["value"].get("value") or "").strip()
        try:
            redemption, created = db.redeem(
                user_id, meta["variant_id"], meta["cost"], note, key=view["id"]
            )
        except RedemptionError as error:
            log.info("Redeem by %s failed: %s", user_id, error)
            await ack(response_action="update", view=notice_modal("Sorry", str(error)))
            return

        await ack(
            response_action="update",
            view=notice_modal(
                "Redeemed! 🎉",
                f"*{escape(redemption.reward_name)}* is pending. An admin will sort it out.",
            ),
        )
        log.debug("Redemption %s created=%s", redemption.id, created)
        if created:
            link = home_link(body["team"]["id"], body["api_app_id"])
            await notify_handlers(
                client,
                db,
                lookup,
                pending_text(redemption, link),
                db.redemption_locations(redemption.id),
            )
            await publish_home(client, db, lookup, user_id, HomeState.load(meta.get("state")))

    def status_change(status: str):
        """Buttons on the Redemptions screen."""

        async def handler(ack, body, action, client):
            await ack()
            user_id = body["user"]["id"]
            if not await lookup.is_admin(user_id):
                log.warning("Non-admin %s tried to set a redemption to %s", user_id, status)
                await publish_home(client, db, lookup, user_id, HomeState())
                return
            redemption_id = int(action["value"])
            if db.get_redemption(redemption_id) is not None:
                changed = db.set_status(redemption_id, status, user_id)
                log.info(
                    "Redemption #%d -> %s by %s (changed=%s)",
                    redemption_id,
                    status,
                    user_id,
                    changed,
                )
                if changed and status == "complete":
                    await notify_completed(client, db, redemption_id, user_id)
            else:
                log.warning("Redemption #%d not found for %s", redemption_id, user_id)
            # Refresh even if unchanged, in case this button was stale.
            await publish_home(client, db, lookup, user_id, state_of(body))

        return handler

    app.action("redemption_complete")(status_change("complete"))
    app.action("redemption_reopen")(status_change("pending"))

    @app.action("redemption_refund")
    async def on_refund_click(ack, body, action, client):
        await ack()
        user_id = body["user"]["id"]
        redemption = db.get_redemption(int(action["value"]))
        if not await lookup.is_admin(user_id) or redemption is None:
            log.warning("Refund click by %s refused (not admin or unknown redemption)", user_id)
            await publish_home(client, db, lookup, user_id, HomeState())
        elif redemption.status == "refunded":
            await publish_home(client, db, lookup, user_id, state_of(body))
        else:
            await client.views_open(
                trigger_id=body["trigger_id"], view=refund_modal(redemption, state_of(body))
            )

    @app.view("refund_submit")
    async def on_refund_submit(ack, body, view, client):
        admin_id = body["user"]["id"]
        meta = json.loads(view["private_metadata"])
        values = view["state"]["values"]
        reason = (values["reason"]["value"].get("value") or "").strip()
        hide = values["hide"]["value"]["selected_option"]["value"] == "yes"
        if not reason:
            log.debug("Refund by %s rejected: no reason", admin_id)
            await ack(response_action="errors", errors={"reason": "Please give a reason."})
            return
        if not await lookup.is_admin(admin_id):
            log.warning("Non-admin %s tried to refund redemption #%s", admin_id, meta["id"])
            await ack(response_action="update", view=notice_modal("Not allowed", "Admins only."))
            return
        if not db.refund(meta["id"], admin_id, reason, hide):
            log.info("Refund of #%s by %s: already refunded", meta["id"], admin_id)
            await ack(
                response_action="update",
                view=notice_modal("Already refunded", "Someone else got there first."),
            )
            return
        await ack()
        log.info("Redemption #%s refunded by %s (hide reward: %s)", meta["id"], admin_id, hide)

        redemption = db.get_redemption(meta["id"])
        if redemption is None:
            log.warning("Refunded redemption #%s vanished before the person was told", meta["id"])
        else:
            what = item_text(redemption.reward_name, redemption.variant_name)
            try:
                await client.chat_postMessage(
                    channel=redemption.user_id,
                    text=f"↩️ Your redemption of *{what}* "
                    f"was refunded by <@{admin_id}>. "
                    f"{redemption.cost} 🌮 are back in your balance.\n"
                    f"Reason: {escape(redemption.refund_reason or '')}",
                )
            except SlackApiError:
                log.exception("Could not tell %s about a refund", redemption.user_id)
        await publish_home(client, db, lookup, admin_id, HomeState.load(meta["state"]))
