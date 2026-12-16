import asyncio
from datetime import UTC, datetime, timedelta
from typing import cast

from test_db import MORNING, make_reward

from hitaco.db import Redemption
from hitaco.handlers.notifications import remind_stale, reminder_text
from hitaco.slack_lookup import SlackLookup

NOW = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)


class Client:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    async def chat_postMessage(self, channel, text):
        self.sent.append((channel, text))


class Lookup(SlackLookup):  # a stand-in: no Slack client or database
    def __init__(self) -> None:
        pass

    async def user(self, user_id):
        return {}

    async def admin_ids(self):
        return ["UADMIN"]


def redeem_at(db, reward, user, key, age_days):
    redemption, _ = db.redeem(user, reward.variants[0].id, reward.variants[0].cost, "", key)
    created = (NOW - timedelta(days=age_days)).strftime("%Y-%m-%d %H:%M:%S")
    db.conn.execute("UPDATE redemptions SET created_at = ? WHERE id = ?", (created, redemption.id))
    return redemption


def run(db):
    client = Client()
    count = asyncio.run(
        remind_stale(client, db, Lookup(), "https://example.com/home", NOW.timestamp())
    )
    return count, client.sent


def fund(db, *users):
    for i, user in enumerate(users):
        db.give(f"UG{i}", {user: 5}, f"{float(MORNING) + i:.6f}")


def test_only_redemptions_older_than_three_days_are_reminded(db):
    reward = make_reward(db, locations=[])
    fund(db, "UA", "UB")
    old = redeem_at(db, reward, "UA", "k1", 3.5)
    redeem_at(db, reward, "UB", "k2", 2.5)
    count, sent = run(db)
    assert count == 1
    assert [channel for channel, _ in sent] == ["UADMIN"]  # no handlers: admins
    assert f"#{old.id}" in sent[0][1] and "https://example.com/home" in sent[0][1]


def test_each_redemption_is_reminded_once(db):
    reward = make_reward(db, locations=[])
    fund(db, "UA")
    redeem_at(db, reward, "UA", "k1", 5)
    assert run(db)[0] == 1
    assert run(db) == (0, [])


def test_completed_and_refunded_are_not_reminded(db):
    reward = make_reward(db, locations=[])
    fund(db, "UA", "UB")
    done = redeem_at(db, reward, "UA", "k1", 5)
    refunded = redeem_at(db, reward, "UB", "k2", 5)
    db.set_status(done.id, "complete", "UADMIN")
    db.refund(refunded.id, "UADMIN", "sold out", False)
    assert run(db) == (0, [])


def test_reminders_go_to_the_rewards_own_handlers(db):
    wanaka = make_reward(db, name="Wanaka lunch", locations=["Wanaka"])
    dunedin = make_reward(db, name="Dunedin lunch", locations=["Dunedin"])
    fund(db, "UA", "UB")
    redeem_at(db, wanaka, "UA", "k1", 4)
    redeem_at(db, dunedin, "UB", "k2", 4)
    db.set_handler("UW", ["Wanaka"], "UADMIN")
    db.set_handler("UD", ["Dunedin"], "UADMIN")
    db.add_handler("UALL", "UADMIN")  # global: hears about everything
    count, sent = run(db)
    assert count == 2
    assert sorted(channel for channel, _ in sent) == ["UALL", "UALL", "UD", "UW"]
    assert all("Dunedin lunch" not in t for c, t in sent if c == "UW")
    assert all("Wanaka lunch" not in t for c, t in sent if c == "UD")
    assert sum("Wanaka lunch" in t for _, t in sent) == 2  # UW and UALL
    assert sum("Dunedin lunch" in t for _, t in sent) == 2  # UD and UALL


def test_same_handlers_share_one_message(db):
    reward = make_reward(db, locations=[])
    fund(db, "UA", "UB")
    redeem_at(db, reward, "UA", "k1", 4)
    redeem_at(db, reward, "UB", "k2", 6)
    count, sent = run(db)
    assert count == 2 and len(sent) == 1
    assert sent[0][1].count("•") == 2


def test_long_reminders_are_capped():
    class R:
        def __init__(self, i):
            self.id, self.user_id = i, "UA"
            self.reward_name, self.variant_name = "Subway", ""
            self.created_at = "2026-06-01 00:00:00"

    text = reminder_text(
        cast(list[Redemption], [R(i) for i in range(40)]), "https://example.com/home"
    )
    assert text.count("•") == 15 and "and 25 more" in text
