"""Re-rate every game under Lichess's speed cut-offs."""

from typing import Any

from pymongo.asynchronous.database import AsyncDatabase

from app.ratings.service import rebuild


async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None:
    print(f"ratings: rebuilt from {await rebuild()} game(s)")
