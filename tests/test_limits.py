import asyncio

from hitaco.slack_lookup import SlackLookup


class Client:
    async def users_info(self, user):
        return {"user": {"id": user, "is_admin": user == "UWS"}}


def limit(db, user_id):
    return asyncio.run(SlackLookup(Client(), db).daily_limit(user_id))


def test_default_limits_depend_on_admin_status(db):
    assert limit(db, "UA") == 5
    assert limit(db, "UWS") == 10  # workspace admin
    db.add_admin("UA", "UWS")
    assert limit(db, "UA") == 10  # becomes an admin
    db.remove_admin("UA", "UWS")
    assert limit(db, "UA") == 5


def test_a_custom_limit_wins_over_the_admin_default(db):
    db.update_user("UWS", "UWS", daily_limit=3, balance=0, reason="")
    assert limit(db, "UWS") == 3
    db.update_user("UWS", "UWS", daily_limit=None, balance=0, reason="")
    assert limit(db, "UWS") == 10
