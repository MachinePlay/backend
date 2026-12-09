"""A game a runner is playing holds a slot on that runner, an event bus and
maybe a place on the home feed. They start and stop together, here. The slot
lives only while the runner is connected; the bus as long as the game plays."""

from uuid import UUID

from app.games.models import Game, GameStatus, GameSummary
from app.runners import connections
from app.runners.connections import RunnerConnection
from app.streaming.streams import LiveGame, game_registry, live_stream


def go_live(doc: Game, conn: RunnerConnection) -> None:
    conn.track_game(doc.id, doc.memory_mb)
    game_registry.register_game(doc.id, conn.runner_id)


def adopt(doc: Game, conn: RunnerConnection) -> None:
    """A game the runner kept playing while it was away."""
    conn.track_game(doc.id, doc.memory_mb)
    if doc.id not in game_registry.registry:
        game_registry.register_game(doc.id, conn.runner_id)


async def restore() -> None:
    """On startup: every playing game back on a bus, for its runner to resume."""
    async for doc in Game.find(Game.status == GameStatus.PLAYING).project(GameSummary):
        if doc.runner_id is not None:
            game_registry.register_game(doc.id, doc.runner_id)


def runner_of(game_id: UUID) -> RunnerConnection | None:
    """The online runner holding `game_id`'s slot, if any."""
    game = game_registry.registry.get(game_id)
    conn = connections.find_online(game.runner_id) if game is not None else None
    return conn if conn is not None and conn.is_playing(game_id) else None


async def release(game_id: UUID) -> LiveGame | None:
    """Free the slot and drop the bus before the first await, so the runner's
    later events for the game are ignored; returns the dropped bus."""
    if (conn := runner_of(game_id)) is not None:
        conn.untrack_game(game_id)
    game = game_registry.unregister(game_id)
    await live_stream.drop(game_id)
    return game
