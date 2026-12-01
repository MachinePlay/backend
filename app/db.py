from datetime import UTC
from typing import Any

from beanie import init_beanie
from pymongo import AsyncMongoClient

from app.auth.models import ApiToken
from app.books.models import Book
from app.config import settings
from app.engines.models import Engine, EngineVersion
from app.games.models import Game
from app.play.models import HumanGame
from app.runners.models import Runner
from app.tournaments.models import Tournament
from app.users.models import User

DOCUMENT_MODELS = [
    Book,
    Engine,
    EngineVersion,
    ApiToken,
    Game,
    HumanGame,
    Runner,
    Tournament,
    User,
]


async def connect(
    url: str = settings.mongo_url, db: str = settings.mongo_db, indexes: bool = True
) -> AsyncMongoClient[dict[str, Any]]:
    # Link fields need uuidRepresentation="standard": beanie encodes the UUID
    # _id itself, but pymongo encodes the one inside a Link's DBRef.
    client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(
        url, tz_aware=True, tzinfo=UTC, uuidRepresentation="standard"
    )
    await init_beanie(
        database=client[db], document_models=DOCUMENT_MODELS, skip_indexes=not indexes
    )
    return client
