"""Block Kit builders (App Home, modals, messages). No Slack API calls here."""

import json
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime

from slack_sdk.models.blocks import (
    ActionsBlock,
    Block,
    ButtonElement,
    ConfirmObject,
    ContainerBlock,
    ContextBlock,
    DividerBlock,
    ExternalDataMultiSelectElement,
    HeaderBlock,
    InputBlock,
    MarkdownTextObject,
    NumberInputElement,
    Option,
    PlainTextInputElement,
    PlainTextObject,
    RadioButtonsElement,
    SectionBlock,
    StaticSelectElement,
    UserSelectElement,
)
from slack_sdk.models.views import View

from . import audit, forms, leaderboard
from .config import ADMIN_DAILY_TACOS, DAILY_TACOS, MAX_BALANCE, MAX_DAILY_TACOS
from .db import AuditEntry, Database, Redemption, Reward

# Home views allow 100 blocks; these page sizes stay safely below that.
REWARDS_PER_PAGE = 15
REDEMPTIONS_PER_PAGE = 15
AUDIT_PER_PAGE = 20
USERS_PER_PAGE = 20
LIST_CAP = 15  # admins or handlers shown with a Remove button each
USER_SORTS = {
    "name": "Name (A–Z)",
    "balance": "Most tacos to spend",
    "received": "Most received",
    "given": "Most given",
}
RANKS_PER_PAGE = 25
ALL_ACTIONS = "__all__"
EVERYONE = "__all__"
ALL_LOCATIONS = "__all__"
STATUS_FILTERS = {"all": "All rewards", "visible": "Visible only", "hidden": "Hidden only"}
MAX_SEARCH = 50
REWARD_SEARCH_HINT = "Search by name, description or price."


