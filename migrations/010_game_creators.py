"""Give every game a `creator`: a tournament game's is its tournament's, a
one-off game's is whoever prod's logs say requested it, and saegl's otherwise."""

from typing import Any
from uuid import UUID

from bson import DBRef
from pymongo.asynchronous.database import AsyncDatabase

FALLBACK_LOGIN = "saegl"

# Prod's journal, which starts on 2026-11-25: each "start_game requested by
# user=X" is followed within milliseconds by its "scheduled game=Y". Games X
# was saegl for are left to the fallback.
LOGGED_CREATORS = {
    "a79a7307-fb50-44ae-811d-2fb78fb6d194": "null",
    "3ba63d32-6c67-434f-a7e4-1334f42736b9": "fahzan1296",
    "b0fa3c29-6320-4985-9e87-c9e6c2d610ef": "fahzan1296",
    "c49c4be4-e3b3-4c4c-b273-2df9cdf0a3a4": "fahzan1296",
    "bc8afd19-0478-4b01-8068-482f3c5da8ac": "hfbmb",
    "4bae6b06-ab39-45ef-a822-54d7c91c38cf": "hfbmb",
    "b8b188a1-2835-4c2d-b4cc-83a3ffeb94bf": "hfbmb",
    "528537b0-f26a-43c5-8f87-906c8c320d67": "hfbmb",
    "4d0229fe-5deb-47c5-8e2a-35eec9b14cc5": "hfbmb",
    "b053accd-4c56-4cf1-a380-cd7d2d2d1f5a": "hfbmb",
    "7df4c868-9fb7-465d-9230-31396117e901": "hfbmb",
}

MISSING = {"creator": {"$exists": False}}


async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None:
    games, users = database["Game"], database["User"]

    count = 0
    async for tour in database["Tournament"].find({}, {"creator": 1}):
        result = await games.update_many(
            {"tournament.$id": tour["_id"], **MISSING},
            {"$set": {"creator": tour["creator"]}},
        )
        count += result.modified_count
    print(f"Game: {count} tournament game(s) got their tournament's creator")

    ids = {u["login"]: u["_id"] async for u in users.find({}, {"login": 1})}
    count = 0
    for game_id, login in LOGGED_CREATORS.items():
        if login not in ids:
            continue
        result = await games.update_one(
            {"_id": UUID(game_id), **MISSING},
            {"$set": {"creator": DBRef("User", ids[login])}},
        )
        count += result.modified_count
    print(f"Game: {count} game(s) got their creator from the logs")

    if await games.count_documents(MISSING) == 0:
        return
    if FALLBACK_LOGIN not in ids:
        raise RuntimeError(f"no user {FALLBACK_LOGIN!r} to own the remaining games")
    result = await games.update_many(
        MISSING, {"$set": {"creator": DBRef("User", ids[FALLBACK_LOGIN])}}
    )
    print(f"Game: {result.modified_count} game(s) fell back to {FALLBACK_LOGIN}")
