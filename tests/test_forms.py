import json

import pytest

from hitaco import forms
from hitaco.forms import (
    MAX_VARIANTS,
    LocationError,
    RewardDraft,
    VariantRow,
    note_block,
    parse_bonus,
    parse_locations,
    validate_variants,
)


def test_validate_variants():
    rows = [VariantRow(0, 7, " $10 ", "20"), VariantRow(3, None, "$20", "40")]
    assert validate_variants(rows) == ([("$10", 20, 7), ("$20", 40, None)], {})


def test_validate_variants_reports_each_field():
    rows = [
        VariantRow(0, None, "a", "0"),
        VariantRow(1, None, "", "²"),
        VariantRow(2, None, "A", "1"),
    ]
    _, errors = validate_variants(rows)
    assert set(errors) == {
        "variant_cost_0",
        "variant_name_1",
        "variant_cost_1",
        "variant_name_2",
    }


def view_of(draft, **typed):
    values = {block: {"value": {"value": value}} for block, value in typed.items()}
    return {"private_metadata": draft.metadata(), "state": {"values": values}}


def test_adding_and_removing_rows_keeps_typed_values():
    draft = RewardDraft(home_state="{}")
    draft.add_row()
    draft.add_row()
    draft = RewardDraft.from_view(
        view_of(draft, name="Subway", variant_name_0="a", variant_name_1="b", variant_name_2="c")
    )
    draft.remove_row(1)
    draft.add_row()
    assert [(r.key, r.name) for r in draft.rows] == [(0, "a"), (2, "c"), (3, "")]
    assert draft.name == "Subway"
    assert json.loads(draft.metadata())["next_key"] == 4


def test_row_limits():
    draft = RewardDraft(home_state="{}")
    draft.remove_row(0)
    assert len(draft.rows) == 1
    for _ in range(MAX_VARIANTS + 5):
        draft.add_row()
    assert len(draft.rows) == MAX_VARIANTS


def test_parse_locations():
    assert parse_locations([" Wanaka", "cromwell", "wanaka", ""]) == [
        ("Wanaka", ""),
        ("cromwell", ""),
    ]
    assert parse_locations([]) == []


def test_location_notes():
    notes = {
        "dunedin": "Main branch, Octagon",
        "wanaka": " near   the pier ",
        "cromwell": "unused",
    }
    parsed = parse_locations(["Dunedin", "Wanaka", "Cromwell"], notes)
    assert parsed == [
        ("Dunedin", "Main branch, Octagon"),
        ("Wanaka", "near the pier"),
        ("Cromwell", "unused"),
    ]
    with pytest.raises(LocationError) as caught:
        parse_locations(["Dunedin"], {"dunedin": "x" * 61})
    assert caught.value.block == note_block("Dunedin") == "loc_note|dunedin"
    with pytest.raises(LocationError) as caught:
        parse_locations(["x" * 31])
    assert caught.value.block == "locations"
    with pytest.raises(LocationError):
        parse_locations([f"L{i}" for i in range(11)])


def test_draft_reads_a_details_field_for_each_picked_location():
    meta = json.dumps({"reward_id": None, "state": "{}", "rows": [[0, None]], "next_key": 1})
    values = {
        "locations": {"location_select": {"selected_options": [{"value": "Wanaka"}]}},
        "loc_note|wanaka": {"value": {"value": " by the pier "}},
        "loc_note|cromwell": {"value": {"value": "left over from a deselected location"}},
    }
    draft = RewardDraft.from_view({"private_metadata": meta, "state": {"values": values}})
    assert draft.locations == ["Wanaka"] and draft.location_notes == {"wanaka": "by the pier"}


def test_parse_bonus():
    assert parse_bonus(" 25 ") == 25
    for bad in ("", "0", "-1", "1.5", "1001", "²"):
        with pytest.raises(ValueError):
            parse_bonus(bad)


def test_a_single_variety_needs_no_name():
    assert validate_variants([VariantRow(0, None, "", "20")]) == ([("", 20, None)], {})
    assert validate_variants([VariantRow(0, None, "", "x")])[1] == {
        "variant_cost_0": "Enter a whole number from 1 to 100000."
    }
    rows = [VariantRow(0, None, "", "5"), VariantRow(1, None, "", "6")]
    assert set(validate_variants(rows)[1]) == {"variant_name_0", "variant_name_1"}


def test_parse_limit_and_balance():
    from hitaco.forms import parse_balance, parse_limit

    assert parse_limit("") is None and parse_limit(" 0 ") == 0 and parse_limit("100") == 100
    for bad in ("101", "-1", "2.5", "five"):
        with pytest.raises(ValueError):
            parse_limit(bad)
    assert parse_balance("0") == 0 and parse_balance("1000000") == 1_000_000
    for bad in ("", "1000001", "-3", "x"):
        with pytest.raises(ValueError):
            parse_balance(bad)


def test_general_details_parse_and_limit():
    assert forms.parse_general_details("  All   Amigos sites ") == "All Amigos sites"
    with pytest.raises(forms.LocationError) as err:
        forms.parse_general_details("x" * (forms.MAX_LOCATION_NOTE + 1))
    assert err.value.block == forms.GENERAL_DETAILS_BLOCK
