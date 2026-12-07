"""Creating and scheduling games: separate steps so tournaments
can insert games up front and dispatch them as runner slots free up."""

import logging
import random
from uuid import UUID

from machineplay import schemas
from machineplay.schemas import GameStatus

from app.books import service as books
from app.documents import ref_id, utcnow
from app.engines.models import Engine, EngineVersion
from app.engines.service import resolve_version
from app.exceptions import (
    ConflictError,
    ForbiddenError,
    InvalidError,
    RunnerUnavailableError,
)
from app.fields import TimeControl
from app.games import lifecycle, queries as game_queries
from app.games.models import Game
from app.games.schemas import StartGameRequest, StartGameResponse
from app.runners import connections
from app.runners.connections import RunnerConnection
from app.runners.models import Runner
from app.streaming import streams
from app.tournaments.models import Tournament
from app.users.models import User

logger = logging.getLogger(__name__)


def build_game(
    white: Engine,
    black: Engine,
    white_version: EngineVersion,
    black_version: EngineVersion,
    tc: TimeControl,
    creator: User,
    runner_id: UUID | None = None,
    tournament: Tournament | None = None,
    tournament_seq: int | None = None,
    rated: bool = False,
    book: str | None = None,
    opening_moves: list[str] | None = None,
) -> Game:
    """An unsaved PENDING Game, so a tournament can insert its schedule in one
    batch."""
    return Game(
        white=white,
        black=black,
        white_name=white.name,
        black_name=black.name,
        white_version=white_version,
        black_version=black_version,
        white_version_name=white_version.version,
        black_version_name=black_version.version,
        creator=creator,
        runner=Runner.link_from_id(runner_id) if runner_id is not None else None,
        tournament=tournament,
        tournament_seq=tournament_seq,
        rated=rated,
        book=book,
        opening_moves=opening_moves or [],
        tc=tc,
    )


async def create_game(
    white: Engine,
    black: Engine,
    white_version: EngineVersion,
    black_version: EngineVersion,
    tc: TimeControl,
    creator: User,
    runner_id: UUID | None = None,
    book: str | None = None,
    opening_moves: list[str] | None = None,
) -> Game:
    doc = build_game(
        white,
        black,
        white_version,
        black_version,
        tc,
        creator,
        runner_id,
        book=book,
        opening_moves=opening_moves,
    )
    await doc.insert()
    return doc


def _start_command(
    doc: Game, white_version: EngineVersion, black_version: EngineVersion
) -> schemas.StartGame:
    return schemas.StartGame(
        game_id=doc.id,
        white=schemas.EngineConfig(
            name=doc.white_name,
            repository=white_version.image_repository,
            digest=white_version.image_digest,
        ),
        black=schemas.EngineConfig(
            name=doc.black_name,
            repository=black_version.image_repository,
            digest=black_version.image_digest,
        ),
        tc=doc.tc,
        opening=list(doc.opening_moves),
    )


async def schedule_game(
    doc: Game,
    runner: RunnerConnection,
    white_version: EngineVersion,
    black_version: EngineVersion,
) -> None:
    """Reserve a slot on `runner`, send it the start command, mark it PLAYING.

    No await between the capacity check and `track_game`, so concurrent
    schedulers can't oversubscribe a runner.
    """
    if not connections.is_current(runner):
        raise RunnerUnavailableError(
            "runner went offline", details={"runner_id": str(runner.runner_id)}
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
    runner.track_game(doc.id)
    streams.game_registry.register_game(doc.id)
    # Before the transition, so an abort's StopGame can only come after it.
    runner.outbox.send(_start_command(doc, white_version, black_version))
    started = await lifecycle.transition(
        Game.id == doc.id, from_=GameStatus.PENDING, to=GameStatus.PLAYING
    )
    if not started:
        logger.info("game=%s ended while being scheduled, stopping it", doc.id)
        runner.outbox.send(schemas.StopGame(game_id=doc.id))
        runner.untrack_game(doc.id)
        streams.game_registry.unregister(doc.id)
        return
    doc.status = GameStatus.PLAYING
    if not connections.is_current(runner):
        # Its cleanup ran during the transition and saw a PENDING game. No
        # hooks: the caller may hold the dispatch lock, and a reconnect requeues.
        runner.untrack_game(doc.id)
        streams.game_registry.unregister(doc.id)
        await lifecycle.transition(
            Game.id == doc.id,
            from_=GameStatus.PLAYING,
            to=GameStatus.ABORTED,
            result="*",
            reason="runner disconnected",
            ended_at=utcnow(),
        )
        raise RunnerUnavailableError(
            "runner went offline", details={"runner_id": str(runner.runner_id)}
        )
    logger.info("scheduled game=%s on runner=%s", doc.id, runner.runner_id)


async def start_game(user: User, payload: StartGameRequest) -> StartGameResponse:
    logger.info("start_game requested by user=%s", user.login)
    white = await Engine.get(payload.white_engine_id)
    black = await Engine.get(payload.black_engine_id)
    if white is None or black is None:
        raise InvalidError("engine not found")

    white_version = await resolve_version(white, payload.white_version_id)
    black_version = await resolve_version(black, payload.black_version_id)

    runner = connections.get_online(payload.runner_id)
    # A one-off game has no colour-reversed twin, so any random line will do.
    book = await books.resolve(payload.book)
    opening = random.choice(book.lines) if book is not None and book.lines else []
    doc = await create_game(
        white,
        black,
        white_version,
        black_version,
        tc=payload.tc,
        creator=user,
        runner_id=runner.runner_id,
        book=book.slug if book is not None else None,
        opening_moves=opening,
    )
    try:
        await schedule_game(doc, runner, white_version, black_version)
    except Exception:
        await doc.delete()
        raise

    return StartGameResponse(
        id=doc.id,
        white=white.id,
        black=black.id,
    )


async def _can_cancel(user: User, doc: Game) -> bool:
    if user.is_admin or doc.creator_id == user.id:
        return True
    runner = await Runner.get(doc.runner_id) if doc.runner_id is not None else None
    return runner is not None and ref_id(runner.owner) == user.id


async def cancel_game(user: User, game_id: UUID) -> None:
    doc = await game_queries.get_game(game_id)
    if not await _can_cancel(user, doc):
        raise ForbiddenError(
            "only the game's creator, its runner's owner or an admin can cancel it"
        )
    if doc.status != GameStatus.PLAYING:
        raise ConflictError("game is not playing")
    logger.info("cancel_game game=%s by user=%s", game_id, user.login)
    await lifecycle.abort_game(game_id, reason="cancelled")
