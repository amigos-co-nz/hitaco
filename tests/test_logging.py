import asyncio
import logging
import os
import time
from datetime import datetime, timedelta

import pytest
from conftest import nz

from hitaco import logging_setup as ls
from hitaco.handlers import request_log


def record(created: float, msg: str = "hello") -> logging.LogRecord:
    r = logging.LogRecord("hitaco.t", logging.INFO, __file__, 1, msg, (), None)
    r.created = created
    return r


def test_formatter_uses_nz_time_with_offset_and_session():
    r = record(nz(2026, 12, 13, 9, 15, 2))
    r.session = "abc/def"
    line = ls.NZFormatter(ls.FORMAT).format(r)
    assert line.startswith("2026-12-13T09:15:02.000+13:00 INFO")
    assert "[abc/def] hitaco.t: hello" in line


def test_session_filter_stamps_current_session():
    f = ls.SessionFilter()
    r = record(time.time())
    f.filter(r)
    assert vars(r)["session"] == "-"
    token = ls.SESSION.set("s1/e1")
    try:
        f.filter(r)
        assert vars(r)["session"] == "s1/e1"
    finally:
        ls.SESSION.reset(token)


class Req:
    envelope_id = "0123456789abcdef"


class Client:
    session_id = "fedcba9876543210"


def test_tag_session_combines_connection_and_envelope():
    async def go():
        await ls.tag_session(Client(), Req())
        return ls.SESSION.get()

    assert asyncio.run(go()) == "fedcba98/01234567"


def test_tag_session_supports_async_session_id_and_missing_one():
    class AsyncClient:
        async def session_id(self):
            return "aaaabbbbcccc"

    async def go(client):
        await ls.tag_session(client, Req())
        return ls.SESSION.get()

    assert asyncio.run(go(AsyncClient())) == "aaaabbbb/01234567"
    assert asyncio.run(go(object())) == "01234567"


def test_request_log_gives_unsessioned_requests_an_id_and_cleans_up(caplog):
    seen = []

    async def nxt():
        seen.append(ls.SESSION.get())

    caplog.set_level(logging.INFO, logger="hitaco.requests")
    asyncio.run(request_log.log_requests({"type": "block_actions", "actions": [{}]}, nxt))
    assert seen[0] != "-" and len(seen[0]) == 8
    assert ls.SESSION.get() == "-"


def write(handler: ls.DailyNZFileHandler, created: float, text: str) -> None:
    handler.emit(record(created, text))
    handler.flush()


def test_rotates_at_nz_midnight_not_utc(tmp_path):
    path = tmp_path / "hitaco.log"
    handler = ls.DailyNZFileHandler(str(path), keep_days=30)
    handler.day = ls.nz_date(nz(2026, 12, 13, 12, 0))
    # 23:30 NZ on the 13th is still the 13th (it is the 13th 10:30 UTC)
    write(handler, nz(2026, 12, 13, 23, 30), "late")
    assert not (tmp_path / "hitaco.log.2026-12-13").exists()
    # 00:30 NZ on the 14th is the 13th in UTC but a new NZ day
    write(handler, nz(2026, 12, 14, 0, 30), "early")
    assert "late" in (tmp_path / "hitaco.log.2026-12-13").read_text()
    assert "early" in path.read_text() and "late" not in path.read_text()
    handler.close()


def test_restart_after_midnight_rotates_the_old_file(tmp_path):
    path = tmp_path / "hitaco.log"
    path.write_text("yesterday\n")
    yesterday = (datetime.now() - timedelta(days=1)).timestamp()
    os.utime(path, (yesterday, yesterday))
    handler = ls.DailyNZFileHandler(str(path))
    write(handler, time.time(), "today")
    rotated = [p.name for p in tmp_path.iterdir() if p.name != "hitaco.log"]
    assert len(rotated) == 1 and rotated[0].startswith("hitaco.log.20")
    assert "yesterday" in (tmp_path / rotated[0]).read_text()
    handler.close()


def test_old_files_are_pruned_but_not_other_files(tmp_path):
    for name in ("hitaco.log.2020-01-01", "hitaco.log.2999-01-01", "hitaco.log.notadate", "x.txt"):
        (tmp_path / name).write_text("x")
    handler = ls.DailyNZFileHandler(str(tmp_path / "hitaco.log"), keep_days=30)
    left = sorted(p.name for p in tmp_path.iterdir())
    assert "hitaco.log.2020-01-01" not in left
    assert {"hitaco.log.2999-01-01", "hitaco.log.notadate", "x.txt"} <= set(left)
    handler.close()


def test_keep_days_zero_keeps_everything(tmp_path):
    (tmp_path / "hitaco.log.2020-01-01").write_text("x")
    ls.DailyNZFileHandler(str(tmp_path / "hitaco.log"), keep_days=0).close()
    assert (tmp_path / "hitaco.log.2020-01-01").exists()


@pytest.fixture
def restore_logging():
    root = logging.getLogger()
    before = (root.handlers[:], root.level)
    yield
    for h in root.handlers:
        if h not in before[0]:
            h.close()
    root.handlers[:] = before[0]
    root.setLevel(before[1])


def test_level_comes_from_env_with_info_default(monkeypatch, restore_logging):
    monkeypatch.delenv("HITACO_LOG_LEVEL", raising=False)
    monkeypatch.setenv("HITACO_LOG_DIR", "")
    ls.configure_logging()
    assert logging.getLogger().level == logging.INFO
    monkeypatch.setenv("HITACO_LOG_LEVEL", "debug")
    ls.configure_logging()
    assert logging.getLogger().level == logging.DEBUG
    monkeypatch.setenv("HITACO_LOG_LEVEL", "nonsense")
    ls.configure_logging()
    assert logging.getLogger().level == logging.INFO


def test_log_dir_env_adds_a_daily_file_with_session(monkeypatch, tmp_path, restore_logging):
    monkeypatch.setenv("HITACO_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("HITACO_LOG_KEEP_DAYS", "7")
    ls.configure_logging()
    token = ls.SESSION.set("conn/env")
    try:
        logging.getLogger("hitaco.test").info("a gift")
    finally:
        ls.SESSION.reset(token)
    for h in logging.getLogger().handlers:
        h.flush()
    text = (tmp_path / "logs" / "hitaco.log").read_text()
    assert "[conn/env] hitaco.test: a gift" in text
    file_handler = next(
        h for h in logging.getLogger().handlers if isinstance(h, ls.DailyNZFileHandler)
    )
    assert file_handler.keep_days == 7


def test_unwritable_log_dir_falls_back_to_stderr(tmp_path, restore_logging):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    ls.configure_logging(log_dir=str(blocker / "sub"))  # cannot mkdir under a file
    assert not any(isinstance(h, ls.DailyNZFileHandler) for h in logging.getLogger().handlers)


def test_rotating_file_is_on_by_default(monkeypatch, tmp_path, restore_logging):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HITACO_LOG_DIR", raising=False)
    ls.configure_logging()
    logging.getLogger("hitaco.test").info("hello")
    for h in logging.getLogger().handlers:
        h.flush()
    assert "hello" in (tmp_path / "logs" / "hitaco.log").read_text()


def test_empty_log_dir_means_stderr_only(monkeypatch, tmp_path, restore_logging):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HITACO_LOG_DIR", "")
    ls.configure_logging()
    assert not (tmp_path / "logs").exists()
