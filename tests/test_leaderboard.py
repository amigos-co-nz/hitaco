import pytest
from conftest import nz
from test_db import make_reward

from hitaco.db import DuplicateRewardName

NOW = nz(2026, 11, 30, 15, 0)


def give(db, giver, recipient, quantity, *when):
    assert db.give(giver, {recipient: quantity}, f"{nz(*when):.6f}").status == "ok"


def test_periods(db):
    give(db, "UG", "UA", 1, 2025, 12, 1, 15)  # last year
    give(db, "UG", "UA", 2, 2026, 2, 1, 15)  # this year
    give(db, "UG", "UB", 3, 2026, 11, 2, 15)  # this month
    give(db, "UH", "UB", 4, 2026, 11, 24, 6)  # first moment of the last 7 days
    give(db, "UH", "UC", 5, 2026, 11, 24, 5)  # just before it
    assert db.leaderboard("given", "week", NOW) == [("UH", 4)]
    assert db.leaderboard("given", "month", NOW) == [("UH", 9), ("UG", 3)]
    assert db.leaderboard("given", "year", NOW) == [("UH", 9), ("UG", 5)]
    assert db.leaderboard("given", "all", NOW) == [("UH", 9), ("UG", 6)]
    assert db.leaderboard("received", "year", NOW) == [("UB", 7), ("UC", 5), ("UA", 2)]


def test_received_all_time_and_combined(db):
    give(db, "UG", "UA", 3, 2025, 3, 1, 15)
    give(db, "UA", "UB", 2, 2026, 11, 30, 13)
    assert db.leaderboard("received", "all", NOW) == [("UA", 3), ("UB", 2)]
    assert db.leaderboard("combined", "all", NOW) == [("UA", 5), ("UG", 3), ("UB", 2)]
    assert db.leaderboard_rank("combined", "all", NOW, "UB") == (3, 2)
    db.set_leaderboard_period("UA", "received", "all")
    assert db.leaderboard_period("UA", "received") == "all"


def test_this_week_starts_monday_6am(db):
    # 30 Nov 2026 is a Monday.
    give(db, "UG", "UA", 1, 2026, 11, 30, 5)  # still Sunday's taco day
    give(db, "UH", "UA", 2, 2026, 11, 30, 6)
    assert db.leaderboard("given", "this_week", NOW) == [("UH", 2)]


def test_bonuses_and_leavers_are_excluded(db):
    give(db, "UG", "UA", 1, 2026, 11, 30, 13)
    db.give_bonus("UADMIN", "UB", 50, "", "k")
    assert db.leaderboard("received", "week", NOW) == [("UA", 1)]
    db.set_user_active("UA", False)
    assert db.leaderboard("received", "week", NOW) == []


def test_reward_names_are_unique(db):
    first = make_reward(db, name="Subway Voucher")
    other = make_reward(db, name="Curry")
    for taken in ("Subway Voucher", "  subway   VOUCHER "):
        with pytest.raises(DuplicateRewardName):
            make_reward(db, name=taken)
    with pytest.raises(DuplicateRewardName):
        make_reward(db, reward_id=other.id, name="subway voucher")
    db.toggle_reward_hidden(first.id, "UADMIN")
    with pytest.raises(DuplicateRewardName):
        make_reward(db, name="Subway Voucher")
    make_reward(db, reward_id=first.id, name="SUBWAY voucher")  # renaming itself is fine
    db.remove_reward(first.id, "UADMIN")
    make_reward(db, name="Subway Voucher")
    assert len(db.list_rewards(include_hidden=True)) == 2


def test_limit_and_own_rank_with_ties(db):
    # UA01 gets the most; the last two tie.
    for i, quantity in enumerate([5, 4, 3, 2, 2, 1, 1], start=1):
        give(db, f"UG{i}", f"UA0{i}", quantity, 2026, 11, 30, 13, i)
    assert len(db.leaderboard("received", "week", NOW)) == 5
    assert len(db.leaderboard("received", "week", NOW, 10)) == 7
    assert db.leaderboard_rank("received", "week", NOW, "UA01") == (1, 5)
    assert db.leaderboard_rank("received", "week", NOW, "UA05") == (4, 2)
    assert db.leaderboard_rank("received", "week", NOW, "UA07") == (6, 1)
    assert db.leaderboard_rank("received", "week", NOW, "UNOBODY") is None


def test_ranking_renders_as_table(db):
    from hitaco import ui

    give(db, "UG", "UA", 3, 2026, 11, 30, 13)
    give(db, "UH", "UB", 3, 2026, 11, 30, 14)
    rows = db.leaderboard("received", "all", NOW, limit=-1)
    table = ui._rank_listing(rows, rows[:1], "UZ", (3, 0))[0]
    assert isinstance(table, ui.TableBlock)
    assert [r[0]["text"] for r in table.rows] == ["#", "1", "3"]  # header, tied first, viewer
    assert table.rows[1][2]["text"] == "3 🌮"
    empty = ui._rank_listing([], [], "UZ", None)[0]
    assert isinstance(empty, ui.SectionBlock) and empty.text is not None
    assert "No tacos" in empty.text.text
