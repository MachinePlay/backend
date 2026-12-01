"""Live runner connections, in memory. "Online" means present in ``_online``."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

from machineplay import schemas

from app.exceptions import RunnerUnavailableError
from app.runners.schemas import RunnerLiveEvent
from app.streaming.streams import runner_stream

logger = logging.getLogger(__name__)


class RunnerConnection:
    """Live state of one connected runner: its command queue and in-flight games."""

    def __init__(self, runner_id: UUID, max_games: int):
        self.runner_id = runner_id
        self.max_games = max_games
        self.scheduled_commands: asyncio.Queue[schemas.ServerCommand] = asyncio.Queue()
        self._game_ids: set[UUID] = set()
        self.latest_telemetry: schemas.Telemetry | None = None

    @property
    def active_games(self) -> int:
        return len(self._game_ids)

    def is_full(self) -> bool:
        return len(self._game_ids) >= self.max_games

    def is_playing(self, game_id: UUID) -> bool:
        return game_id in self._game_ids

    def track_game(self, game_id: UUID) -> None:
        self._game_ids.add(game_id)

    def untrack_game(self, game_id: UUID) -> None:
        self._game_ids.discard(game_id)

    def game_ids(self) -> list[UUID]:
        return list(self._game_ids)

    def update_telemetry(self, telemetry: schemas.Telemetry) -> None:
        self.latest_telemetry = telemetry


_online: dict[UUID, RunnerConnection] = {}


def live_event(conn: RunnerConnection) -> RunnerLiveEvent:
    return RunnerLiveEvent(
        runner_id=conn.runner_id,
        online=True,
        active_games=conn.active_games,
        telemetry=conn.latest_telemetry,
    )


def live_snapshot() -> list[RunnerLiveEvent]:
    """Current live status of every online runner (SSE bootstrap)."""
    return [live_event(conn) for conn in _online.values()]


def mark_online(runner_id: UUID, max_games: int) -> RunnerConnection:
    conn = RunnerConnection(runner_id, max_games)
    _online[runner_id] = conn
    runner_stream.broadcast(live_event(conn))
    return conn


def mark_offline(conn: RunnerConnection) -> None:
    """No-op when a newer connection already replaced `conn`, whose stale
    cleanup must not knock the live one offline."""
    if not is_current(conn):
        return
    del _online[conn.runner_id]
    runner_stream.broadcast(
        RunnerLiveEvent(runner_id=conn.runner_id, online=False, active_games=0)
    )


def get_online(runner_id: UUID) -> RunnerConnection:
    try:
        return _online[runner_id]
    except KeyError:
        raise RunnerUnavailableError(
            "runner is not online", details={"runner_id": str(runner_id)}
        )


def find_online(runner_id: UUID) -> RunnerConnection | None:
    return _online.get(runner_id)


# Lets tournaments resume pending pairings when their runner reconnects.
RunnerConnectedHook = Callable[[UUID], Awaitable[None]]
_connected_hooks: list[RunnerConnectedHook] = []


def on_runner_connected(hook: RunnerConnectedHook) -> None:
    _connected_hooks.append(hook)


async def notify_connected(runner_id: UUID) -> None:
    for hook in _connected_hooks:
        try:
            await hook(runner_id)
        except Exception:
            logger.exception("runner-connected hook failed for runner=%s", runner_id)


def is_current(conn: RunnerConnection) -> bool:
    return _online.get(conn.runner_id) is conn


def find_by_game(game_id: UUID) -> RunnerConnection | None:
    """The online runner currently playing `game_id`, if any."""
    for conn in _online.values():
        if conn.is_playing(game_id):
            return conn
    return None


def untrack_game(game_id: UUID) -> None:
    """Free `game_id`'s slot on whichever runner tracks it."""
    for conn in _online.values():
        conn.untrack_game(game_id)
