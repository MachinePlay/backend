"""One worker per online runner fills its free slots from the PENDING games
pinned to it: single games first, then tournament games. It starts with the
runner's session and wakes when a game on the runner ends or is queued there."""

import logging
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from beanie.operators import In, NotIn
from machineplay import schemas

from app import signals
from app.documents import ref_field, utcnow
from app.engines.models import EngineVersion
from app.exceptions import RunnerUnavailableError
from app.games import lifecycle, live
from app.games.models import AbortReason, Game, GameStatus
from app.ratings import service as ratings
from app.runners import connections
from app.runners.connections import RunnerConnection
from app.streaming.schemas import GameStartEvent
from app.streaming.streams import game_registry, live_stream
from app.tournaments.models import Tournament, TournamentStatus

logger = logging.getLogger(__name__)


def _start_command(
    doc: Game, white_version: EngineVersion, black_version: EngineVersion
) -> schemas.StartGame:
    return schemas.StartGame(
        game_id=doc.id,
        white=schemas.EngineImage(
            name=doc.white_name,
            repository=white_version.image_repository,
            digest=white_version.image_digest,
            memory_mb=doc.white_memory_mb,
            options=doc.white_options,
        ),
        black=schemas.EngineImage(
            name=doc.black_name,
            repository=black_version.image_repository,
            digest=black_version.image_digest,
            memory_mb=doc.black_memory_mb,
            options=doc.black_options,
        ),
        base=doc.tc.base,
        increment=doc.tc.inc,
        opening=list(doc.opening_moves),
    )


async def schedule_game(
    doc: Game,
    runner: RunnerConnection,
    white_version: EngineVersion,
    black_version: EngineVersion,
) -> None:
    """Reserve a slot on `runner`, send it the start command, mark it PLAYING."""
    if not connections.is_current(runner):
        raise RunnerUnavailableError(
            "runner went offline", details={"runner_id": str(runner.runner_id)}
        )
    if runner.draining:
        raise RunnerUnavailableError(
            "runner is shutting down", details={"runner_id": str(runner.runner_id)}
        )
    if runner.is_full():
        raise RunnerUnavailableError(
            "runner is at capacity",
            details={
                "runner_id": str(runner.runner_id),
                "active_games": runner.active_games,
                "max_games": runner.max_games,
            },
        )
    if not runner.has_memory_for(doc.memory_mb):
        raise RunnerUnavailableError(
            "runner's engine memory is taken",
            details={
                "runner_id": str(runner.runner_id),
                "memory_mb": doc.memory_mb,
                "engine_memory_mb": runner.engine_memory_mb,
            },
        )
    live.go_live(doc, runner)
    playing = False
    try:
        # Before the transition, so an abort's StopGame can only come after it.
        runner.outbox.send(_start_command(doc, white_version, black_version))
        started = await lifecycle.transition(
            Game.id == doc.id, from_=GameStatus.PENDING, to=GameStatus.PLAYING
        )
        if not started:
            logger.info("game=%s ended while being scheduled, stopping it", doc.id)
            runner.stop_game(doc.id)
            return
        doc.status = GameStatus.PLAYING
        # A runner that left meanwhile may never have got the StartGame; if so,
        # it won't list the game when it is back, and reconciling aborts it.
        if not runner.is_playing(doc.id):
            # Refused or ended during the transition; a no-op for the latter.
            await lifecycle.transition(
                Game.id == doc.id, from_=GameStatus.PLAYING, to=GameStatus.PENDING
            )
            return
        playing = True
        start = GameStartEvent(white_name=doc.white_name, black_name=doc.black_name)
        game_registry.get_game(doc.id).broadcast(start)
        live_stream.broadcast(doc.id, start)
    finally:
        if not playing:
            await live.release(doc.id)
    logger.info("scheduled game=%s on runner=%s", doc.id, runner.runner_id)


# Plays of one pairing, the first included.
MAX_ATTEMPTS = 3

