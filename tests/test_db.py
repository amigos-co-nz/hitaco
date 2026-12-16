import sqlite3

import pytest
from conftest import nz

from hitaco.db import Database, RedemptionError

MORNING = f"{nz(2026, 6, 10, 4, 0):.6f}"
AFTERNOON = f"{nz(2026, 6, 10, 13, 0):.6f}"


def make_reward(db, cost=2, **overrides):
    fields = {
        "reward_id": None,
        "name": "Subway",
        "description": "",
        "locations": ["Wanaka"],
        "variants": [("$10", cost), ("$20", cost * 2)],
        "admin_id": "UADMIN",
    }
    return db.get_reward(db.save_reward(**(fields | overrides)))


def test_daily_limit_is_all_or_nothing_and_resets_at_6am(db):
    assert db.give("UG", {"UA": 2, "UB": 1}, MORNING).remaining == 2
    result = db.give("UG", {"UA": 2, "UB": 1}, f"{float(MORNING) + 1:.6f}")
    assert (result.status, result.remaining) == ("over_limit", 2)
    assert db.balance("UA") == 2
    assert db.give("UG", {"UA": 5}, AFTERNOON).status == "ok"


def test_redelivered_message_counts_once(db):
    db.give("UG", {"UA": 2}, MORNING)
    assert db.give("UG", {"UA": 2}, MORNING).status == "duplicate"
    assert db.balance("UA") == 2


def test_welcome_claimed_once_and_can_be_released(db):
    assert db.give("UG", {"UA": 1}, MORNING).first_timers == ["UA"]
    assert db.give("UG", {"UA": 1}, AFTERNOON).first_timers == []
    db.release_welcome("UA")
    later = f"{float(AFTERNOON) + 1:.6f}"
    assert db.give("UG", {"UA": 1}, later).first_timers == ["UA"]


def test_self_gift_rejected_by_schema(db):
    with pytest.raises(sqlite3.IntegrityError):
        db.give("UG", {"UG": 1}, MORNING)
    assert db.remaining_today("UG", float(MORNING)) == 5


def test_redeem_deducts_once(db):
    reward = make_reward(db)
    db.give("UG", {"UA": 5}, MORNING)
    variant = reward.variants[0]
    first, created = db.redeem("UA", variant.id, variant.cost, "", "view1")
    again, created_again = db.redeem("UA", variant.id, variant.cost, "", "view1")
    assert (created, created_again, first.id) == (True, False, again.id)
    assert db.balance("UA") == 3


def test_redeem_refusals(db):
    reward = make_reward(db)
    small, large = reward.variants
    db.give("UG", {"UA": 3}, MORNING)
    with pytest.raises(RedemptionError, match="only have 3"):
        db.redeem("UA", large.id, large.cost, "", "k1")
    with pytest.raises(RedemptionError, match="price"):
        db.redeem("UA", small.id, 1, "", "k2")
    db.set_user_active("UA", False)
    with pytest.raises(RedemptionError, match="deactivated"):
        db.redeem("UA", small.id, small.cost, "", "k3")
    db.set_user_active("UA", True)
    db.toggle_reward_hidden(reward.id, "UADMIN")
    with pytest.raises(RedemptionError, match="no longer"):
        db.redeem("UA", small.id, small.cost, "", "k4")
    assert db.balance("UA") == 3


def test_status_records_who_and_keeps_history(db):
    variant = make_reward(db).variants[0]
    db.give("UG", {"UA": 2}, MORNING)
    redemption, _ = db.redeem("UA", variant.id, variant.cost, "", "k")
    assert db.set_status(redemption.id, "complete", "UADMIN")
    assert not db.set_status(redemption.id, "complete", "UOTHER")
    assert db.get_redemption(redemption.id).completed_by == "UADMIN"
    assert db.set_status(redemption.id, "pending", "UOTHER")
    assert db.get_redemption(redemption.id).completed_by is None
    rows = db.conn.execute("SELECT status, changed_by FROM redemption_status_history ORDER BY id")
    assert [tuple(r) for r in rows] == [
        ("pending", "UA"),
        ("complete", "UADMIN"),
        ("pending", "UOTHER"),
    ]


def test_edit_matches_varieties_by_name_and_keeps_history(db):
    reward = make_reward(db)
    db.give("UG", {"UA": 2}, MORNING)
    redemption, _ = db.redeem("UA", reward.variants[0].id, 2, "", "k")
    edited = make_reward(
        db, reward_id=reward.id, name="Subway AU", variants=[("$20", 9), ("$50", 20)]
    )
    assert [(v.name, v.cost) for v in edited.variants] == [("$20", 9), ("$50", 20)]
    assert edited.variants[0].id == reward.variants[1].id
    assert db.get_redemption(redemption.id).reward_name == "Subway"


