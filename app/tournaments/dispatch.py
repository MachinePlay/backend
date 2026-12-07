"""One worker per online runner fills its free slots from its running
tournaments. It starts with the runner's session and wakes when a game on the
runner ends or a tournament is created there."""

import logging
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from beanie.operators import In
from machineplay.schemas import GameStatus

from app import signals
from app.documents import ref_field, utcnow
from app.engines.models import EngineVersion
from app.exceptions import RunnerUnavailableError
from app.games import lifecycle, service as games
from app.games.models import Game
from app.ratings import service as ratings
from app.runners import connections
from app.runners.connections import RunnerConnection
from app.tournaments.models import Tournament, TournamentStatus

logger = logging.getLogger(__name__)

# Infrastructure aborts are retried. Engine faults stay ABORTED and don't count
# toward standings; retrying them could loop forever.
RETRYABLE_REASONS = ["runner disconnected", "backend restarted"]


async def _requeue(*games_filter: Mapping[str, Any] | bool) -> None:
    """Conditional on the abort, so it can't reset a game that was dispatched
    again."""
    await lifecycle.transition(
        *games_filter,
        In(Game.reason, RETRYABLE_REASONS),
        from_=GameStatus.ABORTED,
        to=GameStatus.PENDING,
        result=None,
        reason=None,
        ended_at=None,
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
                await lifecycle.abort_pending(
                    Game.id == doc.id, reason="engine version missing"
                )
                continue
            try:
                await games.schedule_game(doc, conn, wv, bv)
            except RunnerUnavailableError:
                # The next finish or reconnect picks up from here.
                return


def start_worker(conn: RunnerConnection) -> signals.Worker:
    return signals.start(conn.runner_id, lambda: _serve(conn))


async def _serve(conn: RunnerConnection) -> None:
    """Retry infrastructure aborts, fill free slots from running tournaments,
    oldest first, and complete any that have nothing left."""
    if not connections.is_current(conn):
        return
    tours = (
        await Tournament.find(
            ref_field(Tournament.runner) == conn.runner_id,
            Tournament.status == TournamentStatus.RUNNING,
        )
        .sort("+created_at")
        .to_list()
    )
    if not tours:
        return
    await _requeue(In(ref_field(Game.tournament), [tour.id for tour in tours]))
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
        # The page stops polling once it reads COMPLETED, so rate first.
        await ratings.rate_unrated()
        tour.status = TournamentStatus.COMPLETED
        tour.ended_at = utcnow()
        await tour.save()
        logger.info("tournament=%s completed", tour.id)
