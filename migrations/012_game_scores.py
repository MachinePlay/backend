"""Store each game's latest score, which lists used to work out from `evals`."""

from typing import Any

from machineplay.schemas import SearchInfo
from pymongo import UpdateOne
from pymongo.asynchronous.database import AsyncDatabase

from app.games.models import latest_score


async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None:
    games = database["Game"]
    ops = []
    async for game in games.find({"score": {"$exists": False}}, {"evals": 1}):
        evals = [SearchInfo(**e) if e else None for e in game.get("evals", [])]
        score = latest_score(evals)
        ops.append(
            UpdateOne(
                {"_id": game["_id"]},
                {"$set": {"score": score.model_dump() if score else None}},
            )
        )
    if ops:
        await games.bulk_write(ops, ordered=False)
    print(f"Game: {len(ops)} scored")
