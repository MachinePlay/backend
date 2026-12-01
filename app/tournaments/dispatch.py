import asyncio
import logging
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from beanie.operators import In
from machineplay.schemas import GameEndEvent, GameStatus

from app.documents import ref_field, utcnow
from app.engines.models import EngineVersion
from app.exceptions import RunnerUnavailableError
from app.games import service as games
from app.games.models import Game
from app.runners import connections
from app.runners.connections import RunnerConnection
from app.tournaments.models import Tournament, TournamentStatus

logger = logging.getLogger(__name__)

# Infrastructure aborts are retried. Engine faults stay ABORTED and don't count
# toward standings; retrying them could loop forever.
RETRYABLE_REASONS = ["runner disconnected", "backend restarted"]


# So a request-time and a hook-time dispatch can't both claim one PENDING game.
_dispatch_lock = asyncio.Lock()


async def mark_aborted(doc: Game, reason: str) -> None:
    doc.status = GameStatus.ABORTED
    doc.result = "*"
    doc.reason = reason
    doc.ended_at = utcnow()
    await doc.save()


async def _requeue(*games_filter: Mapping[str, Any] | bool) -> None:
    """Conditional on the abort, so a late call can't reset a game that a
    reconnect already dispatched again."""
    await Game.find(
        *games_filter,
        Game.status == GameStatus.ABORTED,
        In(Game.reason, RETRYABLE_REASONS),
    ).update(
        {
            "$set": {
                "status": GameStatus.PENDING,
                "result": None,
                "reason": None,
                "ended_at": None,
            }
        }
    )


async def _next_pending(tour: Tournament, limit: int) -> list[Game]:
    """Limited: thousands may be pending, and this runs on every game finish."""
    return (
        await Game.find(
            ref_field(Game.tournament) == tour.id, Game.status == GameStatus.PENDING
        )
        .sort("+tournament_seq", "+created_at")
        .limit(limit)
        .to_list()
    )


async def _versions_of(pending: list[Game]) -> dict[UUID, EngineVersion]:
    ids = {
        vid for doc in pending for vid in (doc.white_version_id, doc.black_version_id)
    }
    versions = await EngineVersion.find(In(EngineVersion.id, list(ids))).to_list()
    return {v.id: v for v in versions}


async def _dispatch_pending(conn: RunnerConnection, tour: Tournament) -> None:
    while not conn.is_full():
        pending = await _next_pending(tour, conn.max_games - conn.active_games)
        if not pending:
            return
        versions = await _versions_of(pending)
        for doc in pending:
            if conn.is_full():
                break
            wv = versions.get(doc.white_version_id)
            bv = versions.get(doc.black_version_id)
            if wv is None or bv is None:
                await mark_aborted(doc, "engine version missing")
                continue
            try:
                await games.schedule_game(doc, conn, wv, bv)
            except RunnerUnavailableError:
                # The next finish or reconnect picks up from here.
                return


async def dispatch_runner(runner_id: UUID) -> None:
    """Fill a runner's free slots from its running tournaments, oldest first,
    and complete any that have nothing left."""
    async with _dispatch_lock:
        conn = connections.find_online(runner_id)
        if conn is None:
            return  # resumes on reconnect
        tours = (
            await Tournament.find(
                ref_field(Tournament.runner) == runner_id,
                Tournament.status == TournamentStatus.RUNNING,
            )
            .sort("+created_at")
            .to_list()
        )
        for tour in tours:
            if not conn.is_full():
                await _dispatch_pending(conn, tour)
            await _maybe_complete(tour)


async def _maybe_complete(tour: Tournament) -> None:
    remaining = await Game.find(
        ref_field(Game.tournament) == tour.id,
        {"status": {"$in": [GameStatus.PENDING, GameStatus.PLAYING]}},
    ).count()
    if remaining == 0:
        tour.status = TournamentStatus.COMPLETED
        tour.ended_at = utcnow()
        await tour.save()
        logger.info("tournament=%s completed", tour.id)


async def on_game_finished(game_id: UUID, event: GameEndEvent) -> None:
    doc = await Game.get(game_id)
    if doc is None:
        return
    if doc.tournament_id is not None:
        tour = await Tournament.get(doc.tournament_id)
        if (
            tour is not None
            and tour.status == TournamentStatus.RUNNING
            and event.status == GameStatus.ABORTED
            and event.reason in RETRYABLE_REASONS
        ):
            await _requeue(Game.id == game_id)
    if doc.runner_id is not None:
        await dispatch_runner(doc.runner_id)


async def on_runner_connected(runner_id: UUID) -> None:
    tours = await Tournament.find(
        ref_field(Tournament.runner) == runner_id,
        Tournament.status == TournamentStatus.RUNNING,
    ).to_list()
    for tour in tours:
        await _requeue(ref_field(Game.tournament) == tour.id)
    await dispatch_runner(runner_id)
