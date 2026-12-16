"""Retry Slack Web API calls that were rate limited, and log each time that happens."""

import logging

from slack_sdk.http_retry.async_handler import AsyncRetryHandler
from slack_sdk.http_retry.builtin_async_handlers import (
    AsyncConnectionErrorRetryHandler,
    AsyncRateLimitErrorRetryHandler,
)

log = logging.getLogger("hitaco.ratelimit")


def retry_after(response) -> str:
    """The Retry-After header (seconds) from a rate limited response, whatever its casing."""
    headers = getattr(response, "headers", None) or {}
    for key, value in headers.items():
        if str(key).lower() == "retry-after":
            return str(value[0] if isinstance(value, list) else value)
    return "?"


class LoggedRateLimitRetryHandler(AsyncRateLimitErrorRetryHandler):
    """Waits and retries after an HTTP 429, as Slack asks, logging only when it really happens."""

    async def prepare_for_next_attempt_async(self, *, state, request, response=None, error=None):
        try:
            log.warning(
                "Slack rate limited %s %s: retrying after %s s (attempt %s of %s)",
                getattr(request, "method", "?"),
                getattr(request, "url", "?"),
                retry_after(response),
                getattr(state, "current_attempt", 0) + 1,
                self.max_retry_count,
            )
        except Exception:
            log.warning("Slack rate limited a request", exc_info=True)
        await super().prepare_for_next_attempt_async(
            state=state, request=request, response=response, error=error
        )


class LoggedConnectionErrorRetryHandler(AsyncConnectionErrorRetryHandler):
    """Retries a call that failed to reach Slack at all (network blip, Slack outage), with a
    short growing pause, and logs each retry so outages are visible."""

    async def prepare_for_next_attempt_async(self, *, state, request, response=None, error=None):
        try:
            log.warning(
                "Could not reach Slack for %s %s (%s): retrying (attempt %s of %s)",
                getattr(request, "method", "?"),
                getattr(request, "url", "?"),
                type(error).__name__,
                getattr(state, "current_attempt", 0) + 1,
                self.max_retry_count,
            )
        except Exception:
            log.warning("Could not reach Slack", exc_info=True)
        await super().prepare_for_next_attempt_async(
            state=state, request=request, response=response, error=error
        )


def slack_retry_handlers() -> list[AsyncRetryHandler]:
    return [
        LoggedRateLimitRetryHandler(max_retry_count=3),
        LoggedConnectionErrorRetryHandler(max_retry_count=3),
    ]
