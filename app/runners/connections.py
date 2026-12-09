"""Live runner connections, in memory. "Online" means present in ``_online``."""

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator, Sequence
from uuid import UUID

from machineplay import schemas
from machineplay.schemas import PROTOCOL, protocol_tuple

from app.exceptions import InvalidError, RunnerUnavailableError
from app.runners.schemas import RunnerLiveEvent, RunnerTelemetry
from app.streaming.streams import Broadcast
from app.ws import Outbox


class RunnerStream(Broadcast[RunnerLiveEvent]):
    def __init__(self) -> None:
        super().__init__(label="runner stream", maxsize=256)

    def broadcast(self, event: RunnerLiveEvent) -> None:
        self._publish(event)


runner_stream = RunnerStream()


class RunnerConnection:
    """Live state of one connected runner: its command queue and the games
    holding its slots and engine memory."""

    def __init__(
        self,
        runner_id: UUID,
        max_games: int,
        protocol: str = PROTOCOL,
        draining: bool = False,
        engine_memory_mb: int | None = None,
    ):
        self.runner_id = runner_id
        self.max_games = max_games
        # None: a runner before 1.3, which caps each engine at 512 MiB itself.
        self.engine_memory_mb = engine_memory_mb
        # It plays out its games and gets no new ones.
        self.draining = draining
        # P8: a command goes only to a runner whose minor knows it.
        self.acks_endings = protocol_tuple(protocol) >= (1, 1)
        self.takes_options = protocol_tuple(protocol) >= (1, 4)
        self.outbox: Outbox[schemas.BackendMessage] = Outbox()
        # Set once its session has finished, cleanup included.
        self.ended = asyncio.Event()
        # Each game's engine memory, in MiB.
        self._games: dict[UUID, int] = {}
        # Stopped, but still holding a slot until the runner reports the end:
        # its containers outlive the abort.
        self._stopping: set[UUID] = set()
        self.latest_telemetry: RunnerTelemetry | None = None

    @property
    def active_games(self) -> int:
        return len(self._games)

    def is_full(self) -> bool:
        return len(self._games) >= self.max_games

    def can_hold(self, memory_mb: int) -> bool:
        """Whether a game whose engines need `memory_mb` fits on an idle runner."""
        return self.engine_memory_mb is None or memory_mb <= self.engine_memory_mb

    def has_memory_for(self, memory_mb: int) -> bool:
        """Whether such a game fits beside the games it is playing."""
        held = sum(self._games.values())
        return (
            self.engine_memory_mb is None or held + memory_mb <= self.engine_memory_mb
        )

    def check_memory(self, memory_mb: int) -> None:
        if not self.can_hold(memory_mb):
            raise InvalidError(
                f"a game's engines need {memory_mb} MB together; this runner lets "
                f"its engines hold {self.engine_memory_mb} MB",
                details={
                    "memory_mb": memory_mb,
                    "engine_memory_mb": self.engine_memory_mb,
                },
            )

    def check_options(self, *options: Sequence[schemas.UciOption]) -> None:
        if any(options) and not self.takes_options:
            raise InvalidError(
                "this runner's machineplay is too old for UCI options; its owner "
                "needs to upgrade it"
            )

    def is_playing(self, game_id: UUID) -> bool:
        return game_id in self._games and game_id not in self._stopping

    def is_stopping(self, game_id: UUID) -> bool:
        return game_id in self._stopping

    def track_game(self, game_id: UUID, memory_mb: int) -> None:
        self._games[game_id] = memory_mb

    def stop_game(self, game_id: UUID) -> None:
        self._stopping.add(game_id)
        self.outbox.send(schemas.StopGame(game_id=game_id))

    def untrack_game(self, game_id: UUID) -> None:
        self._games.pop(game_id, None)
        self._stopping.discard(game_id)

    def game_ids(self) -> list[UUID]:
        """The games it is playing, not those it is stopping."""
        return [g for g in self._games if g not in self._stopping]

    def update_telemetry(self, telemetry: RunnerTelemetry) -> None:
        self.latest_telemetry = telemetry


_online: dict[UUID, RunnerConnection] = {}


def live_event(conn: RunnerConnection) -> RunnerLiveEvent:
    return RunnerLiveEvent(
        runner_id=conn.runner_id,
        online=True,
        draining=conn.draining,
        active_games=conn.active_games,
        telemetry=conn.latest_telemetry,
    )


def live_snapshot() -> list[RunnerLiveEvent]:
    return [live_event(conn) for conn in _online.values()]


async def live_events() -> AsyncIterator[RunnerLiveEvent]:
    """Snapshot of online runners, then live events (SSE). Subscribing first
    may deliver a runner twice; the client merges by id."""
    q = runner_stream.subscribe()
    try:
        for event in live_snapshot():
            yield event
        async for event in runner_stream.events(q):
            yield event
    finally:
        runner_stream.unsubscribe(q)


def mark_online(
    runner_id: UUID,
    max_games: int,
    protocol: str = PROTOCOL,
    draining: bool = False,
    engine_memory_mb: int | None = None,
) -> RunnerConnection:
    conn = RunnerConnection(runner_id, max_games, protocol, draining, engine_memory_mb)
    _online[runner_id] = conn
    runner_stream.broadcast(live_event(conn))
    return conn


_claims: defaultdict[UUID, asyncio.Lock] = defaultdict(asyncio.Lock)
REPLACED = "replaced by a newer connection of this runner"


async def take_over(
    runner_id: UUID,
    max_games: int,
    protocol: str,
    draining: bool,
    engine_memory_mb: int | None = None,
) -> RunnerConnection:
    """Online as the runner's only connection. An older one, often a socket
    not yet noticed dead, is closed and its session waited out first, so two
    sessions never write to one game."""
    async with _claims[runner_id]:
        while (old := _online.get(runner_id)) is not None:
            old.outbox.close(REPLACED)
            await old.ended.wait()
        return mark_online(runner_id, max_games, protocol, draining, engine_memory_mb)


def mark_draining(conn: RunnerConnection) -> None:
    conn.draining = True
    runner_stream.broadcast(live_event(conn))


def mark_offline(conn: RunnerConnection) -> None:
    """No-op when a newer connection already replaced `conn`, whose stale
    cleanup must not knock the live one offline."""
    if not is_current(conn):
        return
    del _online[conn.runner_id]
    runner_stream.broadcast(
        RunnerLiveEvent(runner_id=conn.runner_id, online=False, active_games=0)
    )


def get_available(runner_id: UUID) -> RunnerConnection:
    """Online and taking new games."""
    conn = _online.get(runner_id)
    if conn is None or conn.draining:
        raise RunnerUnavailableError(
            "runner is shutting down" if conn else "runner is not online",
            details={"runner_id": str(runner_id)},
        )
    return conn


def find_online(runner_id: UUID) -> RunnerConnection | None:
    return _online.get(runner_id)


def is_current(conn: RunnerConnection) -> bool:
    return _online.get(conn.runner_id) is conn
