"""What the audit log records and how it is described."""

# action key -> (filter label, phrase that follows the actor; {target} is a mention)
ACTIONS: dict[str, tuple[str, str]] = {
    "admin_added": ("Admins added", "added {target} as an admin"),
    "admin_removed": ("Admins removed", "removed {target} as an admin"),
    "handler_added": ("Handlers added", "made {target} a redemption handler"),
    "handler_updated": ("Handlers updated", "changed the locations handled by {target}"),
    "handler_removed": ("Handlers removed", "removed {target} as a redemption handler"),
    "admin_joined": ("Admin channel joins (old)", "joined #hitaco-admin"),
    "admin_left": ("Admin channel leaves (old)", "left #hitaco-admin"),
    "bonus": ("Bonuses given", "gave bonus tacos to {target}"),
    "limit_changed": ("Daily limits changed", "changed the daily taco limit of {target}"),
    "balance_set": ("Balances edited", "edited the tacos to spend of {target}"),
    "reward_created": ("Rewards added", "added a reward"),
    "reward_edited": ("Reward edits", "edited a reward"),
    "reward_hidden": ("Rewards hidden", "hid a reward"),
    "reward_unhidden": ("Rewards unhidden", "unhid a reward"),
    "reward_removed": ("Rewards removed", "removed a reward"),
    "redemption_requested": ("Redemptions requested", "redeemed a reward"),
    "redemption_completed": ("Redemptions completed", "completed a redemption for {target}"),
    "redemption_reopened": ("Redemptions reopened", "reopened a redemption for {target}"),
    "redemption_refunded": ("Redemptions refunded", "refunded a redemption for {target}"),
}

# Heading of a single entry's box.
TITLES = {
    "admin_added": "Admin added",
    "admin_removed": "Admin removed",
    "handler_added": "Handler added",
    "handler_updated": "Handler updated",
    "handler_removed": "Handler removed",
    "admin_joined": "Joined admin channel",
    "admin_left": "Left admin channel",
    "bonus": "Bonus given",
    "limit_changed": "Daily limit changed",
    "balance_set": "Balance edited",
    "reward_created": "Reward added",
    "reward_edited": "Reward edited",
    "reward_hidden": "Reward hidden",
    "reward_unhidden": "Reward unhidden",
    "reward_removed": "Reward removed",
    "redemption_requested": "Redemption requested",
    "redemption_completed": "Redemption completed",
    "redemption_reopened": "Redemption reopened",
    "redemption_refunded": "Redemption refunded",
}

# From when admins were the members of #hitaco-admin; only offered if there are any.
LEGACY = ("admin_joined", "admin_left")

# Still recorded, but not shown on the audit log screen.
HIDDEN = ("redemption_requested", "redemption_completed")
SHOWN = {key: value for key, value in ACTIONS.items() if key not in HIDDEN}


def _variety(v) -> str:
    return f"{v.name} ({v.cost} 🌮)" if v.name else f"{v.cost} 🌮"


def _where(reward) -> str:
    return ", ".join(reward.location_labels) or reward.location_details or "everywhere"


def describe_reward(reward) -> str:
    varieties = ", ".join(_variety(v) for v in reward.variants)
    where = _where(reward)
    return f"{reward.name}\nVarieties: {varieties}\nLocations: {where}"


def describe_changes(before, after) -> str:
    """One line per change; empty if nothing changed."""
    changes = []
    if before.name != after.name:
        changes.append(f"Name: {before.name} → {after.name}")
    if before.description != after.description:
        old, new = before.description or "(none)", after.description or "(none)"
        changes.append(f"Description: {old} → {new}")

    old_variants = {v.id: v for v in before.variants}
    new_variants = {v.id: v for v in after.variants}
    for key, v in new_variants.items():
        old = old_variants.get(key)
        if old is None:
            changes.append(f"Added variety {_variety(v)}")
            continue
        if old.name != v.name:
            changes.append(f"Renamed variety {old.name or '(unnamed)'} → {v.name or '(unnamed)'}")
        if old.cost != v.cost:
            changes.append(f"Cost of {v.name or 'the variety'}: {old.cost} → {v.cost} 🌮")
    changes += [
        f"Removed variety {_variety(v)}"
        for key, v in old_variants.items()
        if key not in new_variants
    ]
    if [k for k in old_variants if k in new_variants] != [
        k for k in new_variants if k in old_variants
    ]:
        changes.append("Reordered varieties")

    if _where(before) != _where(after):
        old, new = _where(before), _where(after)
        changes.append(f"Locations: {old} → {new}")
    return "\n".join(changes)
