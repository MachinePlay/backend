"""A backend restart no longer aborts games, so its abort reason is gone. Its
games keep their "backend restarted" text."""

from typing import Any

from pymongo.asynchronous.database import AsyncDatabase

from app.games.models import AbortReason


async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None:
    result = await database["Game"].update_many(
        {"abort_reason": "backend_restarted"},
        {"$set": {"abort_reason": AbortReason.RUNNER_DISCONNECTED.value}},
    )
    print(f"Game: {result.modified_count} backend_restarted abort(s) relabelled")
