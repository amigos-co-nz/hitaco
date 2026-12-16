"""Work out who gets how many tacos from a Slack message.

Mentions followed by tacos form a group; everyone in the group gets that many:

    @alice :taco::taco: @bob @charlie @dave :taco:
    -> alice 2, bob 1, charlie 1, dave 1

Tacos-first messages (":taco::taco: @alice") work too. Code and quoted text are ignored.
"""

import re
from itertools import groupby

_TOKEN = re.compile(r"<@(?P<user>[UW][A-Z0-9]+)(?:\|[^>]*)?>|(?P<taco>:taco:|\U0001F32E)")
_CODE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
# Slack sends ">" as "&gt;". ">>>" quotes everything after it.
_BLOCK_QUOTE = re.compile(r"^(?:&gt;|>){3}.*", re.MULTILINE | re.DOTALL)
_LINE_QUOTE = re.compile(r"^(?:&gt;|>).*$", re.MULTILINE)


def parse_gifts(text: str) -> dict[str, int]:
    """Return {user_id: taco_count}. Repeated mentions across groups add up."""
    for pattern in (_CODE, _BLOCK_QUOTE, _LINE_QUOTE):
        text = pattern.sub(" ", text)

    tokens = [(m.lastgroup, m.group(m.lastgroup)) for m in _TOKEN.finditer(text) if m.lastgroup]
    runs = [(kind, [v for _, v in group]) for kind, group in groupby(tokens, key=lambda t: t[0])]
    if len(runs) < 2:
        return {}

    tacos_first = runs[0][0] == "taco" and runs[-1][0] == "user"
    gifts: dict[str, int] = {}
    for (first_kind, first), (_, second) in zip(runs, runs[1:], strict=False):
        if first_kind != ("taco" if tacos_first else "user"):
            continue
        users, tacos = (second, first) if tacos_first else (first, second)
        for user in dict.fromkeys(users):
            gifts[user] = gifts.get(user, 0) + len(tacos)
    return gifts
