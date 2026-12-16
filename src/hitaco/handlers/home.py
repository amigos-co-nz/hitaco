import logging
import time
from dataclasses import replace

from ..db import Database
from ..debounce import Debouncer
from ..people import filter_labels
from ..slack_lookup import SlackLookup, display_name
from ..ui import (
    ALL_ACTIONS,
    ALL_LOCATIONS,
    EVERYONE,
    MAX_SEARCH,
    HomeState,
    audit_home,
    leaderboard_home,
    manage_home,
    redemptions_home,
    rewards_home,
    users_home,
)

log = logging.getLogger(__name__)

ADMIN_SCREENS = {"manage", "redemptions", "audit", "users"}

# How long typing must pause before the search runs.
SEARCH_IDLE_SECONDS = 0.8
_typing = Debouncer()


async def publish_home(
    client, db: Database, lookup: SlackLookup, user_id: str, state: HomeState
) -> None:
    """Render a screen. Admin screens silently fall back for non-admins."""
    # A newer screen replaces any search still waiting, so it can't pull the user back.
    _typing.cancel(user_id)
    is_admin = await lookup.is_admin(user_id)
    log.debug("Publishing %s (page %d) to %s", state.screen, state.page, user_id)
    if state.screen in ADMIN_SCREENS and not is_admin:
        log.warning("%s asked for admin screen %s without being an admin", user_id, state.screen)
    if is_admin and state.screen == "manage":
        view = manage_home(db, state)
    elif is_admin and state.screen == "redemptions":
        names = {u: display_name(m, u) for u, m in (await lookup.directory()).items()}
        view = redemptions_home(db, state, names)
    elif is_admin and state.screen == "audit":
        view = audit_home(db, state, await filter_labels(db, lookup))
    elif is_admin and state.screen == "users":
        names = {u: display_name(m, u) for u, m in (await lookup.directory()).items()}
        admins = set(await lookup.workspace_admin_ids())
        view = users_home(db, state, names, admins)
    elif state.screen == "leaderboard":
        view = leaderboard_home(db, user_id, state, time.time())
    else:
        limit = await lookup.daily_limit(user_id)
        now = time.time()
        view = rewards_home(db, user_id, state, is_admin, now, limit)
    await client.views_publish(user_id=user_id, view=view)


def state_of(body: dict) -> HomeState:
    return HomeState.load(body.get("view", {}).get("private_metadata"))


def register(app, db: Database, lookup: SlackLookup) -> None:
    @app.event("app_home_opened")
    async def on_home_opened(event, client):
        if event.get("tab") != "home":
            log.debug("%s opened the %s tab", event.get("user"), event.get("tab"))
            return
        log.info("%s opened the home tab", event.get("user"))
        state = HomeState.load(event.get("view", {}).get("private_metadata"))
        # Coming back: stay on the same screen and filters, but with an empty search box.
        state = replace(state, search="", search_nonce=time.time_ns(), page=0)
        await publish_home(client, db, lookup, event["user"], state)

    def navigation(screen: str):
        async def handler(ack, body, client):
            await ack()
            log.debug("%s navigated to %s", body["user"]["id"], screen)
            state = HomeState(screen)
            await publish_home(client, db, lookup, body["user"]["id"], state)

        return handler

    app.action("nav_rewards")(navigation("rewards"))
    app.action("nav_manage")(navigation("manage"))
    app.action("nav_redemptions")(navigation("redemptions"))

    app.action("nav_audit")(navigation("audit"))
    app.action("nav_users")(navigation("users"))
    app.action("nav_leaderboard")(navigation("leaderboard"))

    async def refilter(body: dict, client, **changes) -> None:
        """Change some filters, keep the rest, and go back to the first page."""
        state = replace(state_of(body), page=0, **changes)
        await publish_home(client, db, lookup, body["user"]["id"], state)

    def dropdown(field: str, everything: str | None = None):
        async def handler(ack, body, action, client):
            await ack()
            value = action["selected_option"]["value"]
            log.debug("%s set %s to %s", body["user"]["id"], field, value)
            await refilter(body, client, **{field: None if value == everything else value})

        return handler

    app.action("audit_filter")(dropdown("audit_action", ALL_ACTIONS))
    app.action("audit_user")(dropdown("audit_user", EVERYONE))
    app.action("users_sort")(dropdown("users_sort"))
    app.action("manage_status")(dropdown("manage_status"))
    app.action("manage_location")(dropdown("manage_location", ALL_LOCATIONS))
    app.action("home_board")(dropdown("home_board"))
    app.action("home_period")(dropdown("home_period"))
    app.action("full_board")(dropdown("lb_board"))
    app.action("full_period")(dropdown("lb_period"))

    @app.action("manage_clear")
    async def on_manage_clear(ack, body, client):
        await ack()
        await refilter(body, client, manage_status="all", manage_location=None)

    async def on_search(ack, body, action, client):
        await ack()
        if not await _typing.wait(body["user"]["id"], SEARCH_IDLE_SECONDS):
            return
        query = (action.get("value") or "").strip()[:MAX_SEARCH]
        log.debug(
            "%s searched %s (%d characters)",
            body["user"]["id"],
            action.get("action_id", "?"),
            len(query),
        )
        if query != state_of(body).search:
            await refilter(body, client, search=query)

    async def on_clear_search(ack, body, client):
        await ack()
        log.debug("%s cleared a search", body["user"]["id"])
        await refilter(body, client, search="", search_nonce=time.time_ns())

    for screen in ("rewards", "manage", "users", "redemptions"):
        app.action(f"search_{screen}")(on_search)
        app.action(f"clear_search_{screen}")(on_clear_search)

    async def on_page(ack, body, action, client):
        await ack()
        state = replace(state_of(body), page=int(action["value"]))
        log.debug("%s went to page %d", body["user"]["id"], state.page)
        await publish_home(client, db, lookup, body["user"]["id"], state)

    app.action("page_prev")(on_page)
    app.action("page_next")(on_page)

    @app.action("location_filter")
    async def on_location(ack, body, action, client):
        await ack()
        value = action["selected_option"]["value"]
        user_id = body["user"]["id"]
        db.set_location_preference(user_id, None if value == ALL_LOCATIONS else value)
        await refilter(body, client)
