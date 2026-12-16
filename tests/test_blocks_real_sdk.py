"""Build every screen and check it with the real slack_sdk's own Block Kit validation.

Skipped when the real library is absent (it has `validate_json`); CI installs it."""

import json
import time

import pytest
from test_db import MORNING, make_reward

from hitaco import forms, ui

views = pytest.importorskip("slack_sdk.models.views")
pytestmark = pytest.mark.skipif(
    not hasattr(views.View, "validate_json"), reason="real slack_sdk not installed"
)

NOW = time.time()


@pytest.fixture
def populated(db):
    reward = make_reward(db, name="Subway voucher", description="Lunch", locations=["Wanaka"])
    make_reward(db, name="Coffee", locations=[], location_details="All Amigos sites")
    for i, user in enumerate(("UA", "UB", "UC")):
        db.give(f"UG{i}", {user: 5}, f"{float(MORNING) + i:.6f}")
    db.redeem("UA", reward.variants[0].id, 2, "no onions", "k1")
    db.set_handler("UH", ["Wanaka"], "UADMIN")
    return db


def screens(db):
    state = ui.HomeState
    names = {"UA": "Alice", "UB": "Bob", "UC": "Cara"}
    yield ui.rewards_home(db, "UA", state("rewards"), True, NOW, 5)
    yield ui.rewards_home(db, "UA", state("rewards", search="sub"), False, NOW, 5)
    yield ui.manage_home(db, state("manage"))
    yield ui.redemptions_home(db, state("redemptions"), names)
    yield ui.redemptions_home(db, state("redemptions", search="onions"), names)
    yield ui.audit_home(db, state("audit"), {"UADMIN": "Admin"})
    yield ui.users_home(db, state("users"), names, {"UADMIN"})
    yield ui.leaderboard_home(db, "UA", state("leaderboard"), NOW)
    yield ui.reward_modal(forms.RewardDraft(home_state=state("manage").dump()))
    yield ui.reward_modal(
        forms.RewardDraft(
            home_state=state("manage").dump(),
            locations=["Wanaka"],
            rows=[forms.VariantRow(0, None, "a", "2"), forms.VariantRow(1, None, "b", "3")],
        )
    )


def test_every_screen_is_valid_block_kit(populated):
    for view in screens(populated):
        view.validate_json()
        payload = json.loads(json.dumps(view.to_dict()))  # serialisable, as sent to Slack
        assert len(payload["blocks"]) <= 100
        assert all(block.get("type") for block in payload["blocks"])
