import asyncio
import contextlib
import logging
import time

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp
from slack_sdk.web.async_client import AsyncWebClient

from .config import ROLLOVER_HOUR, Settings
from .db import Database
from .handlers import register_all
from .handlers.notifications import remind_stale
from .handlers.request_log import log_error, log_requests
from .handlers.users import sync_users
from .logging_setup import configure_logging, connection_session, tag_session
from .resilience import (
    SHUTDOWN_GRACE,
    CatchUpRunner,
    connect_with_retry,
    connection_watchdog,
    install_signal_handlers,
    safety_net,
    shutdown,
)
from .selfcheck import StartupError, open_database, run_self_check
from .slack_lookup import SlackLookup
from .slack_retry import slack_retry_handlers
from .yearly import announce_if_due

SYNC_INTERVAL = 6 * 60 * 60
YEAR_END_CHECK_INTERVAL = 60
REMINDER_INTERVAL = 60 * 60
log = logging.getLogger("hitaco")


async def maintenance(client, db: Database, lookup: SlackLookup) -> None:
    while True:
        try:
            log.debug("Syncing users")
            await sync_users(client, db)
        except Exception:
            log.exception("Maintenance run failed")
        await asyncio.sleep(SYNC_INTERVAL)


async def year_end(client, db: Database, lookup: SlackLookup) -> None:
    while True:
        try:
            if await announce_if_due(client, db, lookup, time.time()):
                log.info("Year-end announcement posted")
        except Exception:
            log.exception("Year-end announcement failed; will retry")
        await asyncio.sleep(YEAR_END_CHECK_INTERVAL)


async def reminders(client, db: Database, lookup: SlackLookup, runner: CatchUpRunner) -> None:
    while True:
        try:
            # Without the app's home link a reminder would point nowhere; the runner learns it
            # later if Slack was unreachable at startup.
            if runner.identity is not None:
                await remind_stale(client, db, lookup, runner.identity.link, time.time())
        except Exception:
            log.exception("Redemption reminders failed; will retry")
        await asyncio.sleep(REMINDER_INTERVAL)


async def main() -> None:
    settings = Settings.from_env()
    try:
        db = open_database(settings.db_path)
    except StartupError as error:
        log.critical("Cannot start: %s", error)
        raise SystemExit(1) from error
    stop = asyncio.Event()
    install_signal_handlers(stop)
    client = AsyncWebClient(token=settings.bot_token, retry_handlers=slack_retry_handlers())
    app = AsyncApp(client=client)
    lookup = SlackLookup(app.client, db)
    app.middleware(log_requests)
    app.error(log_error)
    register_all(app, db, lookup)
    log.info("Database %s, daily rollover %02d:00", settings.db_path, ROLLOVER_HOUR)

    handler = AsyncSocketModeHandler(app, settings.app_token)
    tasks: list[asyncio.Task] = []
    try:
        try:
            check = await run_self_check(app.client, db, lookup)
        except StartupError as error:
            log.critical("Cannot start: %s", error)
            raise SystemExit(1) from error
        identity = check.identity
        link = identity.link if identity else ""
        if not link:
            log.warning("App home link unknown: redemption reminders are paused until known")

        # Before going live, so replayed gifts are counted in order and don't race new ones.
        runner = CatchUpRunner(app.client, db, lookup, identity)
        await runner.run("startup")

        # Runs before Bolt's own listener for each request, so everything logged while
        # handling it shares one session ID.
        handler.client.socket_mode_request_listeners.insert(0, tag_session)
        log.info("Connecting to Slack (Socket Mode)")
        if not await connect_with_retry(handler, stop):
            return
        log.info(
            "HiTaco is running (Socket Mode session %s)",
            await connection_session(handler.client) or "unknown",
        )
        tasks = [
            asyncio.create_task(maintenance(app.client, db, lookup)),
            asyncio.create_task(year_end(app.client, db, lookup)),
            asyncio.create_task(reminders(app.client, db, lookup, runner)),
            asyncio.create_task(connection_watchdog(handler, runner)),
            asyncio.create_task(safety_net(runner)),
        ]
        await stop.wait()
    finally:
        await shutdown(tasks, handler, db, SHUTDOWN_GRACE)


def run() -> None:
    configure_logging()
    log.info("HiTaco starting")
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
    log.info("HiTaco stopped")


if __name__ == "__main__":
    run()
