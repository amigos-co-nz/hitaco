import asyncio

import pytest
from conftest import nz

from hitaco.yearly import announce_if_due, due_year

NEW_YEAR = nz(2027, 1, 1, 6, 0)


class FakeSlack:
    def __init__(self, fail=False):
        self.posts, self.fail = [], fail

    async def chat_postMessage(self, **kwargs):
        if self.fail:
            raise ConnectionError("slack is down")
        self.posts.append(kwargs)

    async def channel_id(self, name):
        return {"tacos": "CTACOS"}.get(name)


def give(db, giver, recipient, quantity, *when):
    assert db.give(giver, {recipient: quantity}, f"{nz(*when):.6f}").status == "ok"


def announce(db, slack, now):
    return asyncio.run(announce_if_due(slack, db, slack, now))


@pytest.mark.parametrize(
    ("when", "year"),
    [
        ((2026, 11, 30, 15, 0), None),
        ((2026, 12, 31, 23, 59), None),
        ((2027, 1, 1, 0, 0), None),  # midnight is still the old taco day
        ((2027, 1, 1, 5, 59), None),
        ((2027, 1, 1, 6, 0), 2026),
        ((2027, 1, 7, 15, 0), 2026),
        ((2027, 1, 8, 6, 0), None),
    ],
)
def test_due_only_after_the_new_year_rollover(when, year):
    assert due_year(nz(*when)) == year


def test_announces_winners_once_and_pings_them(db):
    give(db, "UALICE", "UBOB", 5, 2026, 3, 1, 15)
    give(db, "UALICE", "UBOB", 4, 2026, 3, 2, 15)
    give(db, "UCAROL", "UDAN", 2, 2027, 1, 1, 5)  # before the 1 Jan rollover still counts
    give(db, "UEVE", "UFAY", 5, 2025, 12, 31, 15)  # previous year doesn't
    give(db, "UEVE", "UFAY", 5, 2027, 1, 1, 6)  # next year doesn't
    db.give_bonus("UADMIN", "UDAN", 100, "", "k")  # bonuses don't
    slack = FakeSlack()

    assert announce(db, slack, NEW_YEAR)
    assert not announce(db, slack, NEW_YEAR + 60)
    [post] = slack.posts
    assert post["channel"] == "CTACOS"
    assert "Happy New Year" in post["text"]
    assert "*Top giver:* <@UALICE>, with 9 tacos given" in post["text"]
    assert "*Top receiver:* <@UBOB>, with 9 tacos received" in post["text"]


def test_ties_ping_everyone(db):
    give(db, "UA", "UB", 3, 2026, 5, 1, 15)
    give(db, "UC", "UD", 3, 2026, 5, 1, 16)
    slack = FakeSlack()
    announce(db, slack, NEW_YEAR)
    assert "*Top givers:* <@UA> and <@UC>, with 3 tacos given each" in slack.posts[0]["text"]


def test_failed_post_is_retried(db):
    give(db, "UA", "UB", 1, 2026, 5, 1, 15)
    with pytest.raises(ConnectionError):
        announce(db, FakeSlack(fail=True), NEW_YEAR)
    assert announce(db, FakeSlack(), NEW_YEAR + 60)


def test_silent_when_no_tacos_that_year(db):
    slack = FakeSlack()
    assert not announce(db, slack, NEW_YEAR)
    assert slack.posts == []
