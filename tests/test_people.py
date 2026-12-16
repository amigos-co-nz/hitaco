import asyncio

from hitaco import audit
from hitaco.db import Database
from hitaco.handlers.notifications import notify_handlers
from hitaco.people import filter_labels
from hitaco.slack_lookup import SlackLookup


class Lookup(SlackLookup):  # a stand-in: no Slack client or database
    def __init__(self, admins=(), deleted=()):
        self.admins, self.deleted = list(admins), set(deleted)

    async def admin_ids(self):
        return [a for a in self.admins if a not in self.deleted]

    async def user(self, user_id):
        return {"name": user_id.lower(), "deleted": user_id in self.deleted}


class Client:
    def __init__(self):
        self.sent = []

    async def chat_postMessage(self, channel, text):  # noqa: N802
        self.sent.append(channel)


def recent(db):
    return [(e.action, e.actor_id, e.target_user_id) for e in reversed(db.list_audit(limit=50))]


def test_admins_and_handlers_are_added_removed_and_logged_once(db):
    assert db.add_admin("UB", "UA") and not db.add_admin("UB", "UA")
    assert db.admin_roster() == {"UB": True}
    assert db.remove_admin("UB", "UA") and not db.remove_admin("UB", "UA")
    assert db.admin_roster() == {"UB": False}
    assert db.add_admin("UB", "UA")  # can come back
    assert db.add_handler("UH", "UA") and not db.add_handler("UH", "UA")
    assert db.handler_ids() == ["UH"]
    assert db.remove_handler("UH", "UA") and not db.remove_handler("UH", "UA")
    assert recent(db) == [
        ("admin_added", "UA", "UB"),
        ("admin_removed", "UA", "UB"),
        ("admin_added", "UA", "UB"),
        ("handler_added", "UA", "UH"),
        ("handler_removed", "UA", "UH"),
    ]


def test_old_admin_channel_data_is_migrated(tmp_path):
    path = str(tmp_path / "old.db")
    first = Database(path)
    first.conn.execute("PRAGMA user_version = 1")
    first.conn.execute("INSERT INTO admins VALUES ('UOLD', NULL), ('UGONE', '2026-01-01')")
    first.conn.execute(
        "INSERT INTO audit_log (actor_id, action, target_user_id) "
        "VALUES ('UOLD', 'admin_added', 'UX')"
    )
    first.close()
    db = Database(path)
    assert db.handler_ids() == ["UOLD"]
    assert db.admin_roster() == {"UOLD": True, "UGONE": False}
    assert recent(db) == [("admin_joined", "UOLD", "UX")]
    assert audit.TITLES.keys() == audit.ACTIONS.keys()


def test_handlers_are_messaged_else_every_admin(db):
    lookup, client = Lookup(admins=["UA", "UB"]), Client()
    asyncio.run(notify_handlers(client, db, lookup, "hi"))
    assert client.sent == ["UA", "UB"]
    db.add_handler("UH", "UA")
    db.add_handler("UGONE", "UA")
    lookup.deleted.add("UGONE")
    client.sent.clear()
    asyncio.run(notify_handlers(client, db, lookup, "hi"))
    assert client.sent == ["UH"]


def test_filter_includes_former_and_deactivated_admins(db):
    db.add_admin("UB", "UA")
    db.remove_admin("UB", "UA")
    db.add_admin("UC", "UA")
    labels = asyncio.run(filter_labels(db, Lookup(admins=["UA", "UC"], deleted=["UC"])))
    assert labels == {"UA": "ua", "UB": "ub (former admin)", "UC": "uc (deactivated)"}


def test_user_totals(db):
    db.give("UA", {"UB": 2}, "1700000000.0")
    db.give_bonus("UC", "UB", 3, "", "k")
    totals = db.user_totals()
    assert totals["UB"] == {"balance": 5, "received": 2, "given": 0}
    assert totals["UA"]["given"] == 2


def test_location_handlers_set_update_and_audit(db):
    assert db.set_handler("UL", ["Wanaka", "Dunedin"], "UA") == "added"
    assert db.handlers() == {"UL": ["Dunedin", "Wanaka"]}
    assert db.set_handler("UL", ["wanaka", "Dunedin"], "UA") is None
    assert db.set_handler("UL", ["Wanaka"], "UA") == "updated"
    assert db.set_handler("UL", [], "UA") == "updated"
    assert db.handlers() == {"UL": []}
    assert [(e.action, e.details) for e in db.list_audit(None)[:3]] == [
        ("handler_updated", "Locations: all"),
        ("handler_updated", "Locations: Wanaka"),
        ("handler_added", "Locations: Dunedin, Wanaka"),
    ]
    db.remove_handler("UL", "UA")
    assert db.handlers() == {}


def test_handlers_for_matches_locations_case_insensitively(db):
    db.set_handler("UG", [], "UA")
    db.set_handler("UL", ["Wanaka"], "UA")
    db.set_handler("UM", ["Cromwell"], "UA")
    assert db.handlers_for(["wanaka"]) == ["UG", "UL"]
    assert db.handlers_for(["Wanaka", "Cromwell"]) == ["UG", "UL", "UM"]
    assert db.handlers_for([]) == ["UG"]


def test_redemptions_notify_the_matching_location_handlers(db):
    from test_refunds import redeemed

    _, redemption = redeemed(db)  # tagged Wanaka
    assert db.redemption_locations(redemption.id) == ["Wanaka"]
    db.set_handler("UG", [], "UA")
    db.set_handler("UL", ["Wanaka"], "UA")
    db.set_handler("UM", ["Cromwell"], "UA")
    lookup, client = Lookup(admins=["UADMIN"]), Client()
    locations = db.redemption_locations(redemption.id)
    asyncio.run(notify_handlers(client, db, lookup, "hi", locations))
    assert client.sent == ["UG", "UL"]
    # A reward with no tags only reaches global handlers.
    client.sent.clear()
    asyncio.run(notify_handlers(client, db, lookup, "hi", []))
    assert client.sent == ["UG"]


def test_only_location_handlers_elsewhere_falls_back_to_admins(db):
    db.set_handler("UM", ["Cromwell"], "UA")
    lookup, client = Lookup(admins=["UADMIN"]), Client()
    asyncio.run(notify_handlers(client, db, lookup, "hi", ["Wanaka"]))
    assert client.sent == ["UADMIN"]


def test_reward_and_handler_forms_share_one_set_of_locations(db):
    from test_db import make_reward

    assert db.all_locations() == []
    db.set_handler("UL", ["Dunedin", "wanaka"], "UA")  # a handler adds new locations
    reward = make_reward(db, locations=["Wanaka", "Cromwell"])  # a reward adds more
    assert db.all_locations() == ["Cromwell", "Dunedin", "wanaka"]  # Wanaka/wanaka is one location
    db.remove_handler("UL", "UA")
    assert db.all_locations() == ["Cromwell", "wanaka"]  # Dunedin is no longer used by anyone
    db.remove_reward(reward.id, "UA")
    assert db.all_locations() == []
