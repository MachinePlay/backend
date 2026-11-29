from typing import Any
from uuid import uuid4

from app.models import Engine, Game


def game(white: Engine, black: Engine | None = None, /, **fields: Any) -> Game:
    """An unsaved Game, with placeholder versions and tc unless `fields` sets
    them."""
    black = black or white
    defaults: dict[str, Any] = {
        "white_name": white.name,
        "black_name": black.name,
        "white_version": "v1",
        "black_version": "v1",
        "white_version_id": uuid4(),
        "black_version_id": uuid4(),
        "tc": "30+0.3",
    }
    return Game(white=white, black=black, **(defaults | fields))
