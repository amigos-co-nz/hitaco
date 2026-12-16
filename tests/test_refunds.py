import pytest
from test_db import MORNING, make_reward

from hitaco.db import Database
from hitaco.forms import matches_search


def redeemed(db, key="k"):
    reward = make_reward(db)
    db.give("UG", {"UA": 5}, MORNING)
    redemption, _ = db.redeem("UA", reward.variants[0].id, 2, "", key)
    return reward, redemption


@pytest.mark.parametrize("complete_first", [False, True])
def test_refund_returns_tacos_once_and_is_final(db, complete_first):
    reward, redemption = redeemed(db)
    if complete_first:
        db.set_status(redemption.id, "complete", "UADMIN")
    assert db.refund(redemption.id, "UADMIN", "out of stock", False)
    assert not db.refund(redemption.id, "UOTHER", "again", False)
    assert not db.set_status(redemption.id, "complete", "UADMIN")
    assert not db.set_status(redemption.id, "pending", "UADMIN")
    after = db.get_redemption(redemption.id)
    assert (after.status, after.refunded_by, after.refund_reason) == (
        "refunded",
        "UADMIN",
        "out of stock",
    )
    assert db.balance("UA") == 5
    assert db.count_redemptions("pending") == 0
    assert not db.get_reward(reward.id).is_hidden
    [entry] = db.list_audit("redemption_refunded")
    assert "Reason: out of stock" in entry.details


def test_refund_can_hide_the_reward(db):
    reward, redemption = redeemed(db)
    db.refund(redemption.id, "UADMIN", "sold out", True)
    assert db.get_reward(reward.id).is_hidden
    assert db.list_audit("reward_hidden", actor="UADMIN")
    assert db.list_audit("reward_hidden", actor="UA") == []


def test_refund_needs_a_reason(db):
    _, redemption = redeemed(db)
    with pytest.raises(ValueError):
        db.refund(redemption.id, "UADMIN", "   ", False)
    assert db.get_redemption(redemption.id).status == "pending"


def test_search_titles_and_prices(db):
    reward = make_reward(db, name="Subway 10 voucher", variants=[("small", 15), ("big", 30)])
    for query in ("", "SUBWAY", " voucher ", "10", "15", "30"):
        assert matches_search(reward, query), query
    for query in ("curry", "3", "small", "$15"):
        assert not matches_search(reward, query), query


def test_database_from_previous_version_is_upgraded(tmp_path):
    path = str(tmp_path / "old.db")
    db = Database(path)
    _, redemption = redeemed(db)
    db.set_status(redemption.id, "complete", "UADMIN")
    # Rewrite the two tables the way the previous version defined them.
    db.conn.executescript(
        """
        PRAGMA foreign_keys = OFF;
        DROP VIEW user_balances;
        CREATE TABLE old_r (
            id INTEGER PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users (slack_id),
            variant_id INTEGER NOT NULL REFERENCES reward_variants (id),
            reward_name TEXT NOT NULL, variant_name TEXT NOT NULL, cost INTEGER NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'complete')),
            completed_by TEXT, completed_at TEXT, log_message_ts TEXT,
            idempotency_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL
        );
        INSERT INTO old_r SELECT id, user_id, variant_id, reward_name, variant_name, cost, note,
            status, completed_by, completed_at, log_message_ts, idempotency_key, created_at
            FROM redemptions;
        DROP TABLE redemptions;
        ALTER TABLE old_r RENAME TO redemptions;
        CREATE TABLE old_h (
            id INTEGER PRIMARY KEY, redemption_id INTEGER NOT NULL REFERENCES redemptions (id),
            status TEXT NOT NULL CHECK (status IN ('pending', 'complete')),
            changed_by TEXT NOT NULL, changed_at TEXT NOT NULL
        );
        INSERT INTO old_h SELECT * FROM redemption_status_history;
        DROP TABLE redemption_status_history;
        ALTER TABLE old_h RENAME TO redemption_status_history;
        """
    )
    db.close()

    upgraded = Database(path)
    upgraded_redemption = upgraded.get_redemption(redemption.id)
    assert upgraded_redemption is not None and upgraded_redemption.completed_by == "UADMIN"
    assert upgraded.balance("UA") == 3
    assert upgraded.refund(redemption.id, "UADMIN", "reason", False)
    assert upgraded.balance("UA") == 5
    assert upgraded.conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert upgraded.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    upgraded.close()
    Database(path).close()  # a second start is a no-op


def test_search_descriptions(db):
    reward = make_reward(db, name="Voucher", description="Redeem at the Octagon branch")
    assert matches_search(reward, "octagon")
    assert not matches_search(reward, "queenstown")


def test_search_redemptions_by_reward_note_or_person(db):
    reward = make_reward(db, name="Subway voucher")
    db.give("UG", {"UA": 5}, MORNING)
    db.give("UH", {"UB": 5}, f"{float(MORNING) + 60:.6f}")
    first, _ = db.redeem("UA", reward.variants[0].id, 2, "Please make it vegan", "k1")
    second, _ = db.redeem("UB", reward.variants[0].id, 2, "", "k2")
    db.set_status(first.id, "complete", "UADMIN")
    search = db.search_redemptions
    assert db.count_matching_redemptions("", []) == 2
    assert [r.id for r in search("subway", [], 10, 0)] == [second.id, first.id]  # pending first
    assert [r.id for r in search("VEGAN", [], 10, 0)] == [first.id]
    assert [r.id for r in search("zzz", ["UB"], 10, 0)] == [second.id]
    assert db.count_matching_redemptions("50%", []) == 0
    assert [r.id for r in search("", [], 1, 1)] == [first.id]
