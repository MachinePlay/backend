"""Registering pushed images, editing and deletion."""

import logging
from contextlib import AbstractContextManager, suppress
from uuid import UUID

import httpx
from beanie.operators import And, In, Or
from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.documents import ref_field, ref_id, unique_or_conflict
from app.engines.models import NEWEST_FIRST, Engine, EngineVersion
from app.engines.schemas import (
    EngineRegisterRequest,
    EngineRegisterResponse,
    EngineUpdateRequest,
    EngineVersionUpdateRequest,
)
from app.exceptions import ConflictError, ForbiddenError, InvalidError, NotFoundError
from app.games import queries as game_queries
from app.games.models import Game, GameStatus
from app.registry import service as registry
from app.users.models import User

logger = logging.getLogger(__name__)


async def by_name(owner: User, name: str) -> Engine:
    engine = await Engine.find_one(
        ref_field(Engine.owner) == owner.id, Engine.name == name.lower()
    )
    if engine is None:
        raise NotFoundError("engine not found")
    return engine


def _require_owner(user: User, engine: Engine, action: str) -> None:
    if ref_id(engine.owner) != user.id and not user.is_admin:
        raise ForbiddenError(f"only the owner can {action}")


async def version_by_id(engine: Engine, version_id: UUID) -> EngineVersion:
    version = await EngineVersion.get(version_id)
    if version is None or ref_id(version.engine) != engine.id:
        raise NotFoundError("engine version not found")
    return version


async def _latest_version(engine_id: UUID) -> EngineVersion | None:
    return (
        await EngineVersion.find(ref_field(EngineVersion.engine) == engine_id)
        .sort(NEWEST_FIRST)
        .first_or_none()
    )


async def resolve_version(engine: Engine, version_id: UUID | None) -> EngineVersion:
    if version_id is None:
        version = await _latest_version(engine.id)
        if version is None:
            raise InvalidError(f"engine {engine.name!r} has no uploaded image to play")
        return version
    version = await EngineVersion.get(version_id)
    if version is None or ref_id(version.engine) != engine.id:
        raise InvalidError(f"engine {engine.name!r} has no such version")
    return version


def _version_conflict(engine: Engine, label: str) -> AbstractContextManager[None]:
    return unique_or_conflict(
        f"version {label!r} already exists for {engine.owner_login}/{engine.name}"
    )


async def edit_engine(user: User, engine: Engine, patch: EngineUpdateRequest) -> Engine:
    """Renaming moves only the URL: versions keep their pushed repository, and
    an upload under the old name creates a fresh engine."""
    _require_owner(user, engine, "edit an engine")

    for field, value in patch.model_dump(exclude_none=True).items():
        setattr(engine, field, value)

    with unique_or_conflict(f"{engine.owner_login}/{engine.name} already exists"):
        await engine.save()
    logger.info("edited engine %s/%s id=%s", engine.owner_login, engine.name, engine.id)
    return engine


async def edit_version(
    user: User, engine: Engine, version_id: UUID, patch: EngineVersionUpdateRequest
) -> EngineVersion:
    _require_owner(user, engine, "edit a version")
    version = await version_by_id(engine, version_id)

    old = version.version
    for field, value in patch.model_dump(exclude_none=True).items():
        setattr(version, field, value)
    with _version_conflict(engine, version.version):
        await version.save()
    logger.info(
        "edited %s/%s version %s -> %s released %s (id=%s)",
        engine.owner_login,
        engine.name,
        old,
        version.version,
        version.released_on,
        version.id,
    )

    return version


async def delete_version(user: User, engine: Engine, version_id: UUID) -> None:
    """Delete one version and, best effort, its registry image.

    Refused while the version has pending or playing games, which covers
    running tournaments. Deleting the last version leaves an empty engine
    rather than silently taking its description, tags and URL with it.
    """
    _require_owner(user, engine, "delete a version")
    version = await version_by_id(engine, version_id)

    # Engine id included so the query rides the white/black indexes.
    active = await Game.find(
        Or(
            And(
                ref_field(Game.white) == engine.id,
                ref_field(Game.white_version) == version.id,
            ),
            And(
                ref_field(Game.black) == engine.id,
                ref_field(Game.black_version) == version.id,
            ),
        ),
        In(Game.status, [GameStatus.PENDING, GameStatus.PLAYING]),
    ).count()
    if active:
        raise ConflictError(
            f"version {version.version!r} has {active} game(s) pending or "
            "playing; cancel them or wait for them to finish"
        )

    await version.delete()
    logger.info(
        "deleted %s/%s version=%s id=%s",
        engine.owner_login,
        engine.name,
        version.version,
        version.id,
    )
    await _delete_manifests([version])


