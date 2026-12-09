from typing import Any
from uuid import UUID, uuid4

from app import signals
from app.engines.models import Engine, EngineVersion
from app.games import lifecycle
from app.games.models import Game
from app.streaming.schemas import GameEndEvent
from app.tournaments import service as tournaments
from app.tournaments.models import Tournament
from app.tournaments.schemas import TournamentCreateRequest
from app.users.models import User


def game(white: Engine, black: Engine | None = None, /, **fields: Any) -> Game:
    """An unsaved Game, with placeholder versions and tc unless `fields` sets
    them."""
    black = black or white
    defaults: dict[str, Any] = {
        "white_name": white.name,
        "black_name": black.name,
        "white_version": EngineVersion.link_from_id(uuid4()),
        "black_version": EngineVersion.link_from_id(uuid4()),
        "white_version_name": "v1",
        "black_version_name": "v1",
        "tc": "30+0.3",
        "creator": white.owner,
        "white_memory_mb": 64,
        "black_memory_mb": 64,
    }
    return Game(white=white, black=black, **(defaults | fields))


async def create_tournament(user: User, payload: TournamentCreateRequest) -> Tournament:
    """Created, and dispatched by the runner's worker."""
    tour = await tournaments.create_tournament(user, payload)
    await signals.drain()
    return tour


async def finish_game(game_id: UUID, event: GameEndEvent) -> None:
    """Finished, and the workers it woke done."""
    await lifecycle.finish_game(game_id, event)
    await signals.drain()