@dataclass(frozen=True)
class HomeState:
    """Which screen a user is looking at; round-trips via private_metadata."""

    screen: str = "rewards"  # rewards | leaderboard | manage | redemptions | audit
    page: int = 0
    search: str = ""  # rewards and manage screens
    # Identifies the search box. A new value gives an empty box; keeping it leaves
    # what's being typed alone.
    search_nonce: int = field(default_factory=time.time_ns)
    manage_status: str = "all"
    manage_location: str | None = None
    audit_action: str | None = None
    audit_user: str | None = None
    lb_board: str = "given"  # full leaderboard
    lb_period: str = "month"
    home_board: str = "given"  # the leaderboard on the home page
    home_period: str = "month"
    users_sort: str = "name"

    def dump(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def load(cls, raw: str | None) -> "HomeState":
        try:
            return cls(**json.loads(raw or "{}"))
        except (ValueError, TypeError):
            return cls()


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def item_text(reward_name: str, variant_name: str) -> str:
    """Escaped "Reward (Variety)"; a reward with a single unnamed variety is just "Reward"."""
    return escape(reward_name) + (f" ({escape(variant_name)})" if variant_name else "")


def _slack_date(sqlite_utc: str | None) -> str:
    """Render in each viewer's own timezone ("" for a time that was never set)."""
    if not sqlite_utc:
        return ""
    unix = int(datetime.fromisoformat(sqlite_utc).replace(tzinfo=UTC).timestamp())
    return f"<!date^{unix}^{{date_short_pretty}} at {{time}}|{sqlite_utc} UTC>"


def _plain(text: str) -> PlainTextObject:
    return PlainTextObject(text=text)


def _section(
    text: str, accessory: ButtonElement | StaticSelectElement | None = None
) -> SectionBlock:
    return SectionBlock(text=MarkdownTextObject(text=text), accessory=accessory)


def _context(text: str) -> ContextBlock:
    return ContextBlock(elements=[MarkdownTextObject(text=text)])


def _button(label: str, action_id: str, value: object = "go", **kwargs) -> ButtonElement:
    return ButtonElement(text=label[:75], action_id=action_id, value=str(value), **kwargs)


def _container(title: str, children: list[Block]) -> ContainerBlock:
    return ContainerBlock(title=title[:150], child_blocks=children, width="full")


def _pager(page: int, total: int, per_page: int) -> list[Block]:
    buttons = []
    if page > 0:
        buttons.append(_button("← Previous page", "page_prev", page - 1))
    if (page + 1) * per_page < total:
        buttons.append(_button("Next page →", "page_next", page + 1))
    return [ActionsBlock(elements=buttons)] if buttons else []


def _clamp(page: int, total: int, per_page: int) -> int:
    return max(0, min(page, (total - 1) // per_page))


def _select(action_id: str, choices: dict[str, str], current: str) -> StaticSelectElement:
    """`choices` maps value to label; an unknown `current` selects the first."""
    options = [Option(value=v, text=_plain(label[:75])) for v, label in list(choices.items())[:100]]
    selected = next((o for o in options if o.value == current), options[0])
    return StaticSelectElement(action_id=action_id, options=options, initial_option=selected)


def _search(screen: str, query: str, nonce: int, subtitle: str) -> list[Block]:
    element = PlainTextInputElement(
        action_id=f"search_{screen}",
        initial_value=query or None,
        max_length=MAX_SEARCH,
        dispatch_action_config={"trigger_actions_on": ["on_enter_pressed", "on_character_entered"]},
    )
    blocks: list[Block] = [
        InputBlock(
            block_id=f"search|{screen}|{nonce}",
            label="🔍 Search",
            element=element,
            dispatch_action=True,
            optional=True,
            hint=subtitle,
        )
    ]
    if query:
        blocks.append(ActionsBlock(elements=[_button("Clear search", f"clear_search_{screen}")]))
    return blocks


def _home(blocks: list[Block], state: HomeState) -> View:
    return View(type="home", blocks=blocks, private_metadata=state.dump())


# ---- App Home screens --------------------------------------------------


def rewards_home(
    db: Database,
    user_id: str,
    state: HomeState,
    is_admin: bool,
    now: float,
    daily_limit: int,
) -> View:
    blocks: list[Block] = []
    if is_admin:
        pending = db.count_redemptions("pending")
        blocks += [
            HeaderBlock(text="Admin"),
            ActionsBlock(
                elements=[
                    _button("Manage rewards", "nav_manage"),
                    _button(f"Redemptions ({pending} pending)", "nav_redemptions"),
                    _button("Audit log", "nav_audit"),
                    _button("Users", "nav_users"),
                ]
            ),
            DividerBlock(),
        ]

    blocks += _stats(db, user_id, now, daily_limit)
    blocks += _leaderboard(db, user_id, state, now)
    blocks += _my_pending(db, user_id)
    blocks += [
        HeaderBlock(text="🌮 Rewards"),
        _section(f"You have *{db.balance(user_id)}* tacos to spend."),
    ]

    rewards = db.list_rewards()
    locations = db.list_locations()
    preference = db.location_preference(user_id)
    location = next(
        (n for n in locations if preference and n.casefold() == preference.casefold()), None
    )
    if rewards:
        blocks += _search("rewards", state.search, state.search_nonce, REWARD_SEARCH_HINT)
        blocks += _location_filter(locations, location, is_admin)
        blocks.append(DividerBlock())

    if location:
        rewards = db.list_rewards(location=location)
    shown = [r for r in rewards if forms.matches_search(r, state.search)]
    page = _clamp(state.page, len(shown), REWARDS_PER_PAGE)
    if not shown:
        empty = "No rewards match." if state.search else "No rewards yet. Check back soon."
        blocks.append(_section(f"_{empty}_"))
    for reward in shown[page * REWARDS_PER_PAGE : (page + 1) * REWARDS_PER_PAGE]:
        blocks.append(_reward_card(reward))
    blocks += _pager(page, len(shown), REWARDS_PER_PAGE)

    kept = HomeState("rewards", page, state.search, state.search_nonce)
    kept = replace(kept, home_board=state.home_board, home_period=state.home_period)
    return _home(blocks, kept)


def _stats(db: Database, user_id: str, now: float, daily_limit: int) -> list[Block]:
    stats = db.user_stats(user_id)
    left = db.remaining_today(user_id, now, daily_limit)
    lines = [
        f"*{left}* of *{daily_limit}* tacos left to give today",
        f"All time given: *{stats['given']}* 🌮",
        f"All time received: *{stats['received']}* 🌮",
    ]
    return [
        HeaderBlock(text="📊 Your stats"),
        _section("\n".join(lines)),
        _context("Your daily tacos reset at 6am New Zealand time."),
        DividerBlock(),
    ]


def _ranked(
    rows: list[tuple[str, int]], start: int = 0, count: int | None = None
) -> list[tuple[int, str, int]]:
    """(rank, user, tacos) for a slice of a full ranking. Tied people share a rank."""
    totals = [total for _, total in rows]
    end = len(rows) if count is None else start + count
    return [(totals.index(total) + 1, user, total) for user, total in rows[start:end]]


def _rank_table(
    entries: list[tuple[int, str, int]], you: tuple[int | None, int] | None, user_id: str
) -> Block:
    """A leaderboard as a table. The viewer's own row, if they aren't listed, comes last in
    italics; an unranked viewer gets a dash."""
    header = [_text_cell("#"), _text_cell("Name"), _text_cell("Tacos")]
    body = [
        [_text_cell(str(rank)), _person_cell(user), _text_cell(f"{total} 🌮")]
        for rank, user, total in entries
    ]
    if you is not None:
        rank, total = you
        italic = {"style": {"italic": True}}
        own = {"type": "text", "text": " (you)", **italic}
        body.append(
            [
                _text_cell("–" if rank is None else str(rank)),
                _person_cell(user_id, own),
                _text_cell(f"{total} 🌮"),
            ]
        )
    settings = [{"align": "right"}, {"align": "left"}, {"align": "right"}]
    return TableBlock(rows=[header, *body], column_settings=settings)


def _leaderboard(db: Database, user_id: str, state: HomeState, now: float) -> list[Block]:
    """One top-5 table on the home page, with a board and a time-frame selector."""
    boards = {"given": "Given", "received": "Received"}
    periods = {p: leaderboard.PERIODS[p] for p in leaderboard.HOME_PERIODS}
    board = state.home_board if state.home_board in boards else "given"
    period = state.home_period if state.home_period in periods else leaderboard.DEFAULT_PERIOD
    rows = db.leaderboard(board, period, now)
    # An empty board has no "you" row.
    own = None
    if rows and user_id not in (user for user, _ in rows):
        own = db.leaderboard_rank(board, period, now, user_id)
    return [
        HeaderBlock(text="🏆 Leaderboard"),
        ActionsBlock(
            elements=[
                _select("home_board", boards, board),
                _select("home_period", periods, period),
            ]
        ),
        *_rank_listing(rows, rows, user_id, own),
        ActionsBlock(elements=[_button("View full leaderboard", "nav_leaderboard")]),
        DividerBlock(),
    ]


def _rank_listing(
    rows: list[tuple[str, int]],
    shown: list[tuple[str, int]],
    user_id: str,
    own: tuple[int, int] | None,
    start: int = 0,
) -> list[Block]:
    """The ranking (`shown` is a slice of `rows` starting at `start`) as a table. `own` is the
    viewer's rank when they aren't in the slice."""
    entries = _ranked(rows, start, len(shown))
    if not entries:
        return [_section("_No tacos in this period yet._")]
    you = None
    if rows and user_id not in (user for user, _ in shown):
        you = own if own is not None else (None, 0)
    return [_rank_table(entries, you, user_id)]


def leaderboard_home(db: Database, user_id: str, state: HomeState, now: float) -> View:
    board = state.lb_board if state.lb_board in leaderboard.FULL_BOARDS else "given"
    period = state.lb_period if state.lb_period in leaderboard.FULL_PERIODS else "month"
    periods = {p: leaderboard.PERIODS[p] for p in leaderboard.FULL_PERIODS}
    rows = db.leaderboard(board, period, now, limit=-1)
    page = _clamp(state.page, len(rows), RANKS_PER_PAGE)
    blocks: list[Block] = [
        ActionsBlock(elements=[_button("← Back", "nav_rewards")]),
        HeaderBlock(text="🏆 Full leaderboard"),
        ActionsBlock(
            elements=[
                _select("full_board", leaderboard.FULL_BOARDS, board),
                _select("full_period", periods, period),
            ]
        ),
        DividerBlock(),
    ]
    start = page * RANKS_PER_PAGE
    on_page = rows[start : start + RANKS_PER_PAGE]
    own = db.leaderboard_rank(board, period, now, user_id)
    blocks += _rank_listing(rows, on_page, user_id, own, start)
    blocks += _pager(page, len(rows), RANKS_PER_PAGE)
    return _home(blocks, HomeState("leaderboard", page, lb_board=board, lb_period=period))


def _my_pending(db: Database, user_id: str) -> list[Block]:
    """Nothing at all when there's nothing pending."""
    mine = db.list_redemptions(user_id=user_id, status="pending", limit=1000)
    if not mine:
        return []
    lines = [f"⏳ {item_text(r.reward_name, r.variant_name)} · {r.cost} 🌮" for r in mine[:10]]
    if len(mine) > 10:
        lines.append(f"_…and {len(mine) - 10} more_")
    return [HeaderBlock(text="Your pending rewards"), _section("\n".join(lines)), DividerBlock()]


def _location_filter(locations: list[str], selected: str | None, is_admin: bool) -> list[Block]:
    choices = {ALL_LOCATIONS: "All locations"} | {n: n for n in locations}
    blocks: list[Block] = [
        _section("📍 *Filter by location*"),
        ActionsBlock(elements=[_select("location_filter", choices, selected or ALL_LOCATIONS)]),
    ]
    if selected:
        blocks.append(
            _context("Rewards with no location are available everywhere, so they're shown too.")
        )
    if is_admin and not locations:
        blocks.append(
            _context("Add location tags under *Manage rewards → Edit* to fill this list.")
        )
    return blocks


def _reward_place(reward: Reward) -> str:
    if reward.locations:
        return "📍 " + ", ".join(escape(n) for n in reward.location_labels)
    return "📍 " + escape(reward.location_details) if reward.location_details else ""


def _reward_details(reward: Reward) -> list[str]:
    lines = []
    if reward.locations:
        lines.append("📍 " + ", ".join(escape(n) for n in reward.location_labels))
    elif reward.location_details:
        lines.append("📍 " + escape(reward.location_details))
    if reward.description:
        lines.append(escape(reward.description))
    return lines


def _reward_card(reward: Reward) -> ContainerBlock:
    place = _reward_place(reward)
    single = len(reward.variants) == 1
    buttons = ActionsBlock(
        elements=[
            _button(
                f"{v.cost} 🌮" if single else f"{v.name} · {v.cost} 🌮",
                f"redeem:{v.id}",
                v.id,
            )
            for v in reward.variants
        ]
    )
    children: list[Block] = []
    if reward.description:
        children.append(_section(escape(reward.description)))
    if place:
        children.append(_context(place))
    return _container(reward.name, [*children, buttons])


def _admin_tabs(current: str) -> ActionsBlock:
    """Home views have no real tabs, so the current screen's button is highlighted."""
    tabs = [
        ("manage", "Manage rewards"),
        ("redemptions", "Redemptions"),
        ("audit", "Audit log"),
        ("users", "Users"),
    ]
    return ActionsBlock(
        elements=[_button("← Back", "nav_rewards")]
        + [
            _button(label, f"nav_{screen}", style="primary" if screen == current else None)
            for screen, label in tabs
        ]
    )


def manage_home(db: Database, state: HomeState) -> View:
    locations = db.list_locations(include_hidden=True)
    status = state.manage_status if state.manage_status in STATUS_FILTERS else "all"
    location = state.manage_location
    if location not in locations:
        location = None

    rewards = db.list_rewards(include_hidden=True)
    if status != "all":
        rewards = [r for r in rewards if r.is_hidden == (status == "hidden")]
    if location:  # rewards with no tag are available everywhere
        rewards = [r for r in rewards if not r.locations or location in r.locations]
    rewards = [r for r in rewards if forms.matches_search(r, state.search)]
    page = _clamp(state.page, len(rewards), REWARDS_PER_PAGE)

    location_choices = {ALL_LOCATIONS: "All locations"}
    location_choices |= {n: n for n in locations}
    filters: list[StaticSelectElement | ButtonElement] = [
        _select("manage_status", STATUS_FILTERS, status),
        _select("manage_location", location_choices, location or ALL_LOCATIONS),
    ]
    if status != "all" or location:
        filters.append(_button("Clear filters", "manage_clear"))
    blocks: list[Block] = [
        _admin_tabs("manage"),
        HeaderBlock(text="Manage rewards"),
        ActionsBlock(elements=[_button("Add reward", "reward_add", style="primary")]),
        *_search("manage", state.search, state.search_nonce, REWARD_SEARCH_HINT),
        ActionsBlock(elements=filters),
        _context(f"{len(rewards)} {'reward' if len(rewards) == 1 else 'rewards'} shown"),
    ]
    for reward in rewards[page * REWARDS_PER_PAGE : (page + 1) * REWARDS_PER_PAGE]:
        varieties = " · ".join(
            f"{escape(v.name)}: {v.cost} 🌮" if v.name else f"{v.cost} 🌮" for v in reward.variants
        )
        title = f"{reward.name} (hidden)" if reward.is_hidden else reward.name
        details = "\n".join([*_reward_details(reward), varieties])
        confirm = ConfirmObject(
            title="Remove reward?",
            text="It disappears for everyone. Redemption history is kept.",
            confirm="Remove",
            deny="Cancel",
        )
        actions = ActionsBlock(
            elements=[
                _button("Edit", "reward_edit", reward.id),
                _button("Unhide" if reward.is_hidden else "Hide", "reward_toggle", reward.id),
                _button("Remove", "reward_remove", reward.id, style="danger", confirm=confirm),
            ]
        )
        blocks.append(_container(title, [_section(details), actions]))
    blocks += _pager(page, len(rewards), REWARDS_PER_PAGE)
    kept = HomeState(
        "manage",
        page,
        state.search,
        state.search_nonce,
        manage_status=status,
        manage_location=location,
    )
    return _home(blocks, kept)


def redemptions_home(db: Database, state: HomeState, names: dict[str, str]) -> View:
    """`names` maps user ID to display name, so people can be searched by name."""
    query = state.search.strip().casefold()
    people = [u for u, n in names.items() if query and query in n.casefold()]
    total = db.count_matching_redemptions(query, people)
    page = _clamp(state.page, total, REDEMPTIONS_PER_PAGE)
    rows = db.search_redemptions(query, people, REDEMPTIONS_PER_PAGE, page * REDEMPTIONS_PER_PAGE)
    pending = db.count_redemptions("pending")
    blocks: list[Block] = [
        _admin_tabs("redemptions"),
        DividerBlock(),
        HeaderBlock(text="Redemptions"),
        *_search(
            "redemptions",
            state.search,
            state.search_nonce,
            "Search by person, reward, or request note.",
        ),
        _context(
            f"{total} {'redemption' if total == 1 else 'redemptions'} "
            + ("found" if query else f"in total, {pending} pending")
        ),
        DividerBlock(),
    ]
    if not rows:
        blocks.append(_section("_No redemptions match._" if query else "_Nothing waiting._"))
    heading = None
    for r in rows:
        group = "Pending" if r.status == "pending" else "Completed and refunded"
        if group != heading:
            heading = group
            blocks.append(_context(f"*{group}*"))
        blocks.append(_section(_redemption_text(r)))
        if r.status == "pending":
            buttons = [
                _button("Mark complete", "redemption_complete", r.id, style="primary"),
                _refund_button(r.id),
            ]
        elif r.status == "complete":
            buttons = [_button("Reopen", "redemption_reopen", r.id), _refund_button(r.id)]
        else:
            buttons = []
        if buttons:
            blocks.append(ActionsBlock(elements=buttons))
    if pager := _pager(page, total, REDEMPTIONS_PER_PAGE):
        blocks += [DividerBlock(), *pager]
    return _home(blocks, HomeState("redemptions", page, state.search, state.search_nonce))


def _refund_button(redemption_id: int) -> ButtonElement:
    return _button("Refund / cancel", "redemption_refund", redemption_id, style="danger")


def audit_home(db: Database, state: HomeState, admins: dict[str, str]) -> View:
    """`admins` maps user ID to label: current and former admins offered in the filter."""
    selected = state.audit_action if state.audit_action in audit.SHOWN else None
    actor = state.audit_user if state.audit_user in admins else None
    total = db.count_audit(selected, actor, audit.HIDDEN)
    page = _clamp(state.page, total, AUDIT_PER_PAGE)

    # Entries from the old admin-channel days only matter if there are any.
    old = [k for k in audit.LEGACY if k != selected and not db.count_audit(k)]
    actions = {ALL_ACTIONS: "All actions"}
    actions |= {k: label for k, (label, _) in audit.SHOWN.items() if k not in old}
    by_name = sorted(admins.items(), key=lambda item: item[1].casefold())
    people = {EVERYONE: "Everyone"} | dict(by_name)
    filters = [
        _select("audit_filter", actions, selected or ALL_ACTIONS),
        _select("audit_user", people, actor or EVERYONE),
    ]
    blocks: list[Block] = [
        _admin_tabs("audit"),
        DividerBlock(),
        HeaderBlock(text="Audit log"),
        ActionsBlock(elements=filters),
        _context(f"{total} {'entry' if total == 1 else 'entries'}, newest first"),
        DividerBlock(),
    ]
    if not total:
        blocks.append(_section("_Nothing recorded yet._"))
    entries = db.list_audit(selected, AUDIT_PER_PAGE, page * AUDIT_PER_PAGE, actor, audit.HIDDEN)
    for entry in entries:
        children = [_section(_audit_text(entry)), _context(_slack_date(entry.created_at))]
        blocks.append(_container(audit.TITLES[entry.action], children))
    if pager := _pager(page, total, AUDIT_PER_PAGE):
        blocks += [DividerBlock(), *pager]
    return _home(blocks, HomeState("audit", page, audit_action=selected, audit_user=actor))


class TableBlock(Block):
    """Slack's table block. Documented for messages; whether Home tabs accept it is not."""

    type = "table"
    attributes = {"block_id", "type", "rows", "column_settings"}

    def __init__(self, *, rows: list, column_settings: list | None = None, **others) -> None:
        super().__init__(type=self.type, **others)
        self.rows = rows
        self.column_settings = column_settings


def _text_cell(text: str) -> dict:
    return {"type": "raw_text", "text": text or " "}


def _person_cell(user_id: str, suffix: dict | None = None) -> dict:
    mention = {"type": "user", "user_id": user_id}
    elements = [mention] + ([suffix] if suffix else [])
    return {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": elements}]}


def _grid(
    headers: tuple[str, ...],
    rows: list[tuple],
    person: int | None = None,
    right: tuple[int, ...] = (),
) -> Block:
    """A table. `person` is the column holding a user ID; `right` are right-aligned columns."""
    header = [_text_cell(h) for h in headers]
    body = [
        [_person_cell(c) if i == person else _text_cell(c) for i, c in enumerate(r)] for r in rows
    ]
    settings = [{"align": "right" if i in right else "left"} for i in range(len(headers))]
    return TableBlock(rows=[header, *body], column_settings=settings)


def users_home(
    db: Database,
    state: HomeState,
    names: dict[str, str],
    workspace_admins: set[str],
) -> View:
    """`names` maps every active person to a display name. Tables can't hold buttons, so
    people are added and removed with selectors under them."""

    def by_name(user_id: str) -> str:
        return names.get(user_id, user_id).casefold()

    def adder(kind: str, prompt: str) -> ActionsBlock:
        # A new block ID empties a selector after each use.
        picker = UserSelectElement(action_id=f"{kind}_add", placeholder=_plain(prompt))
        return ActionsBlock(block_id=f"{kind}_add|{state.search_nonce}", elements=[picker])

    def remover(kind: str, user_ids: list[str]) -> list[Block]:
        if not user_ids:
            return []
        options = [
            Option(value=u, text=_plain(names.get(u, u)[:75]))
            for u in sorted(user_ids, key=by_name)
        ][:100]
        confirm = ConfirmObject(
            title=f"Remove {kind}?",
            text=f"They will no longer be a {kind}.",
            confirm="Remove",
            deny="Cancel",
        )
        picker = StaticSelectElement(
            action_id=f"{kind}_remove",
            options=options,
            placeholder=_plain(f"Remove a {kind}…"),
            confirm=confirm,
        )
        return [ActionsBlock(block_id=f"{kind}_remove|{state.search_nonce}", elements=[picker])]

    locked = sorted(workspace_admins, key=by_name)
    added = sorted(
        (u for u, on in db.admin_roster().items() if on and u not in workspace_admins),
        key=by_name,
    )
    handler_map = db.handlers()
    handlers = sorted(handler_map, key=by_name)

    admin_rows = [(u, "Workspace admin (can't be removed)") for u in locked[:LIST_CAP]]
    admin_rows += [(u, "Added in HiTaco") for u in added[: max(LIST_CAP - len(admin_rows), 0)]]
    hidden = len(locked) + len(added) - len(admin_rows)
    blocks: list[Block] = [
        _admin_tabs("users"),
        HeaderBlock(text="Users"),
        ActionsBlock(elements=[_button("Give bonus tacos", "bonus_open", style="primary")]),
        DividerBlock(),
        HeaderBlock(text="Admins"),
        _grid(("Name", "Role"), admin_rows, person=0),
    ]
    if hidden > 0:
        blocks.append(_context(f"…and {hidden} more"))
    blocks += [adder("admin", "Add an admin…"), *remover("admin", added)]
    blocks += [DividerBlock(), HeaderBlock(text="Redemption handlers")]
    if not handlers:
        blocks.append(
            TableBlock(
                rows=[
                    [_text_cell("Name"), _text_cell("Locations")],
                    [_text_cell("(none yet)"), _text_cell("-")],
                ]
            )
        )
    else:
        shown = [
            (u, ", ".join(handler_map[u]) or "All locations (global)") for u in handlers[:LIST_CAP]
        ]
        blocks.append(_grid(("Name", "Locations"), shown, person=0))
        if len(handlers) > LIST_CAP:
            blocks.append(_context(f"…and {len(handlers) - LIST_CAP} more"))
    blocks.append(
        _context(
            "Handlers are messaged about new redemptions. A handler with no locations is global "
            "and hears about every redemption; one with locations only hears about rewards "
            "tagged with them. If nobody fits, every admin is messaged."
        )
    )
    blocks.append(ActionsBlock(elements=[_button("Add / edit handler", "handler_add_open")]))
    blocks += remover("handler", handlers)
    blocks += [DividerBlock(), HeaderBlock(text="All users")]

    sort = state.users_sort if state.users_sort in USER_SORTS else "name"
    totals = db.user_totals()
    empty = {"balance": 0, "received": 0, "given": 0}

    def order(user_id: str):
        if sort == "name":
            return (by_name(user_id), user_id)
        return (-totals.get(user_id, empty)[sort], by_name(user_id), user_id)

    query = state.search.strip().casefold()
    matching = [u for u in names if not query or query in by_name(u) or query in u.casefold()]
    people = sorted(matching, key=order)
    page = _clamp(state.page, len(people), USERS_PER_PAGE)
    start = page * USERS_PER_PAGE
    customs = db.custom_limits()
    admin_set = workspace_admins | {u for u, on in db.admin_roster().items() if on}

    def limit_text(user_id: str) -> str:
        if user_id in customs:
            return f"{customs[user_id]}*"
        return str(ADMIN_DAILY_TACOS if user_id in admin_set else DAILY_TACOS)

    rows = [
        (
            str(number),
            user_id,
            *(str(totals.get(user_id, empty)[k]) for k in ("balance", "received", "given")),
            limit_text(user_id),
        )
        for number, user_id in enumerate(people[start : start + USERS_PER_PAGE], start=start + 1)
    ]
    count = f"{len(people)} {'person' if len(people) == 1 else 'people'}"
    if query:
        count += f" matching “{escape(state.search.strip())}”"
    blocks += [
        *_search("users", state.search, state.search_nonce, "Search by the person's name."),
        ActionsBlock(elements=[_select("users_sort", USER_SORTS, sort)]),
        _context(count + " · * = custom daily limit"),
        ActionsBlock(
            block_id=f"user_edit|{state.search_nonce}",
            elements=[
                UserSelectElement(
                    action_id="user_edit",
                    placeholder=_plain("Edit user…"),
                )
            ],
        ),
    ]
    headers = ("#", "Name", "To spend", "Received", "Given", "Daily limit")
    if rows:
        blocks.append(_grid(headers, rows, person=1, right=(0, 2, 3, 4, 5)))
    else:
        blocks.append(_section("_Nobody._"))
    blocks += _pager(page, len(people), USERS_PER_PAGE)
    return _home(blocks, replace(state, screen="users", page=page, users_sort=sort))


def _audit_text(entry: AuditEntry) -> str:
    _, phrase = audit.ACTIONS[entry.action]
    text = f"<@{entry.actor_id}> {phrase.format(target=f'<@{entry.target_user_id}>')}"
    if entry.action == "admin_joined" and entry.target_user_id:
        text += f" by <@{entry.target_user_id}>"
    if entry.details:
        text += "\n" + escape(entry.details)
    return text if len(text) <= 3000 else text[:2999] + "…"


# ---- redemptions -------------------------------------------------------


def _redemption_text(r: Redemption) -> str:
    left = "" if r.user_active else " _(deactivated)_"
    lines = [
        f"*#{r.id}* <@{r.user_id}>{left} redeemed *{item_text(r.reward_name, r.variant_name)}* "
        f"for {r.cost} 🌮",
        _slack_date(r.created_at),
    ]
    if r.note:
        lines.append(f"Note: {escape(r.note)}")
    if r.status == "complete":
        lines.append(f"✅ Complete, by <@{r.completed_by}> {_slack_date(r.completed_at)}")
    elif r.status == "refunded":
        lines.append(f"↩️ Refunded, by <@{r.refunded_by}> {_slack_date(r.refunded_at)}")
        lines.append(f"Reason: {escape(r.refund_reason)}")
    else:
        lines.append("⏳ Pending")
    return "\n".join(lines)


# ---- modals ------------------------------------------------------------


def _modal(title: str, blocks: list[Block], **kwargs) -> View:
    kwargs.setdefault("close", "Close")
    return View(type="modal", title=title[:24], blocks=blocks, **kwargs)


def notice_modal(title: str, text: str) -> View:
    return _modal(title, [_section(text)])


def redeem_modal(item, variant_id: int, balance: int, home_state: str = "") -> View:
    summary = (
        f"*{item_text(item['reward_name'], item['variant_name'])}*\n"
        f"Cost: {item['cost']} 🌮 · Your balance: {balance} 🌮"
    )
    if balance < item["cost"]:
        return notice_modal("Not enough tacos", summary + "\n\nKeep up the good work!")
    note = InputBlock(
        block_id="note",
        label="Note for the admins",
        optional=True,
        element=PlainTextInputElement(action_id="value", max_length=300),
    )
    return _modal(
        "Redeem reward",
        [_section(summary), note],
        callback_id="redeem_submit",
        submit="Redeem",
        close="Cancel",
        private_metadata=json.dumps(
            {"variant_id": variant_id, "cost": item["cost"], "state": home_state}
        ),
    )


def reward_modal(draft: forms.RewardDraft) -> View:
    def text_field(
        block_id, label, value, *, optional=False, hint=None, placeholder=None, **kwargs
    ):
        element = PlainTextInputElement(
            action_id="value",
            initial_value=value or None,
            placeholder=_plain(placeholder) if placeholder else None,
            **kwargs,
        )
        return InputBlock(
            block_id=block_id, label=label, element=element, optional=optional, hint=hint
        )

    blocks: list[Block] = [
        text_field("name", "Name", draft.name, max_length=forms.MAX_NAME),
        text_field(
            "description",
            "Description",
            draft.description,
            optional=True,
            multiline=True,
            max_length=forms.MAX_DESCRIPTION,
        ),
        InputBlock(
            block_id="locations",
            label="Locations",
            optional=True,
            element=_location_picker(draft.locations),
            dispatch_action=True,  # a details field appears for each location picked
            hint="Type to search, or type a new location to add it. "
            "Leave empty if the reward is available everywhere.",
        ),
        HeaderBlock(text="Location details"),
        _context(
            "Shown beside the locations, to say which branches or sites the reward applies to."
        ),
    ]
    if draft.locations:
        blocks += [
            text_field(
                forms.note_block(name),
                f"{name} location details",
                draft.location_notes.get(name.casefold(), ""),
                optional=True,
                max_length=forms.MAX_LOCATION_NOTE,
            )
            for name in draft.locations
        ]
    else:
        blocks.append(
            text_field(
                forms.GENERAL_DETAILS_BLOCK,
                "Location details",
                draft.location_details,
                optional=True,
                max_length=forms.MAX_LOCATION_NOTE,
                placeholder="e.g. All Amigos sites",
            )
        )
    if len(draft.rows) > 1:
        blocks.append(HeaderBlock(text="Varieties"))
    several = len(draft.rows) > 1
    for number, row in enumerate(draft.rows, start=1):
        cost = NumberInputElement(
            action_id="value",
            is_decimal_allowed=False,
            initial_value=row.cost or None,
            min_value="1",
            max_value=str(forms.MAX_COST),
        )
        if several:  # a single variety is just the reward itself, so it has no name
            blocks.append(
                text_field(
                    row.name_block,
                    f"Variety {number}: name",
                    row.name,
                    max_length=forms.MAX_VARIANT_NAME,
                )
            )
        blocks.append(
            InputBlock(
                block_id=row.cost_block,
                label=f"Variety {number}: taco cost" if several else "Taco cost",
                element=cost,
            )
        )
        if several:
            remove = _button(f"Remove variety {number}", "variant_remove", row.key, style="danger")
            blocks.append(ActionsBlock(elements=[remove]))
        blocks.append(DividerBlock())

    if len(draft.rows) < forms.MAX_VARIANTS:
        blocks.append(ActionsBlock(elements=[_button("+ Add variety", "variant_add")]))
    return _modal(
        "Edit reward" if draft.reward_id else "Add reward",
        blocks,
        callback_id="reward_submit",
        submit="Save",
        close="Cancel",
        private_metadata=draft.metadata(),
    )


def refund_modal(r: Redemption, state: HomeState) -> View:
    no = Option(value="no", text=_plain("No"))
    yes = Option(value="yes", text=_plain("Yes, hide it"))
    blocks: list[Block] = [
        _section(
            f"Refund *#{r.id}* {item_text(r.reward_name, r.variant_name)} and return "
            f"{r.cost} 🌮 to <@{r.user_id}>? This can't be undone."
        ),
        InputBlock(
            block_id="reason",
            label="Reason (the person will see this)",
            element=PlainTextInputElement(
                action_id="value", multiline=True, max_length=forms.MAX_REASON
            ),
        ),
        InputBlock(
            block_id="hide",
            label="Do you want to hide this reward for the time being?",
            element=RadioButtonsElement(action_id="value", options=[no, yes], initial_option=no),
            hint="A hidden reward stays hidden until an admin unhides it under Manage rewards.",
        ),
    ]
    return _modal(
        "Refund redemption",
        blocks,
        callback_id="refund_submit",
        submit="Refund",
        close="Cancel",
        private_metadata=json.dumps({"id": r.id, "state": state.dump()}),
    )


def bonus_modal(home_state: str = "") -> View:
    """`home_state` is the screen to return to afterwards."""
    blocks = [
        InputBlock(
            block_id="recipient",
            label="Who gets them?",
            element=UserSelectElement(action_id="value"),
        ),
        InputBlock(
            block_id="quantity",
            label="How many tacos?",
            element=PlainTextInputElement(action_id="value", max_length=4),
        ),
        InputBlock(
            block_id="reason",
            label="Reason (the recipient will see this)",
            optional=True,
            element=PlainTextInputElement(action_id="value", max_length=forms.MAX_REASON),
        ),
        _context("Bonus tacos don't use anyone's daily allowance."),
    ]
    return _modal(
        "Give bonus tacos",
        blocks,
        callback_id="bonus_submit",
        submit="Give",
        close="Cancel",
        private_metadata=home_state,
    )


def location_option(name: str, new: bool = False) -> Option:
    name = name.strip()[:60]
    return Option(value=name, text=_plain(f"{name} (new)" if new else name))


def _location_picker(selected: list[str] | None = None) -> ExternalDataMultiSelectElement:
    """Multi-select searched live (see the `location_select` options handler); typing a name
    nobody has used offers it as a new location."""
    return ExternalDataMultiSelectElement(
        action_id="location_select",
        placeholder=_plain("All locations"),
        min_query_length=0,
        initial_options=[location_option(x) for x in selected or []] or None,
    )


def handler_modal(
    home_state: str, user_id: str | None = None, locations: list[str] | None = None
) -> View:
    """Add or edit a handler. Picking someone who already is one fills in their locations
    (the person selector reloads the modal). The locations selector is searched live, so
    new locations can be typed in."""
    person = UserSelectElement(
        action_id="handler_person", placeholder=_plain("Pick a person"), initial_user=user_id
    )
    picker = _location_picker(locations)
    blocks: list[Block] = [
        InputBlock(
            block_id="person",
            label="User",
            element=person,
            dispatch_action=True,
            hint="Pick an existing handler to edit their locations.",
        ),
        InputBlock(
            block_id="locations",
            label="Locations",
            optional=True,
            element=picker,
            hint="Type to search, or type a new location to add it. "
            "Leave empty for a global handler who hears about every redemption.",
        ),
        _context("Saved changes are recorded in the audit log."),
    ]
    return _modal(
        "Add / edit handler",
        blocks,
        callback_id="handler_add_submit",
        submit="Save",
        close="Cancel",
        private_metadata=json.dumps({"state": home_state}),
    )


def user_edit_modal(
    user_id: str, balance: int, custom: int | None, default: int, home_state: str
) -> View:
    limit = NumberInputElement(
        action_id="value",
        is_decimal_allowed=False,
        initial_value=None if custom is None else str(custom),
        min_value="0",
        max_value=str(MAX_DAILY_TACOS),
    )
    spend = NumberInputElement(
        action_id="value",
        is_decimal_allowed=False,
        initial_value=str(balance),
        min_value="0",
        max_value=str(MAX_BALANCE),
    )
    blocks: list[Block] = [
        _section(f"Editing <@{user_id}>"),
        InputBlock(
            block_id="limit",
            label="Daily giving limit",
            optional=True,
            element=limit,
            hint=f"Up to {MAX_DAILY_TACOS}. Leave empty for the default ({default}).",
        ),
        InputBlock(
            block_id="balance",
            label="Tacos to spend",
            element=spend,
            hint="Sets their balance to exactly this number.",
        ),
        InputBlock(
            block_id="reason",
            label="Reason",
            optional=True,
            element=PlainTextInputElement(action_id="value", max_length=forms.MAX_REASON),
        ),
        _context("Changes are recorded in the audit log."),
    ]
    return _modal(
        "Edit user",
        blocks,
        callback_id="user_edit_submit",
        submit="Save",
        close="Cancel",
        notify_on_close=True,
        private_metadata=json.dumps({"user": user_id, "state": home_state}),
    )
