"""Cached lookups of channels, admins and users."""

import logging
import time

from slack_sdk.errors import SlackApiError

from .config import ADMIN_DAILY_TACOS, DAILY_TACOS

log = logging.getLogger(__name__)

CHANNEL_TTL = 300
USER_TTL = 300


def _is_person(user: dict) -> bool:
    return not (user.get("is_bot") or user.get("deleted") or user.get("id") == "USLACKBOT")


def _is_workspace_admin(user: dict) -> bool:
    flags = ("is_admin", "is_owner", "is_primary_owner")
    return _is_person(user) and any(user.get(flag) for flag in flags)


def display_name(user: dict, fallback: str = "") -> str:
    profile = user.get("profile", {})
    return profile.get("display_name") or user.get("real_name") or user.get("name") or fallback


class SlackLookup:
    def __init__(self, client, db) -> None:
        self.client = client
        self.db = db
        self._directory: dict[str, dict] = {}
        self._directory_at = float("-inf")
        self._channels: dict[str, str] = {}
        self._channels_at = float("-inf")
        self._users: dict[str, tuple[float, dict]] = {}

    async def channel_id(self, name: str) -> str | None:
        """Only finds channels the bot has been invited to."""
        age = time.monotonic() - self._channels_at
        # A miss triggers an early refresh, but not more than every 10 seconds.
        if age > CHANNEL_TTL or (name not in self._channels and age > 10):
            log.debug("Refreshing the channel list")
            channels: dict[str, str] = {}
            pages = await self.client.users_conversations(
                types="public_channel,private_channel", exclude_archived=True, limit=200
            )
            async for page in pages:
                channels.update({c["name"]: c["id"] for c in page["channels"]})
            self._channels, self._channels_at = channels, time.monotonic()
        return self._channels.get(name)

    async def directory(self) -> dict[str, dict]:
        """Every active person in the workspace, by user ID."""
        if time.monotonic() - self._directory_at > USER_TTL:
            log.debug("Refreshing the user directory")
            people: dict[str, dict] = {}
            async for page in await self.client.users_list(limit=200):
                for member in page["members"]:
                    if not _is_person(member):
                        continue
                    people[member["id"]] = member
            self._directory, self._directory_at = people, time.monotonic()
            log.debug("User directory has %d people", len(people))
        return self._directory

    async def workspace_admin_ids(self) -> list[str]:
        """Workspace owners and admins. They can't be removed from the HiTaco admins."""
        return [u for u, member in (await self.directory()).items() if _is_workspace_admin(member)]

    async def is_workspace_admin(self, user_id: str) -> bool:
        try:
            return _is_workspace_admin(await self.user(user_id))
        except SlackApiError:
            log.exception("Could not look up %s", user_id)
            return False

    async def daily_limit_default(self, user_id: str) -> int:
        return ADMIN_DAILY_TACOS if await self.is_admin(user_id) else DAILY_TACOS

    async def daily_limit(self, user_id: str) -> int:
        """What an admin set, else the default: higher for admins."""
        custom = self.db.custom_limit(user_id)
        if custom is not None:
            return custom
        return await self.daily_limit_default(user_id)

    async def is_admin(self, user_id: str) -> bool:
        """Workspace owners and admins, plus anyone added in the app. Added admins are
        checked live, so removing one takes effect at once."""
        return bool(self.db.admin_roster().get(user_id)) or await self.is_workspace_admin(user_id)

    async def admin_ids(self) -> list[str]:
        """Every admin who is a person and still in the workspace."""
        admins = set(await self.workspace_admin_ids())
        for user_id, active in self.db.admin_roster().items():
            if not active:
                continue
            try:
                person = _is_person(await self.user(user_id))
            except SlackApiError:
                log.exception("Could not look up admin %s", user_id)
                person = True  # can't tell; better to message them than to skip them
            if person:
                admins.add(user_id)
        return sorted(admins)

    async def user(self, user_id: str) -> dict:
        cached = self._users.get(user_id)
        if cached and time.monotonic() - cached[0] < USER_TTL:
            return cached[1]
        log.debug("Looking up %s", user_id)
        user = (await self.client.users_info(user=user_id))["user"]
        self.remember(user)
        return user

    def remember(self, user: dict) -> None:
        self._users[user["id"]] = (time.monotonic(), user)
