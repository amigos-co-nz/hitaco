from ..db import Database
from ..slack_lookup import SlackLookup
from . import admin, bonus, giving, home, people, redemptions, users


def register_all(app, db: Database, lookup: SlackLookup) -> None:
    for module in (giving, bonus, home, redemptions, admin, people, users):
        module.register(app, db, lookup)
