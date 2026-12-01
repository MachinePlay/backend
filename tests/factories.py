from typing import Any
from uuid import uuid4

from app.engines.models import Engine, EngineVersion
from app.games.models import Game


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
    }
    return Game(white=white, black=black, **(defaults | fields))
