"""Managing admins and redemption handlers from the Users screen."""

import json
import logging
import time
from dataclasses import replace

from slack_sdk.errors import SlackApiError

from .. import forms
from ..db import Database
from ..slack_lookup import SlackLookup
from ..ui import HomeState, handler_modal, location_option, notice_modal, user_edit_modal
from .giving import home_link
from .home import publish_home, state_of
from .notifications import new_admin_text

log = logging.getLogger(__name__)


def cleared(meta: dict) -> HomeState:
    """The admin's screen again, with the user selector empty (a new nonce resets it)."""
    return replace(HomeState.load(meta.get("state")), search_nonce=time.time_ns())


def register(app, db: Database, lookup: SlackLookup) -> None:
    async def refresh(client, body: dict, user_id: str) -> None:
        # A new search_nonce empties the user selectors.
        state = replace(state_of(body), search_nonce=time.time_ns())
        await publish_home(client, db, lookup, user_id, state)

    async def eligible(user_id: str) -> bool:
        user = await lookup.user(user_id)
        return not (user.get("is_bot") or user.get("deleted") or user_id == "USLACKBOT")

    def adding():
        async def handler(ack, body, action, client):
            await ack()
            actor, target = body["user"]["id"], action["selected_user"]
            if not await lookup.is_admin(actor):
                log.warning("Non-admin %s tried to add admin %s", actor, target)
                await publish_home(client, db, lookup, actor, HomeState())
                return
            try:
                if not await eligible(target):
                    log.info("%s tried to make ineligible %s an admin", actor, target)
                elif not await lookup.is_admin(target) and db.add_admin(target, actor):
                    log.info("%s is now an admin (added by %s)", target, actor)
                    link = home_link(body.get("team", {}).get("id", ""), body["api_app_id"])
                    await client.chat_postMessage(channel=target, text=new_admin_text(link))
            except SlackApiError:
                log.exception("Could not finish adding %s as an admin", target)
            await refresh(client, body, actor)

        return handler

    def removing(kind: str):
        async def handler(ack, body, action, client):
            await ack()
            actor = body["user"]["id"]
            target = action.get("value") or action["selected_option"]["value"]
            if not await lookup.is_admin(actor):
                log.warning("Non-admin %s tried to remove %s %s", actor, kind, target)
                await publish_home(client, db, lookup, actor, HomeState())
                return
            if kind == "handler":
                log.info(
                    "%s removes handler %s: %s", actor, target, db.remove_handler(target, actor)
                )
            elif not await lookup.is_workspace_admin(target):
                log.info("%s removes admin %s: %s", actor, target, db.remove_admin(target, actor))
            else:
                log.info("%s can't remove workspace admin %s", actor, target)
            await refresh(client, body, actor)

        return handler

    app.action("admin_add")(adding())
    for kind in ("admin", "handler"):
        app.action(f"{kind}_remove")(removing(kind))

    @app.action("handler_add_open")
    async def on_handler_add_open(ack, body, client):
        await ack()
        actor = body["user"]["id"]
        if not await lookup.is_admin(actor):
            log.warning("Non-admin %s tried to open the handler form", actor)
            await publish_home(client, db, lookup, actor, HomeState())
            return
        view = handler_modal(state_of(body).dump())
        await client.views_open(trigger_id=body["trigger_id"], view=view)

    @app.options("location_select")
    async def on_location_options(ack, body):
        """Live search for the locations selector; offers the typed text as a new location."""
        query = (body.get("value") or "").strip()
        log.debug("Location search (%d characters)", len(query))
        known = db.all_locations()
        options = [location_option(x) for x in known if query.casefold() in x.casefold()][:99]
        if query and query.casefold() not in {x.casefold() for x in known}:
            options.insert(0, location_option(query, new=True))
        await ack(options=[o.to_dict() for o in options])

    @app.action("handler_person")
    async def on_handler_person(ack, body, client):
        """Choosing a person who is already a handler loads their locations."""
        await ack()
        action = body["actions"][0]
        if not action.get("selected_user"):
            return
        target, view = action["selected_user"], body["view"]
        picked = view["state"]["values"].get("locations", {}).get("location_select", {})
        current = [o["value"] for o in picked.get("selected_options") or []]
        saved = db.handlers().get(target)
        log.debug("Handler form: picked %s (existing handler: %s)", target, saved is not None)
        meta = json.loads(view["private_metadata"])
        await client.views_update(
            view_id=view["id"],
            view=handler_modal(meta["state"], target, current if saved is None else saved),
        )

    @app.view("handler_add_submit")
    async def on_handler_add_submit(ack, body, view, client):
        actor = body["user"]["id"]
        meta = json.loads(view["private_metadata"])
        values = view["state"]["values"]
        if not await lookup.is_admin(actor):
            log.warning("Non-admin %s tried to save a handler", actor)
            await ack(response_action="update", view=notice_modal("Not allowed", "Admins only."))
            return
        target = values["person"]["handler_person"].get("selected_user")
        try:
            if not target or not await eligible(target):
                log.info("Handler form from %s: %s is not eligible", actor, target)
                await ack(
                    response_action="errors",
                    errors={"person": "Pick a person, not a bot or an ex-member."},
                )
                return
        except SlackApiError:
            log.exception("Could not look up %s for the handler form", target)
            await ack(response_action="errors", errors={"person": "Couldn't look them up."})
            return
        chosen = values["locations"]["location_select"].get("selected_options") or []
        names = [o["value"].strip() for o in chosen if o["value"].strip()]
        result = db.set_handler(target, names, actor)
        log.info(
            "%s set handler %s: %s (%d location(s))",
            actor,
            target,
            result or "unchanged",
            len(names),
        )
        where = ", ".join(sorted(set(names), key=str.casefold)) or "all locations"
        summary = {
            "added": f"<@{target}> is now a handler for {where}.",
            "updated": f"<@{target}> now handles {where}.",
            None: "Nothing changed.",
        }[result]
        await ack(response_action="update", view=notice_modal("Saved ✅", summary))
        await publish_home(client, db, lookup, actor, HomeState.load(meta.get("state")))

    @app.action("user_edit")
    async def on_user_edit(ack, body, action, client):
        await ack()
        actor, target = body["user"]["id"], action["selected_user"]
        if not await lookup.is_admin(actor):
            log.warning("Non-admin %s tried to edit user %s", actor, target)
            await publish_home(client, db, lookup, actor, HomeState())
            return
        if not await eligible(target):
            log.info("%s tried to edit ineligible user %s", actor, target)
            view = notice_modal("Pick a person", "Bots and ex-members can't be edited.")
        else:
            default = await lookup.daily_limit_default(target)
            view = user_edit_modal(
                target, db.balance(target), db.custom_limit(target), default, state_of(body).dump()
            )
        await client.views_open(trigger_id=body["trigger_id"], view=view)

    @app.view("user_edit_submit")
    async def on_user_edit_submit(ack, body, view, client):
        admin_id = body["user"]["id"]
        meta = json.loads(view["private_metadata"])
        target = meta["user"]
        values = view["state"]["values"]
        if not await lookup.is_admin(admin_id):
            log.warning("Non-admin %s tried to save user %s", admin_id, target)
            await ack(response_action="update", view=notice_modal("Not allowed", "Admins only."))
            return
        errors: dict[str, str] = {}
        limit: int | None = None
        balance: int | None = None
        try:
            limit = forms.parse_limit(values["limit"]["value"].get("value") or "")
        except ValueError as error:
            errors["limit"] = str(error)
        try:
            balance = forms.parse_balance(values["balance"]["value"].get("value") or "")
        except ValueError as error:
            errors["balance"] = str(error)
        if errors or balance is None:
            log.debug("User form from %s has errors in: %s", admin_id, sorted(errors))
            await ack(response_action="errors", errors=errors)
            return
        reason = (values["reason"]["value"].get("value") or "").strip()
        changed = db.update_user(
            admin_id, target, daily_limit=limit, balance=balance, reason=reason
        )
        summary = "Nothing changed."
        if changed:
            summary = f"Saved for <@{target}>."
        await ack(response_action="update", view=notice_modal("Saved ✅", summary))
        await publish_home(client, db, lookup, target, HomeState())
        await publish_home(client, db, lookup, admin_id, cleared(meta))

    @app.view_closed("user_edit_submit")
    async def on_user_edit_closed(ack, body, view, client):
        await ack()
        admin_id = body["user"]["id"]
        log.debug("%s closed the user form", admin_id)
        if await lookup.is_admin(admin_id):
            await publish_home(
                client, db, lookup, admin_id, cleared(json.loads(view["private_metadata"]))
            )
