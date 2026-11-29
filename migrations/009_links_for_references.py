"""Store references between documents as DBRefs (Beanie `Link`s) instead of
bare UUIDs. Display strings that the link names take over get a `_name`
suffix."""

from typing import Any
from uuid import UUID

from bson import DBRef
from pymongo import UpdateOne
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.asynchronous.database import AsyncDatabase

OLD_INDEX_FIELDS = {
    "Game": {"runner_id", "tournament_id"},
    "Tournament": {"runner_id"},
}


def _ref(collection: str, id: UUID | None) -> DBRef | None:
    return DBRef(collection, id) if id is not None else None


def _game(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "$set": {
            "white_version_name": doc["white_version"],
            "black_version_name": doc["black_version"],
            "white_version": _ref("EngineVersion", doc["white_version_id"]),
            "black_version": _ref("EngineVersion", doc["black_version_id"]),
            "runner": _ref("Runner", doc.get("runner_id")),
            "tournament": _ref("Tournament", doc.get("tournament_id")),
        },
        "$unset": {
            "white_version_id": "",
            "black_version_id": "",
            "runner_id": "",
            "tournament_id": "",
        },
    }


def _tournament(doc: dict[str, Any]) -> dict[str, Any]:
    participants = [
        {
            "engine": _ref("Engine", p["engine_id"]),
            "engine_name": p["engine_name"],
            "version": _ref("EngineVersion", p["version_id"]),
            "version_name": p["version"],
        }
        for p in doc.get("participants", [])
    ]
    return {
        "$set": {
            "creator": _ref("User", doc["creator_id"]),
            "runner": _ref("Runner", doc["runner_id"]),
            "gauntlet_head": _ref("EngineVersion", doc.get("gauntlet_head_version_id")),
            "participants": participants,
        },
        "$unset": {"creator_id": "", "runner_id": "", "gauntlet_head_version_id": ""},
    }


async def _rewrite(
    collection: AsyncCollection[dict[str, Any]], marker: str, update: Any
) -> None:
    """Rewrite each doc that still has `marker`, the field the update removes,
    so a rerun skips what is done."""
    ops: list[UpdateOne] = []
    count = 0
    async for doc in collection.find({marker: {"$exists": True}}):
        ops.append(UpdateOne({"_id": doc["_id"]}, update(doc)))
        if len(ops) == 500:
            count += (await collection.bulk_write(ops, ordered=False)).modified_count
            ops = []
    if ops:
        count += (await collection.bulk_write(ops, ordered=False)).modified_count
    print(f"{collection.name}: rewrote {count} doc(s)")


async def _drop_old_indexes(collection: AsyncCollection[dict[str, Any]]) -> None:
    old = OLD_INDEX_FIELDS[collection.name]
    async for index in await collection.list_indexes():
        if old & set(index["key"]):
            await collection.drop_index(index["name"])
            print(f"{collection.name}: dropped index {index['name']}")


async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None:
    await _rewrite(database["Game"], "white_version_id", _game)
    await _rewrite(database["Tournament"], "creator_id", _tournament)
    for name in OLD_INDEX_FIELDS:
        await _drop_old_indexes(database[name])
