"""Date each version's release by its upload, and drop the upload-time index
that release-date order replaced."""

from typing import Any

from pymongo.asynchronous.database import AsyncDatabase


async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None:
    versions = database["EngineVersion"]
    todo = await versions.find(
        {"released_on": {"$exists": False}}, {"created_at": 1}
    ).to_list()
    for v in todo:
        day = v["created_at"].replace(hour=0, minute=0, second=0, microsecond=0)
        await versions.update_one({"_id": v["_id"]}, {"$set": {"released_on": day}})
    print(f"EngineVersion: {len(todo)} release date(s) set")
    if "created_at_1" in await versions.index_information():
        await versions.drop_index("created_at_1")
