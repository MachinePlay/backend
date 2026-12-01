"""Fail on duplicate handles, which would break the unique index on User.login
that the app builds at startup."""

from typing import Any

from pymongo.asynchronous.database import AsyncDatabase


async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None:
    cursor = await database["User"].aggregate(
        [
            {"$group": {"_id": "$login", "count": {"$sum": 1}}},
            {"$match": {"count": {"$gt": 1}}},
            {"$sort": {"_id": 1}},
        ]
    )
    taken_twice = [f"{row['_id']} (x{row['count']})" async for row in cursor]
    if taken_twice:
        raise RuntimeError(f"duplicate handles: {', '.join(taken_twice)}")
    print("User: every handle is unique")