async def _delete_manifests(versions: list[EngineVersion]) -> None:
    """Drop deleted versions' images from the registry, best effort.

    Call *after* the EngineVersion docs are gone, so a digest some surviving
    version still references is kept. Failures only log: an orphaned manifest
    costs disk until GC.
    """
    for repository, digest in {(v.image_repository, v.image_digest) for v in versions}:
        shared = await EngineVersion.find_one(
            EngineVersion.image_repository == repository,
            EngineVersion.image_digest == digest,
        )
        if shared is not None:
            logger.info(
                "keeping manifest %s@%s: still referenced by another engine version",
                repository,
                digest,
            )
            continue
        try:
            await registry.delete_manifest(repository, digest)
        except Exception:
            logger.exception(
                "registry cleanup failed for %s@%s (image orphaned until GC)",
                repository,
                digest,
            )


async def delete_engine(user: User, engine: Engine) -> None:
    """Delete an engine, its versions and, best effort, its registry images.
    Refused while it has games pending or playing."""
    _require_owner(user, engine, "delete an engine")
    active = await Game.find(
        game_queries.involving([engine.id]),
        In(Game.status, [GameStatus.PENDING, GameStatus.PLAYING]),
    ).count()
    if active:
        raise ConflictError(
            f"engine has {active} game(s) pending or playing; "
            "cancel them or wait for them to finish"
        )

    await _delete_engines([engine])


async def delete_owned_engines(user: User) -> None:
    """Account deletion's unchecked `delete_engine`: the caller has already
    ended the account's active games."""
    await _delete_engines(
        await Engine.find(ref_field(Engine.owner) == user.id).to_list()
    )


async def _delete_engines(engines: list[Engine]) -> None:
    ids = [e.id for e in engines]
    of_engines = In(ref_field(EngineVersion.engine), ids)
    versions = await EngineVersion.find(of_engines).to_list()
    await EngineVersion.find(of_engines).delete()
    await Engine.find(In(Engine.id, ids)).delete()
    for e in engines:
        logger.info(
            "deleted engine %s/%s id=%s (%d versions)",
            e.owner_login,
            e.name,
            e.id,
            sum(ref_id(v.engine) == e.id for v in versions),
        )
    await _delete_manifests(versions)


async def _get_or_create(owner: User, name: str) -> Engine:
    with suppress(NotFoundError):
        return await by_name(owner, name)
    engine = Engine(name=name, owner=owner, owner_login=owner.login)
    try:
        await engine.insert()
    except DuplicateKeyError:
        # A concurrent first upload created it.
        return await by_name(owner, name)
    logger.info("created engine %s/%s id=%s", owner.login, name, engine.id)
    return engine


async def _image_blobs(repository: str, digest: str) -> dict[str, int]:
    """Empty when there is no registry to ask or it won't answer: sizes are
    only shown, so they mustn't fail an upload."""
    if not settings.registry_api_url:
        return {}
    try:
        return await registry.image_blobs(repository, digest)
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        logger.warning("no manifest for %s@%s: %s", repository, digest, exc)
        return {}


async def register_version(
    user: User, payload: EngineRegisterRequest
) -> EngineRegisterResponse:
    """Record a version the CLI pushed, creating the Engine on first upload."""
    name = payload.name
    version = payload.version
    repository = payload.repository
    digest = payload.digest

    # The registry already limits push to the user's namespace; this stops a
    # user registering someone else's image.
    namespace = user.login.lower()
    if repository.split("/", 1)[0] != namespace:
        raise InvalidError(f"repository must be namespaced under {namespace!r}")

    engine = await _get_or_create(user, name)
    doc = EngineVersion(
        engine=engine,
        version=version,
        image_repository=repository,
        image_digest=digest,
        size_bytes=payload.size_bytes,
        blobs=await _image_blobs(repository, digest),
    )
    if payload.released_on is not None:
        doc.released_on = payload.released_on
    with _version_conflict(engine, version):
        await doc.insert()
    logger.info(
        "registered %s/%s version=%s image=%s@%s",
        user.login,
        name,
        version,
        repository,
        digest,
    )

    return EngineRegisterResponse(
        engine_id=engine.id,
        name=name,
        owner_login=user.login,
        version=version,
        url=f"{settings.frontend_url}/{user.login}/{engine.name}",
    )
