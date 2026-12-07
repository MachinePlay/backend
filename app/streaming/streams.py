"""The fan-out buses and the live-game registry."""

import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator
from uuid import UUID

from machineplay.schemas import UciLine

from app.exceptions import NotFoundError
from app.games.models import Game, GameStatus
from app.streaming.schemas import (
    EngineInfoEvent,
    GameEndEvent,
    GameStartEvent,
    GameStreamEvent,
    SnapshotEvent,
    UciLogEvent,
    snapshot_event,
)

logger = logging.getLogger(__name__)


class Broadcast[T]:
    """Fan-out bus with a bounded queue per subscriber. A subscriber that falls
    that far behind is closed rather than block the publisher or miss an event:
    its client reconnects to a fresh snapshot."""

    def __init__(self, label: str, maxsize: int) -> None:
        self._label = label
        self._maxsize = maxsize
        self.subscribers: set[asyncio.Queue[T]] = set()

    def subscribe(self) -> asyncio.Queue[T]:
        q: asyncio.Queue[T] = asyncio.Queue(maxsize=self._maxsize)
        self.subscribers.add(q)
        logger.info("%s subscriber added, total=%d", self._label, len(self.subscribers))
        return q

    def unsubscribe(self, q: asyncio.Queue[T]) -> None:
        self.subscribers.discard(q)
        logger.info(
            "%s subscriber removed, total=%d", self._label, len(self.subscribers)
        )

    async def events(self, q: asyncio.Queue[T]) -> AsyncIterator[T]:
        """`q`'s events, until it is closed."""
        while True:
            try:
                yield await q.get()
            except asyncio.QueueShutDown:
                return

    def _publish(self, item: T) -> None:
        for q in list(self.subscribers):
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                logger.warning("%s subscriber too slow, closing it", self._label)
                self.subscribers.discard(q)
                q.shutdown(immediate=True)


class LiveGame(Broadcast[GameStreamEvent]):
    # A ring buffer: an engine can print per node.
    UCI_TAIL = 100

    def __init__(self, game_id: UUID, runner_id: UUID):
        super().__init__(label=f"game={game_id}", maxsize=256)
        self.game_id = game_id
        self.runner_id = runner_id
        self.uci_lines: deque[UciLine] = deque(maxlen=self.UCI_TAIL)

    def broadcast(self, event: GameStreamEvent) -> None:
        if isinstance(event, UciLogEvent):
            self.uci_lines.extend(event.lines)
        self._publish(event)


class LiveStream(Broadcast[tuple[UUID, GameStreamEvent]]):
    """The home page's feed of up to LIMIT live games. When one is dropped,
    another playing game is promoted with a snapshot."""

    LIMIT = 8

    def __init__(self) -> None:
        super().__init__(label="live stream", maxsize=512)
        self.tracked: set[UUID] = set()

    def broadcast(self, game_id: UUID, event: GameStreamEvent) -> None:
        # The home page shows only boards and clocks.
        if isinstance(event, EngineInfoEvent | UciLogEvent):
            return
        # Any game's end: a subscriber may know it from the initial /game fetch.
        if game_id in self.tracked or isinstance(event, GameEndEvent):
            self._publish((game_id, event))
        elif (
            # A resumed game sends no second start.
            isinstance(event, GameStartEvent | SnapshotEvent)
            and len(self.tracked) < self.LIMIT
        ):
            self.tracked.add(game_id)
            self._publish((game_id, event))

    async def drop(self, game_id: UUID) -> None:
        if game_id not in self.tracked:
            return
        self.tracked.discard(game_id)
        for gid in list(game_registry.registry.keys()):
            if gid in self.tracked:
                continue
            doc = await Game.get(gid)
            if len(self.tracked) >= self.LIMIT:
                return
            if doc is None or doc.status != GameStatus.PLAYING or gid in self.tracked:
                continue
            self.tracked.add(gid)
            self._publish((gid, snapshot_event(doc)))
            return


class GameRegistry:
    def __init__(self) -> None:
        self.registry: dict[UUID, LiveGame] = {}

    def register_game(self, game_id: UUID, runner_id: UUID) -> LiveGame:
        new_game = LiveGame(game_id, runner_id)
        self.registry[game_id] = new_game
        return new_game

    def get_game(self, game_id: UUID) -> LiveGame:
        try:
            return self.registry[game_id]
        except KeyError:
            raise NotFoundError(
                "game with this id not found", details={"game_id": str(game_id)}
            )

    def unregister(self, game_id: UUID) -> LiveGame | None:
        return self.registry.pop(game_id, None)


game_registry = GameRegistry()
live_stream = LiveStream()
