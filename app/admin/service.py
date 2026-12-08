import asyncio
import logging
from collections import Counter, defaultdict
from typing import Any
from uuid import UUID

import httpx

from app.admin import docker, host
from app.admin.schemas import (
    CollectionOut,
    MongoOut,
    RegistryOut,
    ResourcesOut,
    UserUsageOut,
    VersionRefOut,
)
from app.config import settings
from app.documents import ref_id
from app.engines.models import Engine, EngineVersion
from app.games.models import Game
from app.registry import service as registry
from app.runners.models import Runner
from app.tournaments.models import Tournament
from app.users.deletion import DELETED_LOGIN
from app.users.models import User

logger = logging.getLogger(__name__)


async def resources() -> ResourcesOut:
    users = {u.id: u for u in await User.find_all().to_list()}
    engines = {e.id: e for e in await Engine.find_all().to_list()}
    versions = [
        v
        for v in await EngineVersion.find_all().to_list()
        if ref_id(v.engine) in engines
    ]
    owner_of = {v.id: ref_id(engines[ref_id(v.engine)].owner) for v in versions}
    refs = {
        v.image_digest: VersionRefOut(
            owner_login=engines[ref_id(v.engine)].owner_login,
            engine=engines[ref_id(v.engine)].name,
            version=v.version,
        )
        for v in versions
    }

    blobs, docker_out, mongo = await asyncio.gather(
        _version_blobs(versions), docker.images(refs), _mongo()
    )
    referenced: dict[str, int] = {}
    user_blobs: dict[UUID, dict[str, int]] = defaultdict(dict)
    for version_id, version_blobs in blobs.items():
        referenced |= version_blobs
        user_blobs[owner_of[version_id]] |= version_blobs
    blob_owners = Counter(d for b in user_blobs.values() for d in b)

    games = await _per_creator(Game, "$creator.$id", game_bytes=True)
    tournaments = await _per_creator(Tournament, "$creator.$id")
    runners = Counter(ref_id(r.owner) for r in await Runner.find_all().to_list())
    engine_count = Counter(ref_id(e.owner) for e in engines.values())
    version_count = Counter(owner_of.values())

    def usage(user_id: UUID, login: str) -> UserUsageOut:
        own = user_blobs.get(user_id, {})
        return UserUsageOut(
            login=login,
            engines=engine_count[user_id],
            versions=version_count[user_id],
            registry_bytes=sum(own.values()),
            registry_exclusive_bytes=sum(
                size for d, size in own.items() if blob_owners[d] == 1
            ),
            games=games.get(user_id, (0, 0))[0],
            game_bytes=games.get(user_id, (0, 0))[1],
            tournaments=tournaments.get(user_id, (0, 0))[0],
            runners=runners[user_id],
        )

    rows = [usage(uid, u.login) for uid, u in users.items()]
    gone = [uid for uid in games.keys() | tournaments.keys() if uid not in users]
    if gone:
        dead = [usage(uid, DELETED_LOGIN) for uid in gone]
        rows.append(
            UserUsageOut(
                login=DELETED_LOGIN,
                engines=0,
                versions=0,
                registry_bytes=0,
                registry_exclusive_bytes=0,
                games=sum(d.games for d in dead),
                game_bytes=sum(d.game_bytes for d in dead),
                tournaments=sum(d.tournaments for d in dead),
                runners=0,
            )
        )
    rows.sort(key=lambda r: (r.registry_bytes, r.game_bytes), reverse=True)

    return ResourcesOut(
        host=host.host(),
        disk_usage=host.disk_usage(),
        registry=RegistryOut(
            configured=bool(settings.registry_api_url),
            referenced_bytes=sum(referenced.values()),
            versions=len(versions),
            missing_versions=len(versions) - len(blobs)
            if settings.registry_api_url
            else 0,
        ),
        docker=docker_out,
        mongo=mongo,
        users=rows,
    )


async def _version_blobs(versions: list[EngineVersion]) -> dict[UUID, dict[str, int]]:
    """Each version's registry blobs; versions the registry won't serve are left out."""
    if not settings.registry_api_url:
        return {}
    async with httpx.AsyncClient(timeout=10.0) as client:

        async def one(v: EngineVersion) -> tuple[UUID, dict[str, int] | None]:
            try:
                blobs = await registry.image_blobs(
                    client, v.image_repository, v.image_digest
                )
            except (httpx.HTTPError, KeyError, ValueError) as exc:
                logger.info(
                    "no manifest for %s@%s: %s", v.image_repository, v.image_digest, exc
                )
                return v.id, None
            return v.id, blobs

        results = await asyncio.gather(*(one(v) for v in versions))
    return {vid: blobs for vid, blobs in results if blobs is not None}


async def _per_creator(
    model: type[Game] | type[Tournament], key: str, game_bytes: bool = False
) -> dict[UUID, tuple[int, int]]:
    """Per creator: how many documents and their BSON bytes (when asked; else 0)."""
    size: Any = {"$bsonSize": "$$ROOT"} if game_bytes else 0
    pipeline = [{"$group": {"_id": key, "n": {"$sum": 1}, "bytes": {"$sum": size}}}]
    rows = await model.get_pymongo_collection().aggregate(pipeline)
    return {r["_id"]: (r["n"], r["bytes"]) async for r in rows}


async def _mongo() -> MongoOut:
    db = User.get_pymongo_collection().database
    stats = await db.command("dbStats")
    collections = []
    for name in await db.list_collection_names():
        cursor = await db[name].aggregate([{"$collStats": {"storageStats": {}}}])
        st = (await cursor.to_list())[0]["storageStats"]
        collections.append(
            CollectionOut(
                name=name,
                count=st.get("count", 0),
                data_bytes=st.get("size", 0),
                storage_bytes=st.get("storageSize", 0),
                index_bytes=st.get("totalIndexSize", 0),
            )
        )
    collections.sort(key=lambda c: c.storage_bytes + c.index_bytes, reverse=True)
    return MongoOut(
        data_bytes=int(stats["dataSize"]),
        storage_bytes=int(stats["storageSize"]),
        index_bytes=int(stats["indexSize"]),
        collections=collections,
    )
