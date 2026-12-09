from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends

from app.auth.dependencies import CurrentUser, TokenUser
from app.engines import queries as engine_queries, service as engines
from app.engines.models import Engine
from app.engines.schemas import (
    EngineDetailOut,
    EngineOut,
    EngineRegisterRequest,
    EngineRegisterResponse,
    EngineTransferRequest,
    EngineUpdateRequest,
    EngineVersionUpdateRequest,
)
from app.users import service as users

router = APIRouter(tags=["Engines"])


async def engine_from_path(login: str, engine_name: str) -> Engine:
    return await engines.by_name(await users.by_login(login), engine_name)


# Goes after `CurrentUser` in signatures, so anonymous calls get 401, not 404.
PathEngine = Annotated[Engine, Depends(engine_from_path)]


@router.get("/engine", response_model=list[EngineOut])
async def list_engines() -> list[EngineOut]:
    return await engine_queries.list_engines()


@router.post("/engine/register", response_model=EngineRegisterResponse)
async def register_engine(
    payload: EngineRegisterRequest,
    user: TokenUser,
) -> EngineRegisterResponse:
    """Record an engine version after the CLI pushed its image to the registry."""
    return await engines.register_version(user, payload)


@router.get("/user/{login}/{engine_name}", response_model=EngineDetailOut)
async def get_engine_by_name(engine: PathEngine) -> EngineDetailOut:
    """Engine detail addressed GitHub-style: owner handle + engine name."""
    return await engine_queries.detail(engine)


@router.patch("/user/{login}/{engine_name}", response_model=EngineDetailOut)
async def update_engine(
    payload: EngineUpdateRequest,
    user: CurrentUser,
    engine: PathEngine,
) -> EngineDetailOut:
    """Edit an engine's name, description, tags and credits (owner or admin)."""
    return await engine_queries.detail(await engines.edit_engine(user, engine, payload))


@router.delete("/user/{login}/{engine_name}", status_code=204)
async def delete_engine(user: CurrentUser, engine: PathEngine) -> None:
    """Delete an engine, its versions, and its registry images (owner/admin)."""
    await engines.delete_engine(user, engine)


@router.post("/user/{login}/{engine_name}/transfer", response_model=EngineDetailOut)
async def transfer_engine(
    payload: EngineTransferRequest,
    user: CurrentUser,
    engine: PathEngine,
) -> EngineDetailOut:
    """Give an engine, with its versions, images, ratings and games, to another
    account (owner or admin). Refused while it has games pending or playing."""
    return await engine_queries.detail(
        await engines.transfer_engine(user, engine, payload.new_owner)
    )


@router.patch(
    "/user/{login}/{engine_name}/version/{version_id}", response_model=EngineDetailOut
)
async def update_engine_version(
    version_id: UUID,
    payload: EngineVersionUpdateRequest,
    user: CurrentUser,
    engine: PathEngine,
) -> EngineDetailOut:
    """Rename one uploaded version or change its release date (owner or admin)."""
    await engines.edit_version(user, engine, version_id, payload)
    return await engine_queries.detail(engine)


@router.delete("/user/{login}/{engine_name}/version/{version_id}", status_code=204)
async def delete_engine_version(
    version_id: UUID,
    user: CurrentUser,
    engine: PathEngine,
) -> None:
    """Delete one uploaded version and its registry image (owner/admin).
    Refused while that version has a game pending or playing."""
    await engines.delete_version(user, engine, version_id)
