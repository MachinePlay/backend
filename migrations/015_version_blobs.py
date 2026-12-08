"""Record each version's registry blob sizes, which registration now reads from
the manifest. A version the registry no longer serves keeps none."""

from typing import Any

import httpx
from pymongo.asynchronous.database import AsyncDatabase

from app.config import settings
from app.registry import service as registry


async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None:
    versions = database["EngineVersion"]
    todo = await versions.find(
        {"blobs": {"$in": [None, {}]}},
        {"image_repository": 1, "image_digest": 1},
    ).to_list()
    if todo and not settings.registry_api_url:
        raise RuntimeError("REGISTRY_API_URL is needed to read the manifests")
    sized = 0
    for v in todo:
        try:
            blobs = await registry.image_blobs(v["image_repository"], v["image_digest"])
        except httpx.HTTPError as exc:
            print(f"  {v['image_repository']}@{v['image_digest']}: {exc}")
            continue
        await versions.update_one({"_id": v["_id"]}, {"$set": {"blobs": blobs}})
        sized += 1
    print(f"EngineVersion: {sized} of {len(todo)} sized")
