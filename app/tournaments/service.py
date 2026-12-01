"""Tournaments: pairing schedules played as ordinary single games on one runner.

All pairings are inserted as PENDING games up front and dispatched as runner
slots free up, driven by two hooks: a finished game fills its slot (re-queueing
infrastructure aborts), and a reconnecting runner resumes its tournaments.
"""

import logging
import random
from uuid import UUID

from machineplay.schemas import GameStatus, StopGame

from app.books import service as books
from app.documents import ref_field, ref_id, utcnow
from app.engines import service as engines
from app.engines.models import Engine, EngineVersion
from app.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.games import service as games
from app.games.models import Game
from app.runners import connections
from app.runners.models import Runner
from app.streaming import lifecycle
from app.tournaments import queries as tournament_queries
from app.tournaments.dispatch import dispatch_runner, mark_aborted
from app.tournaments.models import (
    Tournament,
    TournamentFormat,
    TournamentParticipant,
    TournamentStatus,
)
from app.tournaments.pairings import gauntlet_order, round_robin_order
from app.tournaments.schemas import TournamentCreateRequest
from app.users.models import User

logger = logging.getLogger(__name__)

# Capped on total games, since round-robin pairings grow quadratically. A
# finished game doc runs to ~30KB, and past ~2000 games elo error bars
# (~±13) stop shrinking usefully.
MAX_GAMES_PER_TOURNAMENT = 2000


async def create_tournament(user: User, payload: TournamentCreateRequest) -> Tournament:
    name = payload.name.strip()
    if not name:
        raise ConflictError("tournament name is required")
    if not games.TC_RE.fullmatch(payload.tc):
        raise ConflictError("invalid time control (expected 'base+inc')")
    if payload.games_per_pairing < 1:
        raise ConflictError("games_per_pairing must be at least 1")

    n = len(payload.entries)
    if n < 2:
        raise ConflictError("a tournament needs at least 2 participants")

    head: int | None = None
    if payload.format == TournamentFormat.GAUNTLET:
        head = payload.gauntlet_head_index
        if head is None or not 0 <= head < n:
            raise ConflictError("a gauntlet needs a head chosen among the participants")

    runner = connections.get_online(payload.runner_id)
    book = await books.resolve(payload.book)
    book_seed = random.randrange(2**31)
    lines = books.order(book, book_seed) if book is not None else []

    # Positional, so pairing indices address them even when an engine repeats.
    engines_ordered: list[Engine] = []
    versions_ordered: list[EngineVersion] = []
    participants: list[TournamentParticipant] = []
    seen: set[tuple[UUID, UUID]] = set()
    for entry in payload.entries:
        engine = await Engine.get(entry.engine_id)
        if engine is None:
            raise NotFoundError(f"engine {entry.engine_id} not found")
        version = await engines.resolve_version(engine, entry.version_id)
        if (engine.id, version.id) in seen:
            raise ConflictError(
                f"{engine.name!r} {version.version!r} is entered more than once"
            )
        seen.add((engine.id, version.id))
        engines_ordered.append(engine)
        versions_ordered.append(version)
        participants.append(
            TournamentParticipant(
                engine=engine,
                engine_name=engine.name,
                version=version,
                version_name=version.version,
            )
        )

    if payload.format == TournamentFormat.GAUNTLET:
        assert head is not None
        order = gauntlet_order(n, head, payload.games_per_pairing)
    else:
        order = round_robin_order(n, payload.games_per_pairing)

    if len(order) > MAX_GAMES_PER_TOURNAMENT:
        raise ConflictError(
            f"{len(order)} games is over the {MAX_GAMES_PER_TOURNAMENT} per "
            f"tournament limit ({len(order) // payload.games_per_pairing} "
            f"pairings x {payload.games_per_pairing} games)"
        )

    tour = Tournament(
        name=name,
        creator=user,
        created_by=user.login,
        runner=Runner.link_from_id(runner.runner_id),
        tc=payload.tc,
        format=payload.format,
        rated=payload.rated,
        games_per_pairing=payload.games_per_pairing,
        gauntlet_head=participants[head].version if head is not None else None,
        book=book.slug if book is not None else None,
        book_seed=book_seed,
        participants=participants,
    )
    await tour.insert()

    # One insert: 2000 round trips would keep the POST open for seconds.
    await Game.insert_many(
        [
            games.build_game(
                engines_ordered[pairing.white],
                engines_ordered[pairing.black],
                versions_ordered[pairing.white],
                versions_ordered[pairing.black],
                tc=payload.tc,
                creator=user,
                runner_id=runner.runner_id,
                tournament=tour,
                tournament_seq=seq,
                rated=tour.rated,
                book=tour.book,
                # Wraps when there are more rounds than lines.
                opening_moves=(lines[pairing.opening % len(lines)] if lines else []),
            )
            for seq, pairing in enumerate(order)
        ]
    )

    logger.info(
        "created tournament=%s %s %d players %d games by %s on runner=%s",
        tour.id,
        payload.format,
        n,
        len(order),
        user.login,
        runner.runner_id,
    )
    await dispatch_runner(runner.runner_id)
    return tour


async def cancel_tournament(user: User, tournament_id: UUID) -> None:
    tour = await tournament_queries.get_tournament(tournament_id)
    if tour.status != TournamentStatus.RUNNING:
        raise ConflictError("tournament is not running")
    if ref_id(tour.creator) != user.id and not user.is_admin:
        raise ForbiddenError("only the creator can cancel this tournament")

    await abort_tournament(tour, "tournament cancelled")
    logger.info("tournament=%s cancelled by %s", tour.id, user.login)


async def abort_tournament(tour: Tournament, reason: str) -> None:
    """`cancel_tournament` without the permission check."""
    # First, so game-finished hooks don't re-dispatch it.
    tour.status = TournamentStatus.ABORTED
    tour.ended_at = utcnow()
    await tour.save()

    playing = await Game.find(
        ref_field(Game.tournament) == tour.id, Game.status == GameStatus.PLAYING
    ).to_list()
    for doc in playing:
        conn = connections.find_by_game(doc.id)
        await lifecycle.abort_game(doc.id, reason=reason)
        if conn is not None:
            await conn.scheduled_commands.put(StopGame(game_id=doc.id))

    pending = await Game.find(
        ref_field(Game.tournament) == tour.id, Game.status == GameStatus.PENDING
    ).to_list()
    for doc in pending:
        await mark_aborted(doc, reason)
