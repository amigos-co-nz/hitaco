import asyncio
import logging
import sqlite3
from pathlib import Path

import pytest
import yaml
from slack_sdk.errors import SlackApiError

from hitaco import selfcheck
from hitaco.selfcheck import REQUIRED_SCOPES, StartupError, run_self_check
from hitaco.slack_lookup import SlackLookup


class Response(dict):
    def __init__(self, data, headers=None):
        super().__init__(data)
        self.headers = headers or {}


def api_error(code: str) -> SlackApiError:
    error = SlackApiError(code, {"error": code})
    error.response = {"error": code}
    return error


class Client:
    def __init__(self, scopes=None, auth_error=None):
        self.scopes = REQUIRED_SCOPES if scopes is None else scopes
        self.auth_error = auth_error

    async def auth_test(self):
        if self.auth_error:
            raise self.auth_error
        return Response(
            {"team_id": "T1", "bot_id": "B1"}, {"x-oauth-scopes": ",".join(sorted(self.scopes))}
        )

    async def bots_info(self, bot):
        return Response({"bot": {"app_id": "A1"}})


class Lookup(SlackLookup):
    def __init__(self, channel="CT") -> None:
        self.channel = channel

    async def channel_id(self, name):
        if self.channel == "boom":
            raise RuntimeError("down")
        return self.channel


def run(db, client=None, lookup=None):
    return asyncio.run(run_self_check(client or Client(), db, lookup or Lookup()))


def test_everything_ok(db, caplog):
    caplog.set_level(logging.INFO, logger="hitaco.selfcheck")
    result = run(db)
    assert result.warnings == []
    assert result.identity and result.identity.link == (
        "https://slack.com/app_redirect?app=A1&team=T1&tab=home"
    )
    assert "Self-check passed: ready" in caplog.text


def test_missing_scopes_warn(db):
    result = run(db, Client(scopes={"chat:write"}))
    assert any("missing scopes" in w and "users:read" in w for w in result.warnings)


def test_not_in_tacos_warns(db):
    assert any("not in #tacos" in w for w in run(db, lookup=Lookup(channel=None)).warnings)  # type: ignore[arg-type]
    assert any("could not look up" in w for w in run(db, lookup=Lookup("boom")).warnings)


@pytest.mark.parametrize("code", ["invalid_auth", "token_revoked", "account_inactive"])
def test_a_rejected_token_is_fatal(db, code):
    with pytest.raises(StartupError, match=code):
        run(db, Client(auth_error=api_error(code)))


def test_slack_being_down_is_not_fatal(db):
    """An outage at startup must not crash-loop the service into systemd's start limit."""
    for error in (ConnectionError("no route"), api_error("ratelimited"), api_error("fatal_error")):
        result = run(db, Client(auth_error=error))
        assert result.identity is None and result.warnings


def test_unwritable_database_is_fatal(db):
    other = sqlite3.connect(db.conn.execute("PRAGMA database_list").fetchone()[2])
    other.execute("BEGIN IMMEDIATE")
    db.conn.execute("PRAGMA busy_timeout = 20")
    try:
        with pytest.raises(StartupError, match="not writable"):
            run(db)
    finally:
        other.execute("ROLLBACK")
        other.close()


def test_failed_integrity_check_is_fatal(db, monkeypatch):
    monkeypatch.setattr(db, "integrity_problems", lambda: ["row 3 missing from index x"])
    with pytest.raises(StartupError, match="integrity"):
        run(db)


def test_orphaned_rows_warn(db):
    db.conn.execute("PRAGMA foreign_keys = OFF")
    db.conn.execute(
        "INSERT INTO gifts (message_ts, giver_id, recipient_id, quantity, taco_day) "
        "VALUES ('1.0', 'UNKNOWN1', 'UNKNOWN2', 1, '2026-01-01')"
    )
    assert any("reference missing data" in w for w in run(db).warnings)


def test_required_scopes_match_the_manifest():
    manifest = yaml.safe_load((Path(__file__).parent.parent / "manifest.yaml").read_text())
    assert set(manifest["oauth_config"]["scopes"]["bot"]) == set(selfcheck.REQUIRED_SCOPES)


def test_database_is_healthy_and_has_a_busy_timeout(db):
    assert db.integrity_problems() == []
    assert db.foreign_key_problems() == []
    db.check_writable()
    assert db.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_unopenable_database_gives_a_clear_error(tmp_path):
    with pytest.raises(StartupError, match="HITACO_DB"):
        selfcheck.open_database(str(tmp_path / "no" / "such" / "folder" / "x.db"))


def test_home_link_is_a_web_link_that_works_in_a_browser():
    from hitaco.handlers.giving import home_link

    assert home_link("T1", "A1").startswith("https://")
