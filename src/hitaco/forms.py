"""The admin's reward form: what's typed into it, and validating that."""

import json
from dataclasses import dataclass, field

from .config import MAX_BALANCE, MAX_DAILY_TACOS

MAX_NAME = 60
MAX_DESCRIPTION = 500
MAX_VARIANTS = 20  # an actions block holds at most 25 buttons
MAX_VARIANT_NAME = 40
MAX_LOCATIONS = 10
MAX_LOCATION_NAME = 30
MAX_LOCATION_NOTE = 60
MAX_COST = 100_000
MAX_BONUS = 1000
MAX_REASON = 300


def parse_bonus(text: str) -> int:
    text = text.strip()
    if not (text.isascii() and text.isdigit() and 1 <= int(text) <= MAX_BONUS):
        raise ValueError(f"Enter a whole number from 1 to {MAX_BONUS}.")
    return int(text)


def matches_search(reward, query: str) -> bool:
    """Match the title or description; a purely numeric search also matches a price."""
    query = query.strip().casefold()
    if query in reward.name.casefold() or query in reward.description.casefold():
        return True
    is_number = query.isascii() and query.isdigit()
    return is_number and any(v.cost == int(query) for v in reward.variants)


class LocationError(ValueError):
    """`block` is the modal input the message belongs to."""

    def __init__(self, block: str, message: str):
        super().__init__(message)
        self.block = block


def note_block(name: str) -> str:
    """Block ID of a location's details field in the reward form."""
    return f"loc_note|{name.casefold()}"


def parse_locations(names: list[str], notes: dict[str, str] | None = None) -> list[tuple[str, str]]:
    """[(name, note)] from the selected location names and their details, keyed by
    casefolded name. A note only shows beside the tag; filtering is by name alone."""
    unique: dict[str, str] = {}
    for name in names:
        name = " ".join(name.split())
        if name:
            unique.setdefault(name.casefold(), name)
    if len(unique) > MAX_LOCATIONS:
        raise LocationError("locations", f"At most {MAX_LOCATIONS} locations.")
    if any(len(n) > MAX_LOCATION_NAME for n in unique.values()):
        raise LocationError(
            "locations", f"Location names are limited to {MAX_LOCATION_NAME} characters."
        )
    result = []
    for key, name in unique.items():
        note = " ".join((notes or {}).get(key, "").split())
        if len(note) > MAX_LOCATION_NOTE:
            raise LocationError(
                note_block(name), f"Details are limited to {MAX_LOCATION_NOTE} characters."
            )
        result.append((name, note))
    return result


GENERAL_DETAILS_BLOCK = "location_details"


def parse_general_details(text: str) -> str:
    """Details for a reward with no location tags, e.g. "All Amigos sites"."""
    text = " ".join(text.split())
    if len(text) > MAX_LOCATION_NOTE:
        raise LocationError(
            GENERAL_DETAILS_BLOCK, f"Details are limited to {MAX_LOCATION_NOTE} characters."
        )
    return text


@dataclass
class VariantRow:
    key: int  # stable ID for this row's Slack blocks
    variant_id: int | None = None  # None until saved
    name: str = ""
    cost: str = ""

    @property
    def name_block(self) -> str:
        return f"variant_name_{self.key}"

    @property
    def cost_block(self) -> str:
        return f"variant_cost_{self.key}"


@dataclass
class RewardDraft:
    home_state: str
    reward_id: int | None = None
    name: str = ""
    description: str = ""
    locations: list[str] = field(default_factory=list)
    location_notes: dict[str, str] = field(default_factory=dict)  # casefolded name -> details
    location_details: str = ""  # only used while no location is selected
    rows: list[VariantRow] = field(default_factory=lambda: [VariantRow(0)])
    next_key: int = 1

    @classmethod
    def from_reward(cls, reward, home_state: str) -> "RewardDraft":
        rows = [VariantRow(i, v.id, v.name, str(v.cost)) for i, v in enumerate(reward.variants)]
        return cls(
            home_state=home_state,
            reward_id=reward.id,
            name=reward.name,
            description=reward.description,
            locations=list(reward.locations),
            location_notes={n.casefold(): t for n, t in reward.location_notes.items()},
            location_details=reward.location_details,
            rows=rows or [VariantRow(0)],
            next_key=max(len(rows), 1),
        )

    @classmethod
    def from_view(cls, view: dict) -> "RewardDraft":
        """Rebuild from an open modal, including anything typed so far."""
        meta = json.loads(view["private_metadata"])
        values = view["state"]["values"]

        def typed(block_id: str) -> str:
            return (values.get(block_id, {}).get("value", {}).get("value") or "").strip()

        picked = values.get("locations", {}).get("location_select", {}).get("selected_options")
        locations = [o["value"] for o in picked or []]
        rows = [VariantRow(key, variant_id) for key, variant_id in meta["rows"]]
        for row in rows:
            row.name, row.cost = typed(row.name_block), typed(row.cost_block)
        return cls(
            home_state=meta["state"],
            reward_id=meta["reward_id"],
            name=typed("name"),
            description=typed("description"),
            locations=locations,
            location_notes={n.casefold(): typed(note_block(n)) for n in locations},
            location_details=typed(GENERAL_DETAILS_BLOCK),
            rows=rows,
            next_key=meta["next_key"],
        )

    def metadata(self) -> str:
        return json.dumps(
            {
                "reward_id": self.reward_id,
                "state": self.home_state,
                "rows": [[r.key, r.variant_id] for r in self.rows],
                "next_key": self.next_key,
            }
        )

    def add_row(self) -> None:
        if len(self.rows) < MAX_VARIANTS:
            self.rows.append(VariantRow(self.next_key))
            self.next_key += 1

    def remove_row(self, key: int) -> None:
        if len(self.rows) > 1:
            self.rows = [r for r in self.rows if r.key != key]


def validate_variants(
    rows: list[VariantRow],
) -> tuple[list[tuple[str, int, int | None]], dict[str, str]]:
    """Return ([(name, cost, variant_id)], {block_id: error})."""
    variants: list[tuple[str, int, int | None]] = []
    errors: dict[str, str] = {}
    seen: set[str] = set()
    for row in rows:
        name, cost = row.name.strip(), row.cost.strip()
        # A reward with a single variety doesn't need a name for it.
        if not name and len(rows) == 1:
            pass
        elif not name:
            errors[row.name_block] = "Give this variety a name."
        elif len(name) > MAX_VARIANT_NAME:
            errors[row.name_block] = f"At most {MAX_VARIANT_NAME} characters."
        elif name.casefold() in seen:
            errors[row.name_block] = "Another variety already has this name."
        if name:
            seen.add(name.casefold())
        if not (cost.isascii() and cost.isdigit() and 1 <= int(cost) <= MAX_COST):
            errors[row.cost_block] = f"Enter a whole number from 1 to {MAX_COST}."
        elif name or len(rows) == 1:
            variants.append((name, int(cost), row.variant_id))
    return variants, errors


def parse_limit(text: str) -> int | None:
    """A custom daily limit from 0 to MAX_DAILY_TACOS; empty means "use the default"."""
    text = text.strip()
    if not text:
        return None
    if not (text.isascii() and text.isdigit() and int(text) <= MAX_DAILY_TACOS):
        raise ValueError(f"Enter a whole number from 0 to {MAX_DAILY_TACOS}, or leave it empty.")
    return int(text)


def parse_balance(text: str) -> int:
    text = text.strip()
    if not (text.isascii() and text.isdigit() and int(text) <= MAX_BALANCE):
        raise ValueError(f"Enter a whole number from 0 to {MAX_BALANCE:,}.")
    return int(text)