# What a retry keeps: the pairing, its place and its opening.
_CARRIED = [
    "white",
    "black",
    "white_name",
    "black_name",
    "white_version",
    "black_version",
    "white_version_name",
    "black_version_name",
    "creator",
    "runner",
    "tc",
    "white_memory_mb",
    "black_memory_mb",
    "white_options",
    "black_options",
    "tournament",
    "tournament_seq",
    "rated",
    "book",
    "opening_moves",
]


async def _retry(*games_filter: Mapping[str, Any] | bool) -> None:
    """A new PENDING game for each matching game that infrastructure aborted
    (P3), up to MAX_ATTEMPTS. Only this runner's worker retries its
    tournaments' games, so no two passes race for one."""
    aborted = await Game.find(
        *games_filter,
        Game.status == GameStatus.ABORTED,
        In(Game.abort_reason, [r for r in AbortReason if r.retryable]),
        ref_field(Game.retried_as) == None,
        Game.attempt < MAX_ATTEMPTS,
    ).to_list()
    for doc in aborted:
        retry = await Game(
            **{name: getattr(doc, name) for name in _CARRIED},
            attempt=doc.attempt + 1,
        ).insert()
        await Game.find_one(Game.id == doc.id).update(
            {"$set": {"retried_as": Game.link_from_id(retry.id).to_ref()}}
        )
        logger.info("game=%s retried as game=%s", doc.id, retry.id)


async def _versions_of(pending: list[Game]) -> dict[UUID, EngineVersion]:
    ids = {
        vid for doc in pending for vid in (doc.white_version_id, doc.black_version_id)
    }
    versions = await EngineVersion.find(In(EngineVersion.id, list(ids))).to_list()
    return {v.id: v for v in versions}


async def _fill(
    conn: RunnerConnection, *queue: Mapping[str, Any] | bool, order: list[str]
) -> None:
    """Schedule the PENDING games matching `queue`, in `order`, until the
    runner is full. Limited: thousands may be pending. Each game is tried once
    per pass, so one the runner refuses waits for the next wake-up, as does the
    queue behind a game its free engine memory can't take yet. A game the
    runner could never hold is aborted."""
    tried: list[UUID] = []
    while not conn.is_full() and not conn.draining:
        pending = (
            await Game.find(
                Game.status == GameStatus.PENDING, NotIn(Game.id, tried), *queue
            )
            .sort(*order)
            .limit(conn.max_games - conn.active_games)
            .to_list()
        )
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
                    Game.id == doc.id, reason=AbortReason.ENGINE_VERSION_MISSING
                )
                continue
            if not conn.can_hold(doc.memory_mb):
                await lifecycle.abort_pending(
                    Game.id == doc.id, reason=AbortReason.OVER_MEMORY_BUDGET
                )
                continue
            if (doc.white_options or doc.black_options) and not conn.takes_options:
                await lifecycle.abort_pending(
                    Game.id == doc.id, reason=AbortReason.OPTIONS_UNSUPPORTED
                )
                continue
            tried.append(doc.id)
            try:
                await schedule_game(doc, conn, wv, bv)
            except RunnerUnavailableError:
                # The next finish or reconnect picks up from here.
                return


def start_worker(conn: RunnerConnection) -> signals.Worker:
    return signals.start(conn.runner_id, lambda: _serve(conn))


async def _serve(conn: RunnerConnection) -> None:
    """Retry infrastructure aborts of running tournaments, fill free slots
    with single games, then tournament games, oldest tournament first, and
    complete tournaments that have nothing left."""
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
    if tours:
        await _retry(In(ref_field(Game.tournament), [tour.id for tour in tours]))
    await _fill(
        conn,
        ref_field(Game.tournament) == None,
        ref_field(Game.runner) == conn.runner_id,
        order=["+created_at"],
    )
    for tour in tours:
        await _fill(
            conn,
            ref_field(Game.tournament) == tour.id,
            order=["+tournament_seq", "+created_at"],
        )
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
