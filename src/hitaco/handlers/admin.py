"""Reward management: add, edit, hide, remove."""

import logging

from slack_sdk.errors import SlackApiError

from .. import forms
from ..db import Database, DuplicateRewardName
from ..slack_lookup import SlackLookup
from ..ui import HomeState, notice_modal, reward_modal
from .home import publish_home, state_of

log = logging.getLogger(__name__)


def register(app, db: Database, lookup: SlackLookup) -> None:
    async def require_admin(client, user_id: str) -> bool:
        """Re-check on every action: a published home view can be stale."""
        if await lookup.is_admin(user_id):
            return True
        log.warning("Non-admin %s tried an admin action", user_id)
        await publish_home(client, db, lookup, user_id, HomeState())
        return False

    @app.action("reward_add")
    async def on_add(ack, body, client):
        await ack()
        if await require_admin(client, body["user"]["id"]):
            draft = forms.RewardDraft(home_state=state_of(body).dump())
            await client.views_open(trigger_id=body["trigger_id"], view=reward_modal(draft))

    @app.action("reward_edit")
    async def on_edit(ack, body, action, client):
        await ack()
        user_id = body["user"]["id"]
        if not await require_admin(client, user_id):
            return
        reward = db.get_reward(int(action["value"]))
        if reward is None:
            log.info("%s tried to edit reward %s, which no longer exists", user_id, action["value"])
            await publish_home(client, db, lookup, user_id, state_of(body))
            return
        log.debug("%s editing reward %s", user_id, reward.id)
        draft = forms.RewardDraft.from_reward(reward, state_of(body).dump())
        await client.views_open(trigger_id=body["trigger_id"], view=reward_modal(draft))

    async def redraw(client, body: dict, draft: forms.RewardDraft) -> None:
        try:
            await client.views_update(
                view_id=body["view"]["id"], hash=body["view"]["hash"], view=reward_modal(draft)
            )
        except SlackApiError:
            # Usually a double click: the form had already changed.
            log.warning("Could not update the reward form", exc_info=True)

    @app.action("location_select")
    async def on_locations_changed(ack, body, client):
        """A details field appears for each location picked (the handler form shares this
        selector but doesn't dispatch)."""
        await ack()
        if body["view"]["callback_id"] == "reward_submit":
            await redraw(client, body, forms.RewardDraft.from_view(body["view"]))

    @app.action("variant_add")
    async def on_variant_add(ack, body, client):
        await ack()
        draft = forms.RewardDraft.from_view(body["view"])
        log.debug("Added a variety row to the reward form")
        draft.add_row()
        await redraw(client, body, draft)

    @app.action("variant_remove")
    async def on_variant_remove(ack, body, action, client):
        await ack()
        draft = forms.RewardDraft.from_view(body["view"])
        log.debug("Removed variety row %s from the reward form", action["value"])
        draft.remove_row(int(action["value"]))
        await redraw(client, body, draft)

    def reward_change(change):
        async def handler(ack, body, action, client):
            await ack()
            user_id = body["user"]["id"]
            if await require_admin(client, user_id):
                log.info(
                    "%s: %s on reward %s", user_id, action.get("action_id", "?"), action["value"]
                )
                change(int(action["value"]), user_id)
                await publish_home(client, db, lookup, user_id, state_of(body))

        return handler

    app.action("reward_toggle")(reward_change(db.toggle_reward_hidden))
    app.action("reward_remove")(reward_change(db.remove_reward))

    @app.view("reward_submit")
    async def on_save(ack, body, view, client):
        user_id = body["user"]["id"]
        draft = forms.RewardDraft.from_view(view)

        variants, errors = forms.validate_variants(draft.rows)
        if not draft.name:
            errors["name"] = "Name is required."
        locations: list[tuple[str, str]] = []
        details = ""
        try:
            locations = forms.parse_locations(draft.locations, draft.location_notes)
            details = "" if locations else forms.parse_general_details(draft.location_details)
        except forms.LocationError as error:
            errors[error.block] = str(error)
        if errors:
            log.debug("Reward form from %s has errors in: %s", user_id, sorted(errors))
            await ack(response_action="errors", errors=errors)
            return

        if not await lookup.is_admin(user_id):
            log.warning("Non-admin %s tried to save a reward", user_id)
            await ack(response_action="update", view=notice_modal("Not allowed", "Admins only."))
            return
        try:
            db.save_reward(
                reward_id=draft.reward_id,
                name=draft.name,
                description=draft.description,
                locations=locations,
                location_details=details,
                variants=variants,
                admin_id=user_id,
            )
        except DuplicateRewardName:
            log.info("Reward name already in use (by %s)", user_id)
            await ack(
                response_action="errors",
                errors={"name": "Another reward already uses this name."},
            )
            return
        except LookupError:
            log.info("Reward %s was removed before %s saved it", draft.reward_id, user_id)
            await ack(
                response_action="update",
                view=notice_modal("Not saved", "That reward was removed by someone else."),
            )
            return
        await ack()
        await publish_home(client, db, lookup, user_id, HomeState.load(draft.home_state))
