import asyncio

from hitaco.debounce import Debouncer


def test_only_the_last_keystroke_goes_through():
    async def scenario():
        debouncer = Debouncer()
        first = asyncio.create_task(debouncer.wait("UA", 0.02))
        other_user = asyncio.create_task(debouncer.wait("UB", 0.02))
        await asyncio.sleep(0)
        second = asyncio.create_task(debouncer.wait("UA", 0.02))
        return await asyncio.gather(first, second, other_user)

    assert asyncio.run(scenario()) == [False, True, True]


def test_cancel_supersedes_a_waiting_search():
    async def scenario():
        debouncer = Debouncer()
        waiting = asyncio.create_task(debouncer.wait("UA", 0.02))
        await asyncio.sleep(0)
        debouncer.cancel("UA")  # e.g. they clicked Back
        return await waiting

    assert asyncio.run(scenario()) is False
