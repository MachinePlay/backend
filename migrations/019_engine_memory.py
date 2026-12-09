"""Record the 512 MiB every engine container was capped at before games chose
their own limit."""

from typing import Any

from pymongo.asynchronous.database import AsyncDatabase


async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None:
    games = await database["Game"].update_many(
        {"white_memory_mb": {"$exists": False}},
        {"$set": {"white_memory_mb": 512, "black_memory_mb": 512}},
    )
    tournaments = await database["Tournament"].update_many(
        {"participants.memory_mb": {"$exists": False}},
        {"$set": {"participants.$[].memory_mb": 512}},
    )
    print(
        f"engine memory: {games.modified_count} game(s), "
        f"{tournaments.modified_count} tournament(s)"
    )
