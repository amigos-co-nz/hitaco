"""Staying correct through Slack outages and dropped connections.

Slack Socket Mode reconnects by itself, but anything posted in #tacos while the connection was
down is not delivered afterwards. So the app watches the connection and, whenever it comes back
(and every 15 minutes regardless, as a safety net), replays the channel since the last message it
handled. Replaying is safe to repeat: a message already recorded counts once."""

import asyncio
import contextlib
import logging
import signal

from .db import Database
from .handlers.catchup import catch_up
from .handlers.request_log import IN_FLIGHT
from .selfcheck import Identity, identify
from .slack_lookup import SlackLookup

log = logging.getLogger("hitaco.resilience")

WATCH_INTERVAL = 5.0  # seconds between connection checks
STILL_DOWN_EVERY = 60.0  # repeat the "still disconnected" warning this often
CATCHUP_INTERVAL = 15 * 60.0
CONNECT_RETRY_START = 5.0
CONNECT_RETRY_MAX = 60.0
SHUTDOWN_GRACE = 20.0  # seconds for running handlers to finish (TimeoutStopSec is 30)


class CatchUpRunner:
    """Runs catch-up one at a time, looking up the workspace and app IDs if startup couldn't."""

    def __init__(self, client, db: Database, lookup: SlackLookup, identity: Identity | None):
        self.client, self.db, self.lookup, self.identity = client, db, lookup, identity
        self._lock = asyncio.Lock()

    async def run(self, reason: str) -> int:
        if self._lock.locked():
            log.debug("Catch-up (%s) skipped: one is already running", reason)
            return 0
        async with self._lock:
            try:
                if self.identity is None:
                    self.identity, _ = await identify(self.client)
                replayed = await catch_up(
                    self.client, self.db, self.lookup, self.identity.team_id, self.identity.app_id
                )
            except Exception:
                log.exception("Catch-up (%s) failed; will retry", reason)
                return 0
            if replayed:
                log.warning("Catch-up (%s) recorded %d missed message(s)", reason, replayed)
            return replayed


async def sleep_or_stop(stop: asyncio.Event, seconds: float) -> bool:
    """Sleep, waking early if shutdown is requested. True if it is time to stop."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), seconds)
    return stop.is_set()


async def connect_with_retry(handler, stop: asyncio.Event) -> bool:
    """Open the Socket Mode connection, retrying with a growing pause if Slack is unreachable,
    so an outage at startup doesn't crash-loop the service. False if shutdown came first."""
    delay = CONNECT_RETRY_START
    while not stop.is_set():
        try:
            await handler.connect_async()
            return True
        except Exception as error:
            log.warning(
                "Cannot connect to Slack (%s); retrying in %.0f s", type(error).__name__, delay
            )
            if await sleep_or_stop(stop, delay):
                return False
            delay = min(delay * 2, CONNECT_RETRY_MAX)
    return False


async def is_connected(handler) -> bool | None:
    try:
        return bool(await handler.client.is_connected())
    except Exception:
        log.debug("Could not read the Socket Mode connection state", exc_info=True)
        return None


async def connection_watchdog(
    handler, runner: CatchUpRunner, interval: float = WATCH_INTERVAL
) -> None:
    """Log disconnects and reconnects, and catch up on what was missed when it comes back."""
    loop = asyncio.get_running_loop()
    down_since: float | None = None
    last_warned = 0.0
    while True:
        await asyncio.sleep(interval)
        up = await is_connected(handler)
        if up is None:
            continue
        now = loop.time()
        if not up and down_since is None:
            down_since = last_warned = now
            log.warning("Slack connection lost; the library is reconnecting")
        elif not up and now - last_warned >= STILL_DOWN_EVERY:
            last_warned = now
            log.warning("Still disconnected from Slack after %.0f s", now - (down_since or now))
        elif up and down_since is not None:
            log.warning("Slack connection restored after %.0f s", now - down_since)
            down_since = None
            await runner.run("reconnected")


async def safety_net(runner: CatchUpRunner, interval: float = CATCHUP_INTERVAL) -> None:
    """Periodic catch-up, in case a short disconnect slipped between two connection checks."""
    while True:
        await asyncio.sleep(interval)
        await runner.run("periodic")


def install_signal_handlers(stop: asyncio.Event) -> None:
    """Ask for a clean shutdown on SIGTERM (systemctl stop) and SIGINT (Ctrl-C)."""
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)


async def shutdown(tasks: list[asyncio.Task], handler, db: Database, grace: float) -> None:
    """Stop cleanly: background jobs first, then stop receiving from Slack, then let requests
    already running finish (up to `grace` seconds), and only then close the database."""
    log.info("Shutting down")
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    with contextlib.suppress(Exception):
        await handler.close_async()
    if await IN_FLIGHT.drain(grace):
        log.info("All running requests finished")
    else:
        log.warning("Closing with %d request(s) still running", IN_FLIGHT.count)
    db.close()
