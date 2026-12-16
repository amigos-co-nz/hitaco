import pytest

from hitaco.parser import parse_gifts

A, B, C, D = "<@UA>", "<@UB>", "<@UC>", "<@UD|dave>"
T = ":taco:"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"{A} {T}{T} {B} {C} {D} {T}", {"UA": 2, "UB": 1, "UC": 1, "UD": 1}),
        (f"{A} \U0001f32e\U0001f32e", {"UA": 2}),
        (f"great job {A} and {B} {T}", {"UA": 1, "UB": 1}),
        (f"{T}{T} {A}", {"UA": 2}),
        (f"{T} {A} {T}{T} {B}", {"UA": 1, "UB": 2}),
        (f"{T} great work {A} {T}", {"UA": 1}),
        (f"{A} {T} cc {B}", {"UA": 1}),
        (f"{A} {T} again {A} {T}", {"UA": 2}),
        (f"{A} {A} {T}", {"UA": 1}),
        (f"{A} thanks", {}),
        (f"{T}{T}", {}),
        (f"`{A} {T}`", {}),
        (f"```\n{A} {T}\n```", {}),
        (f"&gt; {A} {T}\nnice", {}),
        (f"&gt;&gt;&gt; old\n{A} {T}", {}),
        (f"&gt; quoted\n{A} {T}", {"UA": 1}),
    ],
)
def test_parse_gifts(text, expected):
    assert parse_gifts(text) == expected
