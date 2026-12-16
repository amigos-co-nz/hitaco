"""One log line for every request Slack sends us, and one for every unhandled error."""

import asyncio
import logging
import time

from ..logging_setup import SESSION, new_session_id

log = logging.getLogger("hitaco.requests")


class InFlight:
    """How many Slack requests are being handled right now, so shutdown can wait for them."""

    def __init__(self) -> None:
        self.count = 0
        self._waiters: list[asyncio.Future[None]] = []

    def enter(self) -> None:
        self.count += 1

    def leave(self) -> None:
        self.count -= 1
        if self.count <= 0:
            for waiter in self._waiters:
                if not waiter.done():
                    waiter.set_result(None)
            self._waiters.clear()

    async def drain(self, grace: float) -> bool:
        """Wait until nothing is running. False if something was still busy after `grace` s."""
        if self.count <= 0:
            return True
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            async with asyncio.timeout(grace):
                await waiter
        except TimeoutError:
            return False
        finally:
            if waiter in self._waiters:
                self._waiters.remove(waiter)
        return True


IN_FLIGHT = InFlight()


def describe(body: dict) -> tuple[str, str, str]:
    """(kind, identifier, user ID) of an incoming Slack payload, without any content."""
    kind = body.get("type") or ("event" if "event" in body else "unknown")
    user = (body.get("user") or {}).get("id") or (body.get("event") or {}).get("user") or "-"
    if kind == "event_callback" or "event" in body:
        event = body.get("event") or {}
        return "event", event.get("type", "?"), event.get("user") or user
    if kind == "block_actions":
        action = (body.get("actions") or [{}])[0]
        return "action", action.get("action_id", "?"), user
    if kind in ("view_submission", "view_closed"):
        return kind, (body.get("view") or {}).get("callback_id", "?"), user
    if kind == "block_suggestion":
        return "options", body.get("action_id", "?"), user
    return kind, "-", user


async def log_requests(body, next):  # noqa: A002  (Bolt passes the callable as `next`)
    kind, name, user = describe(body)
    # Every message in every channel arrives as an event; only #tacos ones are interesting,
    # and handlers log those themselves.
    level = logging.DEBUG if (kind, name) == ("event", "message") else logging.INFO
    started = time.perf_counter()
    # Normally already set from the Socket Mode envelope; this covers anything that wasn't.
    token = SESSION.set(new_session_id()) if SESSION.get() == "-" else None
    IN_FLIGHT.enter()
    try:
        await next()
    except Exception:
        log.exception("%s %s by %s failed", kind, name, user)
        raise
    finally:
        IN_FLIGHT.leave()
        log.log(
            level,
            "%s %s by %s (%.0f ms)",
            kind,
            name,
            user,
            (time.perf_counter() - started) * 1000,
        )
        if token is not None:
            SESSION.reset(token)


async def log_error(error, body) -> None:
    kind, name, user = describe(body or {})
    if getattr(getattr(error, "response", None), "status_code", None) == 429:
        log.warning(
            "Slack rate limit still in force after retries, in %s %s by %s", kind, name, user
        )
    log.error("Unhandled error in %s %s by %s: %r", kind, name, user, error, exc_info=error)
