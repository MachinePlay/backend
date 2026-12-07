"""Record which aborts the backend made, which retries now match on instead of
the display text."""

from typing import Any

from machineplay.schemas import GameStatus
from pymongo.asynchronous.database import AsyncDatabase

from app.games.models import AbortReason


async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None:
    games = database["Game"]
    total = 0
    for reason in AbortReason:
        result = await games.update_many(
            {
                "status": GameStatus.ABORTED,
                "reason": reason.text,
                "abort_reason": {"$exists": False},
            },
            {"$set": {"abort_reason": reason.value}},
        )
        total += result.modified_count
    print(f"Game: {total} abort reason(s) recorded")