def test_location_filter_hide_and_remove(db):
    wanaka = make_reward(db)
    make_reward(db, name="Anywhere", locations=[])
    make_reward(db, name="Curry", locations=["cromwell"])
    # Untagged rewards are available everywhere, so filtering includes them.
    assert [r.name for r in db.list_rewards(location="wanaka")] == ["Anywhere", "Subway"]
    assert db.list_locations() == ["cromwell", "Wanaka"]
    db.toggle_reward_hidden(wanaka.id, "UADMIN")
    assert "Subway" not in [r.name for r in db.list_rewards()]
    assert "Subway" in [r.name for r in db.list_rewards(include_hidden=True)]
    db.remove_reward(wanaka.id, "UADMIN")
    assert db.get_reward(wanaka.id) is None


def test_bonus_adds_balance_once_without_using_allowance(db):
    assert db.give_bonus("UADMIN", "UA", 20, "ace", "v1") == (True, True)
    assert db.give_bonus("UADMIN", "UA", 20, "ace", "v1") == (False, False)
    assert db.balance("UA") == 20
    assert db.remaining_today("UADMIN", float(MORNING)) == 5
    assert db.give("UG", {"UA": 1}, MORNING).first_timers == []


def test_location_preference_is_remembered(db):
    db.set_location_preference("UA", "Wanaka")
    db.set_location_preference("UA", "Cromwell")
    assert db.location_preference("UA") == "Cromwell"
    db.set_location_preference("UA", None)
    assert db.location_preference("UA") is None


def test_existing_database_gets_new_balance_view(tmp_path):
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE users (slack_id TEXT PRIMARY KEY, is_active INTEGER NOT NULL DEFAULT 1,"
        " welcomed_at TEXT, deactivated_at TEXT, created_at TEXT);"
        "CREATE VIEW user_balances AS SELECT slack_id, 0 AS balance FROM users;"
    )
    old.close()
    upgraded = Database(path)
    upgraded.give_bonus("UADMIN", "UA", 3, "", "k")
    assert upgraded.balance("UA") == 3
    upgraded.close()


def test_renaming_and_swapping_varieties_keeps_their_identity(db):
    reward = make_reward(db)
    small, large = reward.variants
    renamed = make_reward(
        db, reward_id=reward.id, variants=[("$20", 2, small.id), ("$10", 4, large.id)]
    )
    assert [(v.id, v.name) for v in renamed.variants] == [(small.id, "$20"), (large.id, "$10")]
    [edit] = db.list_audit("reward_edited")
    assert "Renamed variety $10 → $20" in edit.details
    assert "Added" not in edit.details

    # A new row may take the name another variety has just given up.
    again = make_reward(db, reward_id=reward.id, variants=[("Big", 2, small.id), ("$20", 9, None)])
    assert again.variants[0].id == small.id
    assert again.variants[1].id not in (small.id, large.id)


def test_location_notes_show_beside_the_tag_but_do_not_change_filters(db):
    reward = make_reward(db, name="Spa", locations=[("Dunedin", "Main branch"), "Wanaka"])
    reward_id = reward.id
    assert reward.location_labels == ["Dunedin (Main branch)", "Wanaka"]
    assert db.list_locations() == ["Dunedin", "Wanaka"]
    assert [r.name for r in db.list_rewards(location="dunedin")] == ["Spa"]
    assert "Dunedin (Main branch)" in db.list_audit()[0].details
    make_reward(db, name="Bar", locations=["Dunedin"])
    assert db.list_locations() == ["Dunedin", "Wanaka"]
    db.save_reward(
        reward_id=reward_id,
        name="Spa",
        description="",
        admin_id="UA",
        variants=[("a", 1)],
        locations=[("Dunedin", "Moray Place")],
    )
    assert "Main branch → Moray Place" not in db.list_audit()[0].details
    assert "Dunedin (Main branch), Wanaka → Dunedin (Moray Place)" in db.list_audit()[0].details


def test_old_databases_gain_the_note_column(tmp_path):
    path = str(tmp_path / "old.db")
    first = Database(path)
    first.conn.execute("DROP TABLE reward_locations")
    first.conn.execute(
        "CREATE TABLE reward_locations (reward_id INTEGER NOT NULL, location_id INTEGER NOT NULL,"
        " PRIMARY KEY (reward_id, location_id))"
    )
    first.close()
    upgraded = Database(path)
    reward = make_reward(upgraded, locations=[("Dunedin", "Main")])
    assert reward is not None and reward.location_labels == ["Dunedin (Main)"]
    upgraded.close()


