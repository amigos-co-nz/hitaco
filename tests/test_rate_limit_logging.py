"""The retry handler needs the real slack_sdk, so this runs in CI (skipped with the stand-in)."""

import asyncio
import logging

import pytest

pytest.importorskip("slack_sdk.http_retry.builtin_async_handlers")
from slack_sdk.http_retry import RetryState  # noqa: E402
from slack_sdk.http_retry.request import HttpRequest  # noqa: E402
from slack_sdk.http_retry.response import HttpResponse  # noqa: E402

from hitaco.slack_retry import LoggedRateLimitRetryHandler  # noqa: E402


def response(status: int) -> HttpResponse:
    return HttpResponse(
        status_code=status, headers={"Retry-After": "0"}, body={"ok": False}, data=b"{}"
    )


def test_a_429_is_logged_and_retried(caplog):
    handler = LoggedRateLimitRetryHandler(max_retry_count=2)
    request = HttpRequest(method="POST", url="https://slack.com/api/chat.postMessage", headers={})
    state = RetryState()
    caplog.set_level(logging.WARNING, logger="hitaco.ratelimit")

    async def go():
        assert await handler.can_retry_async(
            state=state, request=request, response=response(429), error=None
        )
        await handler.prepare_for_next_attempt_async(
            state=state, request=request, response=response(429), error=None
        )

    asyncio.run(go())
    assert "rate limited" in caplog.text and "chat.postMessage" in caplog.text


def test_other_statuses_are_not_logged(caplog):
    handler = LoggedRateLimitRetryHandler()
    request = HttpRequest(method="POST", url="https://slack.com/api/x", headers={})
    caplog.set_level(logging.WARNING, logger="hitaco.ratelimit")
    assert not asyncio.run(
        handler.can_retry_async(
            state=RetryState(), request=request, response=response(200), error=None
        )
    )
    assert caplog.text == ""


def test_connection_errors_are_logged_and_retried(caplog):
    """The SDK only retries the network errors aiohttp raises, not Python's ConnectionError."""
    import aiohttp

    from hitaco.slack_retry import LoggedConnectionErrorRetryHandler

    handler = LoggedConnectionErrorRetryHandler(max_retry_count=2)
    request = HttpRequest(method="POST", url="https://slack.com/api/chat.postMessage", headers={})
    caplog.set_level(logging.WARNING, logger="hitaco.ratelimit")
    candidates = [
        aiohttp.ServerDisconnectedError("slack hung up"),
        aiohttp.ClientOSError("no route to host"),
        aiohttp.ServerConnectionError("connection refused"),
    ]

    async def go():
        for error in candidates:
            state = RetryState()
            if await handler.can_retry_async(
                state=state, request=request, response=None, error=error
            ):
                await handler.prepare_for_next_attempt_async(
                    state=state, request=request, response=None, error=error
                )
                return True
        return False

    assert asyncio.run(go()), "the SDK retried none of the aiohttp connection errors"
    assert "Could not reach Slack" in caplog.text
