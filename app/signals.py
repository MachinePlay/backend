"""Wake-ups for background workers. A game end only says that work is due; a
worker does it off the caller's path. Imports nothing from the app, so any
module can signal."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

logger = logging.getLogger(__name__)

RATINGS = "ratings"


class Worker:
    """Runs `work` once on start and once per wake-up. Wake-ups that arrive
    while it works coalesce into one more pass."""

    def __init__(self, key: str | UUID, work: Callable[[], Awaitable[object]]):
        self._key = key
        self._work = work
        self._due = asyncio.Event()
        self._idle = asyncio.Event()
        self._stopping = False
        self.wake()
        self._task = asyncio.create_task(self._run())

    def wake(self) -> None:
        self._idle.clear()
        self._due.set()

    async def stop(self) -> None:
        """Finish the pass in hand, then exit."""
        if _workers.get(self._key) is self:
            del _workers[self._key]
        self._stopping = True
        self._due.set()
        await self._task

    async def _run(self) -> None:
        try:
            while True:
                await self._due.wait()
                if self._stopping:
                    return
                self._due.clear()
                try:
                    await self._work()
                except Exception:
                    logger.exception("worker %s failed", self._key)
                if not self._due.is_set():
                    self._idle.set()
        finally:
            self._idle.set()


_workers: dict[str | UUID, Worker] = {}


def start(key: str | UUID, work: Callable[[], Awaitable[object]]) -> Worker:
    """Replaces the worker under `key` as the one that wake-ups reach."""
    worker = _workers[key] = Worker(key, work)
    return worker


def ratings_due() -> None:
    if (worker := _workers.get(RATINGS)) is not None:
        worker.wake()


def runner_due(runner_id: UUID) -> None:
    if (worker := _workers.get(runner_id)) is not None:
        worker.wake()


async def stop_all() -> None:
    for worker in list(_workers.values()):
        await worker.stop()


async def drain() -> None:
    """Wait until no worker has work due or in hand. For tests."""
    while busy := [w for w in _workers.values() if not w._idle.is_set()]:
        for worker in busy:
            await worker._idle.wait()