def test_unnamed_single_variety_reads_cleanly(db):
    reward = make_reward(db, name="Cinema", variants=[("", 3)])
    balance_for = db.give_bonus("UADMIN", "UA", 10, "", "k")
    assert balance_for
    redemption, _ = db.redeem("UA", reward.variants[0].id, 3, "", "r1")
    assert redemption.variant_name == ""
    assert "#1 Cinema, 3" in db.list_audit(limit=1)[0].details
    assert db.get_reward(reward.id).variants[0].name == ""


def test_custom_daily_limit_applies_to_giving(db):
    assert db.remaining_today("UG", float(MORNING), limit=10) == 10
    assert db.give("UG", {"UA": 8}, MORNING, limit=10).remaining == 2
    assert db.give("UG", {"UA": 3}, f"{float(MORNING) + 1:.6f}", limit=10).status == "over_limit"
    # Lowering the limit below what was already given leaves nothing, never a negative.
    assert db.remaining_today("UG", float(MORNING), limit=3) == 0


def test_admin_can_set_limit_and_tacos_to_spend(db):
    db.give("UG", {"UA": 4}, MORNING)
    changed = db.update_user("UADMIN", "UA", daily_limit=40, balance=10, reason="fix")
    assert changed == {"limit": (None, 40), "balance": (4, 10)}
    assert (db.custom_limit("UA"), db.balance("UA")) == (40, 10)
    assert db.custom_limits() == {"UA": 40}
    assert db.user_totals()["UA"]["received"] == 4  # leaderboard numbers are untouched
    assert db.update_user("UADMIN", "UA", daily_limit=40, balance=10, reason="") == {}

    db.update_user("UADMIN", "UA", daily_limit=None, balance=0, reason="")
    assert (db.custom_limit("UA"), db.balance("UA")) == (None, 0)
    details = [e.details for e in db.list_audit(limit=10)]
    assert "Daily limit: default → 40\nReason: fix" in details
    assert "Tacos to spend: 4 → 10 🌮\nReason: fix" in details
    assert "Daily limit: 40 → default" in details


def test_zero_limit_blocks_giving(db):
    assert db.give("UG", {"UA": 1}, MORNING, limit=0).status == "over_limit"


def test_spending_uses_the_edited_balance(db):
    reward = make_reward(db, variants=[("", 5)])
    db.update_user("UADMIN", "UA", daily_limit=None, balance=6, reason="")
    redemption, _ = db.redeem("UA", reward.variants[0].id, 5, "", "k1")
    assert db.balance("UA") == 1
    db.refund(redemption.id, "UADMIN", "r", False)
    assert db.balance("UA") == 6


def test_old_databases_gain_the_daily_limit_column(tmp_path):
    path = str(tmp_path / "old.db")
    first = Database(path)
    first.conn.execute("ALTER TABLE users DROP COLUMN daily_limit")
    first.close()
    upgraded = Database(path)
    upgraded.update_user("UADMIN", "UA", daily_limit=7, balance=0, reason="")
    assert upgraded.custom_limit("UA") == 7
    upgraded.close()


def test_changing_the_rollover_hour_rekeys_existing_gifts(tmp_path, monkeypatch):
    from hitaco import db as dbmod

    path = str(tmp_path / "r.db")
    nine_am = f"{nz(2026, 6, 10, 9, 0):.6f}"
    monkeypatch.setattr(dbmod, "ROLLOVER_HOUR", 12)
    monkeypatch.setattr(dbmod.tacotime, "ROLLOVER_HOUR", 12)
    old = Database(path)
    old.give("UG", {"UA": 1}, nine_am)  # before midday: the 9th
    assert old.conn.execute("SELECT taco_day FROM gifts").fetchone()[0] == "2026-06-09"
    old.close()
    monkeypatch.setattr(dbmod, "ROLLOVER_HOUR", 6)
    monkeypatch.setattr(dbmod.tacotime, "ROLLOVER_HOUR", 6)
    new = Database(path)  # after 6am: the 10th
    assert new.conn.execute("SELECT taco_day FROM gifts").fetchone()[0] == "2026-06-10"
    assert new.remaining_today("UG", float(nine_am)) == 4


def test_reward_general_location_details_round_trip(db):
    rid = db.save_reward(
        reward_id=None,
        name="Coffee",
        description="",
        locations=[],
        variants=[("", 3)],
        admin_id="UA",
        location_details="All Amigos sites",
    )
    assert db.get_reward(rid).location_details == "All Amigos sites"
