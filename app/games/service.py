"""Creating and cancelling games. A game is created PENDING, pinned to a
runner, whose dispatch worker (`runners/dispatch.py`) starts it."""

import logging
import random
from collections.abc import Sequence
from uuid import UUID

from machineplay.schemas import UciOption

from app import signals
from app.books import service as books
from app.documents import ref_field, ref_id
from app.engines.models import Engine, EngineVersion
from app.engines.service import resolve_version
from app.exceptions import ConflictError, ForbiddenError, InvalidError
from app.fields import TimeControl
from app.games import lifecycle, queries as game_queries
from app.games.models import AbortReason, Game, GameStatus
from app.games.schemas import StartGameRequest, StartGameResponse
from app.runners import connections
from app.runners.models import Runner
from app.tournaments.models import Tournament
from app.users.models import User

logger = logging.getLogger(__name__)

# Single games waiting for a slot, per user.
MAX_QUEUED = 2


def build_game(
    white: Engine,
    black: Engine,
    white_version: EngineVersion,
    black_version: EngineVersion,
    tc: TimeControl,
    creator: User,
    white_memory_mb: int,
    black_memory_mb: int,
    runner_id: UUID | None = None,
    tournament: Tournament | None = None,
    tournament_seq: int | None = None,
    rated: bool = False,
    white_options: Sequence[UciOption] = (),
    black_options: Sequence[UciOption] = (),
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
        white_memory_mb=white_memory_mb,
        black_memory_mb=black_memory_mb,
        white_options=list(white_options),
        black_options=list(black_options),
    )


async def start_game(user: User, payload: StartGameRequest) -> StartGameResponse:
    logger.info("start_game requested by user=%s", user.login)
    white = await Engine.get(payload.white_engine_id)
    black = await Engine.get(payload.black_engine_id)
    if white is None or black is None:
        raise InvalidError("engine not found")

    white_version = await resolve_version(white, payload.white_version_id)
    black_version = await resolve_version(black, payload.black_version_id)

    runner = connections.get_available(payload.runner_id)
    runner.check_memory(payload.white_memory_mb + payload.black_memory_mb)
    runner.check_options(payload.white_options, payload.black_options)
    queued = await Game.find(
        Game.status == GameStatus.PENDING,
        ref_field(Game.tournament) == None,
        ref_field(Game.creator) == user.id,
    ).count()
    if queued >= MAX_QUEUED:
        raise ConflictError(
            f"you already have {queued} games waiting for a slot",
            details={"queued": queued, "max_queued": MAX_QUEUED},
        )
    # A one-off game has no colour-reversed twin, so any random line will do.
    book = await books.resolve(payload.book)
    opening = random.choice(book.lines) if book is not None and book.lines else []
    doc = await build_game(
        white,
        black,
        white_version,
        black_version,
        tc=payload.tc,
        creator=user,
        white_memory_mb=payload.white_memory_mb,
        black_memory_mb=payload.black_memory_mb,
        white_options=payload.white_options,
        black_options=payload.black_options,
        runner_id=runner.runner_id,
        book=book.slug if book is not None else None,
        opening_moves=opening,
    ).insert()
    signals.runner_due(runner.runner_id)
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
    if doc.status not in (GameStatus.PENDING, GameStatus.PLAYING):
        raise ConflictError("game has already ended")
    logger.info("cancel_game game=%s by user=%s", game_id, user.login)
    await lifecycle.abort_games(Game.id == game_id, reason=AbortReason.CANCELLED)
