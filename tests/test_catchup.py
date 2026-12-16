import asyncio

from test_db import AFTERNOON, MORNING

from hitaco.handlers.catchup import catch_up
from hitaco.slack_lookup import SlackLookup


class Lookup(SlackLookup):  # a stand-in: no Slack client or database
    def __init__(self) -> None:
        pass

    async def channel_id(self, name):
        return "CT"

    async def user(self, user_id):
        return {}

    async def daily_limit(self, user_id):
        return 5


class Client:
    def __init__(self, messages: list[dict], replies=()):
        self.messages, self.replies, self.dms, self.calls = messages, list(replies), [], 0

    async def conversations_history(self, channel, oldest, limit, cursor=None):
        self.calls += 1
        newest_first = sorted(self.messages, key=lambda m: -float(m["ts"]))
        if cursor is None:  # two pages, to exercise paging
            return {"messages": newest_first[:2], "response_metadata": {"next_cursor": "c"}}
        return {"messages": newest_first[2:]}

    async def conversations_replies(self, channel, ts, oldest, limit, cursor=None):
        return {"messages": self.replies}

    async def chat_postMessage(self, channel, text):
        self.dms.append(channel)

    async def chat_postEphemeral(self, **kwargs):
        raise AssertionError("replayed gifts must not tell anyone off")


def msg(ts, user, text, **extra):
    return {"ts": ts, "user": user, "text": text, **extra}


def run(db, client):
    return asyncio.run(catch_up(client, db, Lookup(), "T1", "A1"))


def test_first_run_replays_nothing_and_sets_the_marker(db):
    assert run(db, Client([msg(MORNING, "UG", "<@UA> :taco:")])) == 0
    assert db.last_seen_ts() is not None and db.balance("UA") == 0


def test_missed_gifts_are_recorded_in_order_once(db):
    db.mark_seen("100.000000")
    client = Client(
        [
            msg(f"{float(MORNING):.6f}", "UG", "<@UA> :taco::taco:"),
            msg(f"{float(MORNING) + 1:.6f}", "UG", "<@UB> :taco:"),
            msg(f"{float(MORNING) + 2:.6f}", "UG", "just chatting"),
            msg(f"{float(AFTERNOON):.6f}", "UB", "<@UA> :taco:"),
        ]
    )
    assert run(db, client) == 4
    assert (db.balance("UA"), db.balance("UB")) == (3, 1)
    assert client.dms.count("UA") == 1  # one welcome, not one per gift
    assert float(db.last_seen_ts()) == float(AFTERNOON)
    run(db, client)  # a second run changes nothing
    assert (db.balance("UA"), db.balance("UB")) == (3, 1)


def test_over_limit_replays_stay_over_limit_silently(db):
    db.mark_seen("100.000000")
    run(
        db,
        Client(
            [
                msg(f"{float(MORNING):.6f}", "UG", "<@UA> :taco:" * 1),
                msg(
                    f"{float(MORNING) + 1:.6f}", "UG", "<@UA> <@UB> <@UC> <@UD> <@UE> <@UF> :taco:"
                ),
            ]
        ),
    )
    assert db.balance("UA") == 1 and db.balance("UB") == 0


def test_thread_replies_are_included(db):
    db.mark_seen("100.000000")
    parent = msg(f"{float(MORNING):.6f}", "UG", "thread", reply_count=1)
    reply = msg(f"{float(MORNING) + 1:.6f}", "UG", "<@UA> :taco:", thread_ts=parent["ts"])
    assert run(db, Client([parent], [parent, reply])) == 2
    assert db.balance("UA") == 1


def test_marker_never_moves_backwards(db):
    db.mark_seen("200.000000")
    db.mark_seen("100.000000")
    assert db.last_seen_ts() == "200.000000"
