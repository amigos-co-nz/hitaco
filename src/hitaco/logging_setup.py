"""Logging configuration.

Environment variables:

- ``HITACO_LOG_LEVEL``: DEBUG, INFO, WARNING or ERROR (default INFO). INFO records what happened
  (gifts, redemptions, admin actions, background jobs, rate limits); DEBUG adds every request,
  search and screen publish.
- ``HITACO_LOG_DIR``: where to write ``hitaco.log`` (default ``logs``, relative to the working
  directory). The file is rotated every day at midnight New Zealand time to
  ``hitaco.log.YYYY-MM-DD``. Set it to an empty value to log to stderr only.
- ``HITACO_LOG_KEEP_DAYS``: how many rotated files to keep (default 30; 0 keeps them all).

Every line carries a session ID in brackets: ``<connection>/<envelope>`` for work started by
something a person did in Slack, taken from the Socket Mode connection, so all the lines for one
click, message or form submission can be found together. Background jobs show ``-``.

Message text, notes and refund reasons are never logged, and neither are tokens: only IDs,
counts and statuses.
"""

import contextlib
import glob
import inspect
import logging
import logging.handlers
import os
import sys
import uuid
from contextvars import ContextVar
from datetime import date, datetime, timedelta

from .config import TIMEZONE

FORMAT = "%(asctime)s %(levelname)-7s [%(session)s] %(name)s: %(message)s"
LOG_FILE = "hitaco.log"
DEFAULT_KEEP_DAYS = 30
DEFAULT_LOG_DIR = "logs"

SESSION: ContextVar[str] = ContextVar("hitaco_session", default="-")


def nz_date(timestamp: float) -> date:
    return datetime.fromtimestamp(timestamp, TIMEZONE).date()


class SessionFilter(logging.Filter):
    """Stamps every record with the session of the request being handled."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.session = SESSION.get()
        return True


class NZFormatter(logging.Formatter):
    """Timestamps in New Zealand time with the UTC offset, e.g. 2026-12-13T09:15:02.123+13:00."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return datetime.fromtimestamp(record.created, TIMEZONE).isoformat(timespec="milliseconds")


class DailyNZFileHandler(logging.handlers.BaseRotatingHandler):
    """Writes to `path`; on the first record of a new New Zealand day, renames the file to
    `path.YYYY-MM-DD` (the day it holds) and starts a fresh one. Files older than `keep_days`
    are deleted. Rotation follows NZ dates, including across daylight saving changes, and a
    restart doesn't lose track: the day is taken from the existing file's last write."""

    def __init__(self, path: str, keep_days: int = DEFAULT_KEEP_DAYS) -> None:
        super().__init__(path, mode="a", encoding="utf-8")
        self.keep_days = keep_days
        try:
            self.day = nz_date(os.path.getmtime(self.baseFilename))
        except OSError:
            self.day = nz_date(datetime.now().timestamp())
        self._prune()

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        return nz_date(record.created) != self.day

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None  # type: ignore[assignment]
        dated = f"{self.baseFilename}.{self.day.isoformat()}"
        if os.path.exists(self.baseFilename):
            if os.path.exists(dated):  # restarted more than once in a day that was rotated
                with open(self.baseFilename, "rb") as src, open(dated, "ab") as dst:
                    dst.write(src.read())
                os.remove(self.baseFilename)
            else:
                os.replace(self.baseFilename, dated)
        self.day = nz_date(datetime.now().timestamp())
        self._prune()
        self.stream = self._open()

    def _prune(self) -> None:
        if self.keep_days <= 0:
            return
        oldest = self.day - timedelta(days=self.keep_days)
        for name in glob.glob(f"{glob.escape(self.baseFilename)}.*"):
            suffix = name.rsplit(".", 1)[-1]
            with contextlib.suppress(ValueError, OSError):
                if date.fromisoformat(suffix) < oldest:
                    os.remove(name)


def new_session_id() -> str:
    return uuid.uuid4().hex[:8]


async def connection_session(client) -> str:
    """The Socket Mode connection's own session ID, if the library offers one, else ''."""
    try:
        value = getattr(client, "session_id", None)
        if callable(value):
            value = value()
        if inspect.isawaitable(value):
            value = await value
        return str(value)[:8] if value else ""
    except Exception:
        logging.getLogger("hitaco").debug("No Socket Mode session ID available", exc_info=True)
        return ""


async def tag_session(client, req) -> None:
    """A Socket Mode request listener, run before Bolt's own. Sets the session ID that every log
    line produced while handling this request will carry: connection session + envelope ID."""
    envelope = str(getattr(req, "envelope_id", "") or "")[:8]
    connection = await connection_session(client)
    parts = [p for p in (connection, envelope) if p]
    SESSION.set("/".join(parts) if parts else new_session_id())


def configure_logging(
    level: str | None = None, log_dir: str | None = None, keep_days: int | None = None
) -> None:
    name = (level or os.environ.get("HITACO_LOG_LEVEL") or "INFO").upper()
    numeric = logging.getLevelName(name)
    if not isinstance(numeric, int):
        numeric, name = logging.INFO, "INFO"
    log_dir = log_dir if log_dir is not None else os.environ.get("HITACO_LOG_DIR", DEFAULT_LOG_DIR)
    if keep_days is None:
        try:
            keep_days = int(os.environ.get("HITACO_LOG_KEEP_DAYS", DEFAULT_KEEP_DAYS))
        except ValueError:
            keep_days = DEFAULT_KEEP_DAYS

    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    problem = ""
    if log_dir:
        try:
            os.makedirs(log_dir, exist_ok=True)
            handlers.append(DailyNZFileHandler(os.path.join(log_dir, LOG_FILE), keep_days))
        except OSError as error:
            problem = f"Cannot write logs to {log_dir}: {error}"
    for handler in handlers:
        handler.setFormatter(NZFormatter(FORMAT))
        handler.addFilter(SessionFilter())
    logging.basicConfig(level=numeric, handlers=handlers, force=True)
    # The Slack and HTTP libraries are very chatty at DEBUG and can include payloads.
    for noisy in ("slack_bolt", "slack_sdk", "aiohttp", "asyncio"):
        logging.getLogger(noisy).setLevel(max(numeric, logging.INFO))
    root = logging.getLogger("hitaco")
    root.info(
        "Logging at %s%s",
        name,
        f", also to {log_dir}/{LOG_FILE} (daily at NZ midnight, keeping {keep_days} days)"
        if log_dir and not problem
        else "",
    )
    if problem:
        root.error(problem)
