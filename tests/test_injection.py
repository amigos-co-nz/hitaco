"""Hostile strings go through every text input into the database and must be stored and
searched literally, leaving the schema and other rows untouched."""

import pytest
from test_db import MORNING, make_reward

from hitaco import forms
from hitaco.db import Database

PAYLOADS = [
    "'; DROP TABLE users; --",
    "' OR '1'='1",
    '" OR ""="',
    "x'); DELETE FROM redemptions; --",
    "%' OR 1=1 --",
    "50%_off\\",
    "Robert'); DROP TABLE rewards;--",
    "\x00null\x00byte",
    "1; ATTACH DATABASE '/tmp/evil.db' AS e; --",
]

TABLES = ("users", "gifts", "rewards", "reward_variants", "redemptions", "audit_log")


def counts(db: Database) -> dict[str, int]:
    return {t: db.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}


@pytest.fixture
def seeded(db):
    reward = make_reward(db, name="Subway voucher")
    db.give("UG", {"UA": 5}, MORNING)
    db.redeem("UA", reward.variants[0].id, 2, "a normal note", "seed")
    return db


@pytest.mark.parametrize("payload", PAYLOADS)
def test_searches_treat_input_as_text(seeded, payload):
    before = counts(seeded)
    assert seeded.count_matching_redemptions(payload, [payload]) == 0
    assert seeded.search_redemptions(payload, [payload], 10, 0) == []
    reward = seeded.list_rewards()[0]
    assert not forms.matches_search(reward, payload)
    assert seeded.list_audit(payload) == []
    assert seeded.list_audit(None, 10, 0, payload) == []
    assert seeded.count_audit(payload, payload) == 0
    assert seeded.handlers_for([payload]) == []
    assert seeded.list_rewards(location=payload) == []
    assert seeded.balance(payload) == 0
    assert counts(seeded) == before


@pytest.mark.parametrize("payload", PAYLOADS)
def test_text_inputs_are_stored_literally(db, payload):
    safe = payload.replace("\x00", "")  # a NUL can't be stored in a form field anyway
    reward_id = db.save_reward(
        reward_id=None,
        name=safe,
        description=safe,
        locations=[(safe[:30], safe[:60])],
        variants=[(safe, 3)],
        admin_id=payload,
        location_details="",
    )
    reward = db.get_reward(reward_id)
    assert (reward.name, reward.description) == (safe, safe)
    assert reward.locations == [safe[:30]]
    assert reward.variants[0].name == safe

    db.give(payload, {"UA": 3}, MORNING)
    created, _ = db.give_bonus(payload, "UA", 2, safe, safe or "key")
    assert created
    redemption, _ = db.redeem("UA", reward.variants[0].id, 3, safe, f"key-{abs(hash(payload))}")
    assert db.get_redemption(redemption.id).note == safe
    db.add_handler(payload, "UADMIN")
    db.set_handler(payload, [safe[:30]], "UADMIN")
    assert payload in db.handlers()
    assert db.search_redemptions(safe, [], 10, 0)[0].id == redemption.id

    assert counts(db)["rewards"] == 1
    assert db.conn.execute("SELECT name FROM sqlite_master WHERE name = 'users'").fetchone()


def test_like_wildcards_are_escaped(seeded):
    assert seeded.count_matching_redemptions("%", []) == 0
    assert seeded.count_matching_redemptions("_ubway", []) == 0
    assert seeded.count_matching_redemptions("subway", []) == 1
