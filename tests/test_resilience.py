import asyncio
import logging
import os
import signal
from types import SimpleNamespace
from typing import Any, cast

import pytest

from hitaco import resilience
from hitaco.db import Database
from hitaco.handlers.request_log import IN_FLIGHT, InFlight
from hitaco.selfcheck import Identity


class Runner(resilience.CatchUpRunner):  # records the reasons instead of replaying anything
    def __init__(self) -> None:
        self.reasons: list[str] = []
        self.identity = None

    async def run(self, reason):
        self.reasons.append(reason)
        return 0


class Handler:
    """A Socket Mode handler whose connection state follows a script."""

    def __init__(self, states=(), connect_failures=0):
        self.states = list(states)
        self.connect_failures = connect_failures
        self.connects = 0
        self.closed = False
        self.client = SimpleNamespace(is_connected=self.is_connected)

    async def is_connected(self):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    async def connect_async(self):
        self.connects += 1
        if self.connect_failures:
            self.connect_failures -= 1
            raise ConnectionError("slack is down")

    async def close_async(self):
        self.closed = True


def test_reconnect_triggers_one_catch_up_and_logs(caplog):
    caplog.set_level(logging.WARNING, logger="hitaco.resilience")
    runner = Runner()
    handler = Handler([True, False, False, True, True])

    async def go():
        task = asyncio.create_task(resilience.connection_watchdog(handler, runner, interval=0))
        await asyncio.sleep(0.05)
        task.cancel()

    asyncio.run(go())
    assert runner.reasons == ["reconnected"]
    assert "connection lost" in caplog.text and "restored" in caplog.text


def test_steady_connection_never_catches_up():
    runner = Runner()

    async def go():
        task = asyncio.create_task(
            resilience.connection_watchdog(Handler([True]), runner, interval=0)
        )
        await asyncio.sleep(0.03)
        task.cancel()

    asyncio.run(go())
    assert runner.reasons == []


def test_unreadable_connection_state_is_ignored():
    class Broken(Handler):
        async def is_connected(self):
            raise RuntimeError("no such method")

    runner = Runner()

    async def go():
        task = asyncio.create_task(resilience.connection_watchdog(Broken(), runner, interval=0))
        await asyncio.sleep(0.03)
        task.cancel()

    asyncio.run(go())
    assert runner.reasons == []


def test_connect_retries_until_slack_is_back(monkeypatch, caplog):
    monkeypatch.setattr(resilience, "CONNECT_RETRY_START", 0.001)
    caplog.set_level(logging.WARNING, logger="hitaco.resilience")
    handler = Handler(connect_failures=2)
    assert asyncio.run(resilience.connect_with_retry(handler, asyncio.Event())) is True
    assert handler.connects == 3 and caplog.text.count("Cannot connect") == 2


def test_connect_gives_up_when_shutdown_is_requested(monkeypatch):
    monkeypatch.setattr(resilience, "CONNECT_RETRY_START", 30)
    handler = Handler(connect_failures=99)

    async def go():
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.02, stop.set)
        return await resilience.connect_with_retry(handler, stop)

    assert asyncio.run(go()) is False


def test_catch_up_runs_one_at_a_time_and_survives_failure(monkeypatch):
    calls = []

    async def fake_catch_up(client, db, lookup, team_id, app_id):
        calls.append((team_id, app_id))
        await asyncio.sleep(0.02)
        if len(calls) == 3:
            raise RuntimeError("slack hiccup")
        return 2

    monkeypatch.setattr(resilience, "catch_up", fake_catch_up)
    runner = resilience.CatchUpRunner(None, cast(Any, None), cast(Any, None), Identity("T1", "A1"))

    async def go():
        first, skipped = await asyncio.gather(runner.run("a"), runner.run("b"))
        second = await runner.run("c")
        failed = await runner.run("d")
        return first, skipped, second, failed

    assert asyncio.run(go()) == (2, 0, 2, 0)
    assert calls == [("T1", "A1")] * 3


def test_runner_looks_up_identity_if_startup_could_not(monkeypatch):
    async def fake_identify(client):
        return Identity("T9", "A9"), None

    async def fake_catch_up(client, db, lookup, team_id, app_id):
        return 0

    monkeypatch.setattr(resilience, "identify", fake_identify)
    monkeypatch.setattr(resilience, "catch_up", fake_catch_up)
    runner = resilience.CatchUpRunner(None, cast(Any, None), cast(Any, None), None)
    asyncio.run(runner.run("startup"))
    assert runner.identity == Identity("T9", "A9")


def test_safety_net_runs_periodically():
    runner = Runner()

    async def go():
        task = asyncio.create_task(resilience.safety_net(runner, interval=0.005))
        await asyncio.sleep(0.04)
        task.cancel()

    asyncio.run(go())
    assert len(runner.reasons) >= 2 and set(runner.reasons) == {"periodic"}


def test_in_flight_drain_waits_then_gives_up():
    async def go():
        busy = InFlight()
        assert await busy.drain(0.01) is True  # nothing running
        busy.enter()
        assert await busy.drain(0.01) is False
        asyncio.get_running_loop().call_later(0.01, busy.leave)
        return await busy.drain(1)

    assert asyncio.run(go()) is True


def test_sigterm_requests_a_clean_stop():
    async def go():
        stop = asyncio.Event()
        resilience.install_signal_handlers(stop)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(stop.wait(), 2)
        for sig in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().remove_signal_handler(sig)
        return stop.is_set()

    assert asyncio.run(go()) is True


def test_shutdown_order_waits_for_requests_before_closing_db():
    events = []

    class DB(Database):
        def __init__(self) -> None:
            pass

        def close(self) -> None:
            events.append("db closed")

    class H(Handler):
        async def close_async(self):
            events.append("socket closed")

    async def job():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            events.append("job cancelled")
            raise

    async def go():
        task = asyncio.create_task(job())
        await asyncio.sleep(0)
        IN_FLIGHT.enter()

        def finish():
            events.append("request done")
            IN_FLIGHT.leave()

        asyncio.get_running_loop().call_later(0.02, finish)
        await resilience.shutdown([task], H(), DB(), grace=1)

    asyncio.run(go())
    assert events == ["job cancelled", "socket closed", "request done", "db closed"]


def test_shutdown_does_not_wait_forever():
    class DB(Database):
        def __init__(self) -> None:
            pass

        def close(self) -> None:
            pass

    async def go():
        IN_FLIGHT.enter()
        try:
            await resilience.shutdown([], Handler(), DB(), grace=0.02)
        finally:
            IN_FLIGHT.leave()

    asyncio.run(go())  # returns, with a warning, instead of hanging


@pytest.fixture(autouse=True)
def _clean_in_flight():
    yield
    assert IN_FLIGHT.count == 0
