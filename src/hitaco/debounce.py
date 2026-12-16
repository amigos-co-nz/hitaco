"""Act only once someone has stopped doing something."""

import asyncio


class Debouncer:
    def __init__(self) -> None:
        self._latest: dict[str, int] = {}

    def cancel(self, key: str) -> int:
        """Supersede anything waiting for this key. Returns the new token."""
        self._latest[key] = self._latest.get(key, 0) + 1
        return self._latest[key]

    async def wait(self, key: str, seconds: float) -> bool:
        """True if nothing else happened for this key while waiting."""
        token = self.cancel(key)
        await asyncio.sleep(seconds)
        return self._latest[key] == token
