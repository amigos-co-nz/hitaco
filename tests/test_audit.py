from test_db import MORNING, make_reward

from hitaco import audit
from hitaco.audit import HIDDEN
from hitaco.db import Database


def actions(db):
    return [e.action for e in reversed(db.list_audit(limit=100))]


def test_reward_changes_are_recorded_with_details(db):
    reward = make_reward(db)
    make_reward(db, reward_id=reward.id)  # saved without changes: not recorded
    make_reward(db, reward_id=reward.id, locations=[], variants=[("$10", 3), ("$50", 9)])
    db.toggle_reward_hidden(reward.id, "UB")
    db.toggle_reward_hidden(reward.id, "UB")
    db.remove_reward(reward.id, "UC")
    db.remove_reward(reward.id, "UC")  # already gone: not recorded
    assert actions(db) == [
        "reward_created",
        "reward_edited",
        "reward_hidden",
        "reward_unhidden",
        "reward_removed",
    ]
    [edit] = db.list_audit("reward_edited")
    assert edit.actor_id == "UADMIN"
    assert edit.details.splitlines() == [
        "Subway",
        "Cost of $10: 2 → 3 🌮",
        "Added variety $50 (9 🌮)",
        "Removed variety $20 (4 🌮)",
        "Locations: Wanaka → everywhere",
    ]


def use_everything(db):
    variant = make_reward(db).variants[0]
    db.give("UG", {"UA": 2}, MORNING)
    db.give_bonus("UADMIN", "UA", 5, "ace", "b1")
    db.give_bonus("UADMIN", "UA", 5, "ace", "b1")
    redemption, _ = db.redeem("UA", variant.id, variant.cost, "", "r1")
    db.set_status(redemption.id, "complete", "UADMIN")
    db.set_status(redemption.id, "complete", "UADMIN")
    db.set_status(redemption.id, "pending", "UADMIN")


EXPECTED = [
    "reward_created",
    "bonus",
    "redemption_requested",
    "redemption_completed",
    "redemption_reopened",
]


def test_each_action_recorded_once_and_filterable(db):
    use_everything(db)
    assert actions(db) == EXPECTED
    assert db.count_audit("bonus") == 1
    assert db.list_audit("bonus")[0].target_user_id == "UA"
    assert len(db.list_audit(limit=2, offset=4)) == 1


def test_history_is_backfilled_once(tmp_path):
    path = str(tmp_path / "v2.db")
    first = Database(path)
    use_everything(first)
    # Look like a database from before the audit log.
    first.conn.executescript("DROP TABLE audit_log; PRAGMA user_version = 0;")
    first.close()
    for _ in range(2):
        upgraded = Database(path)
        assert sorted(actions(upgraded)) == sorted(EXPECTED)
        upgraded.close()


def test_requested_and_completed_can_be_left_out(db):
    use_everything(db)
    assert db.count_audit(exclude=HIDDEN) == 3
    shown = {e.action for e in db.list_audit(exclude=HIDDEN)}
    assert shown == {"reward_created", "bonus", "redemption_reopened"}
    assert db.count_audit(actor="UA", exclude=HIDDEN) == 0  # UA only requested


def test_every_action_has_an_entry_title():
    assert audit.TITLES.keys() == audit.ACTIONS.keys()
