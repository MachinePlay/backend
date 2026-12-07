from collections.abc import Sequence
from uuid import UUID

from beanie.operators import In, Or

from app.documents import ref_field, ref_id
from app.engines.models import EngineVersion
from app.exceptions import NotFoundError
from app.games.models import Game, GameFields, GameStatus, GameSummary
from app.games.schemas import GameDetailOut, GameOut
from app.ratings import service as ratings
from app.runners import connections
from app.runners.models import Runner
from app.tournaments.models import Tournament


async def to_out(docs: Sequence[GameFields]) -> list[GameOut]:
    ids = list({g.tournament_id for g in docs if g.tournament_id is not None})
    names = (
        {t.id: t.name for t in await Tournament.find({"_id": {"$in": ids}}).to_list()}
        if ids
        else {}
    )
    out = []
    for g in docs:
        row = GameOut.model_validate(g)
        row.tournament_name = names.get(g.tournament_id) if g.tournament_id else None
        out.append(row)
    return out


def involving(engine_ids: list[UUID]) -> Or:
    """Filter for games with any of these engines on either side."""
    return Or(
        In(ref_field(Game.white), engine_ids), In(ref_field(Game.black), engine_ids)
    )


async def recent_games(engine_ids: list[UUID], limit: int = 20) -> list[GameSummary]:
    if not engine_ids:
        return []
    return (
        await Game.find(involving(engine_ids))
        .sort("-created_at")
        .limit(limit)
        .project(GameSummary)
        .to_list()
    )


async def list_games(limit: int) -> list[GameSummary]:
    """Every playing game, then the `limit` most recently finished ones."""
    playing = (
        await Game.find(Game.status == GameStatus.PLAYING)
        .sort("-created_at")
        .project(GameSummary)
        .to_list()
    )
    finished = (
        await Game.find(In(Game.status, [GameStatus.ENDED, GameStatus.ABORTED]))
        .sort("-ended_at")
        .limit(limit)
        .project(GameSummary)
        .to_list()
    )
    return playing + finished


async def get_game(game_id: UUID) -> Game:
    doc = await Game.get(game_id)
    if doc is None:
        raise NotFoundError("game not found")
    return doc


async def game_detail(game_id: UUID) -> GameDetailOut:
    doc = await get_game(game_id)
    [row] = await to_out([doc])
    detail = GameDetailOut.model_validate(
        {
            **row.model_dump(),
            "pgn": doc.pgn,
            "evals": doc.evals,
            "uci_tail": doc.uci_tail,
            "retried_as_id": ref_id(doc.retried_as) if doc.retried_as else None,
        }
    )
    if doc.runner_id is not None:
        runner = await Runner.get(doc.runner_id)
        if runner is not None:
            detail.runner_name = runner.name
            detail.runner_owner_id = ref_id(runner.owner)
            detail.runner_online = connections.find_online(runner.id) is not None
    cat = ratings.category(doc.tc)
    for side, vid in (("white", doc.white_version_id), ("black", doc.black_version_id)):
        version = await EngineVersion.get(vid)
        if version is not None:
            setattr(detail, f"{side}_current", version.ratings.get(cat))
    return detail
