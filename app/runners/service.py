import logging
from uuid import UUID

from beanie.operators import In
from machineplay import schemas

from app.documents import ref_field, ref_id, utcnow
from app.exceptions import ForbiddenError, NotFoundError
from app.games import queries as game_queries
from app.games.models import Game, GameSummary
from app.runners import connections
from app.runners.models import Runner
from app.runners.schemas import RunnerDetailOut, RunnerOut, RunnerUpdateRequest
from app.users.models import User

logger = logging.getLogger(__name__)


async def upsert_on_connect(
    user: User,
    runner_id: UUID,
    name: str,
    max_games: int,
    hardware: schemas.HardwareInfo,
) -> Runner | None:
    """Create the runner's doc on first connect, or refresh what it reports.

    Name and description are only seeded, so the owner's edits survive. None if
    the id belongs to another owner.
    """
    doc = await Runner.get(runner_id)
    now = utcnow()
    if doc is None:
        doc = Runner(
            id=runner_id,
            owner=user,
            owner_login=user.login,
            name=name,
            max_games=max_games,
            hardware=hardware,
            last_seen_at=now,
        )
        await doc.insert()
        logger.info("registered new runner id=%s owner=%s", runner_id, user.login)
        return doc
    if ref_id(doc.owner) != user.id:
        logger.warning(
            "runner id=%s owned by %s; rejecting connect from %s",
            runner_id,
            doc.owner_login,
            user.login,
        )
        return None
    doc.max_games = max_games
    doc.hardware = hardware
    doc.last_seen_at = now
    await doc.save()
    return doc


async def touch_last_seen(runner_id: UUID) -> None:
    await Runner.find_one(Runner.id == runner_id).update(
        {"$set": {"last_seen_at": utcnow()}}
    )


async def _games_played(runner_ids: list[UUID]) -> dict[UUID, int]:
    rows = (
        await Game.find(
            In(ref_field(Game.runner), runner_ids),
            Game.status == schemas.GameStatus.ENDED,
        )
        .aggregate([{"$group": {"_id": "$runner.$id", "n": {"$sum": 1}}}])
        .to_list()
    )
    return {row["_id"]: row["n"] for row in rows}


def _to_out(doc: Runner, games_played: int = 0) -> RunnerOut:
    conn = connections.find_online(doc.id)
    return RunnerOut(
        runner_id=doc.id,
        name=doc.name,
        description=doc.description,
        owner_login=doc.owner_login,
        online=conn is not None,
        max_games=doc.max_games,
        active_games=conn.active_games if conn is not None else 0,
        last_seen_at=doc.last_seen_at,
        hardware=doc.hardware,
        telemetry=conn.latest_telemetry if conn is not None else None,
        games_played=games_played,
    )


async def to_out(docs: list[Runner]) -> list[RunnerOut]:
    played = await _games_played([d.id for d in docs])
    return [_to_out(doc, played.get(doc.id, 0)) for doc in docs]


async def list_runners() -> list[RunnerOut]:
    return await to_out(await Runner.find_all().sort("+created_at").to_list())


async def get_runner(runner_id: UUID) -> Runner:
    doc = await Runner.get(runner_id)
    if doc is None:
        raise NotFoundError("runner not found", details={"runner_id": str(runner_id)})
    return doc


async def runner_detail(runner_id: UUID) -> RunnerDetailOut:
    doc = await get_runner(runner_id)
    [row] = await to_out([doc])
    playing = (
        await Game.find(
            ref_field(Game.runner) == runner_id,
            Game.status == schemas.GameStatus.PLAYING,
        )
        .sort("+created_at")
        .project(GameSummary)
        .to_list()
    )
    recent = (
        await Game.find(
            ref_field(Game.runner) == runner_id,
            Game.status == schemas.GameStatus.ENDED,
        )
        .sort("-ended_at")
        .limit(10)
        .project(GameSummary)
        .to_list()
    )
    return RunnerDetailOut(
        **row.model_dump(),
        playing=await game_queries.to_out(playing),
        recent=await game_queries.to_out(recent),
    )


async def edit_runner(
    user: User, runner_id: UUID, patch: RunnerUpdateRequest
) -> RunnerOut:
    doc = await Runner.get(runner_id)
    if doc is None:
        raise NotFoundError("runner not found", details={"runner_id": str(runner_id)})
    if ref_id(doc.owner) != user.id:
        raise ForbiddenError("only the runner's owner can edit it")
    if patch.name is not None:
        doc.name = patch.name
    if patch.description is not None:
        doc.description = patch.description
    await doc.save()
    [out] = await to_out([doc])
    return out
