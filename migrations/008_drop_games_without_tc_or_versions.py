"""Drop the games from before `tc` and the version ids were recorded. Their
engines and versions are all gone, so there is nothing to fill them from."""

from typing import Any

from pymongo.asynchronous.database import AsyncDatabase


async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None:
    result = await database["Game"].delete_many(
        {"$or": [{"tc": None}, {"white_version_id": None}, {"black_version_id": None}]}
    )
    print(f"deleted {result.deleted_count} game(s)")
