import asyncio

from slack_sdk.errors import SlackApiError

from hitaco.handlers.notifications import notify_handlers
from hitaco.slack_lookup import SlackLookup


class Client:
    def __init__(self):
        self.sent = []

    async def chat_postMessage(self, channel, text):
        if channel == "UBADDM":
            raise SlackApiError("cannot_dm_bot", {})
        self.sent.append(channel)


class Lookup(SlackLookup):  # a stand-in: no Slack client or database
    def __init__(self) -> None:
        pass

    async def user(self, user_id):
        if user_id == "UGONE":
            raise SlackApiError("user_not_found", {})
        return {"is_bot": user_id == "UBOT", "deleted": user_id == "UDEL"}

    async def admin_ids(self):
        return ["UADMIN"]


def run(db, handlers):
    for user_id in handlers:
        db.add_handler(user_id, "UADMIN")
    client = Client()
    asyncio.run(notify_handlers(client, db, Lookup(), "hi"))
    return client.sent


def test_one_bad_handler_does_not_stop_the_others(db):
    assert run(db, ["UGONE", "UBADDM", "UOK"]) == ["UOK"]


def test_falls_back_to_admins_without_reachable_handlers(db):
    assert run(db, []) == ["UADMIN"]
    assert run(db, ["UBOT", "UDEL"]) == ["UADMIN"]


def test_completion_dm_goes_to_the_redeemer(db):
    from test_db import MORNING, make_reward

    from hitaco.handlers.notifications import completed_text, notify_completed

    reward = make_reward(db, name="Subway voucher", locations=[("Dunedin", "Main")])
    db.give("UG", {"UA": 5}, MORNING)
    redemption, _ = db.redeem("UA", reward.variants[0].id, reward.variants[0].cost, "", "k1")
    db.set_status(redemption.id, "complete", "UADMIN")

    class Recording(Client):
        async def chat_postMessage(self, channel, text):
            self.sent.append((channel, text))

    client = Recording()
    assert asyncio.run(notify_completed(client, db, redemption.id, "UADMIN"))
    [(channel, text)] = client.sent
    assert channel == "UA"
    assert "Subway voucher" in text and "<@UADMIN>" in text and "Dunedin" in text
    assert "📍" not in completed_text(redemption, "UADMIN", [])


def test_completion_dm_failure_is_swallowed(db):
    from test_db import MORNING, make_reward

    from hitaco.handlers.notifications import notify_completed

    reward = make_reward(db, locations=[])
    db.give("UG", {"UBADDM": 5}, MORNING)
    redemption, _ = db.redeem("UBADDM", reward.variants[0].id, reward.variants[0].cost, "", "k1")
    assert asyncio.run(notify_completed(Client(), db, redemption.id, "UADMIN")) is False
    assert asyncio.run(notify_completed(Client(), db, 9999, "UADMIN")) is False
