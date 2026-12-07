from uuid import UUID

from beanie.operators import In

from app.books.models import Book
from app.documents import ref_field, ref_id
from app.engines.models import EngineVersion
from app.exceptions import NotFoundError
from app.games import queries as game_queries
from app.games.models import Game, GameStatus, GameSummary
from app.ratings import service as ratings
from app.runners import connections
from app.runners.models import Runner
from app.tournaments.models import Tournament, TournamentStatus
from app.tournaments.schemas import (
    TournamentDetailOut,
    TournamentGameRow,
    TournamentGamesOut,
    TournamentOut,
    TournamentParticipantOut,
)
from app.tournaments.standings import (
    compute_progress,
    compute_standings,
    estimate_remaining_seconds,
    outcome_counts,
)


async def get_tournament(tournament_id: UUID) -> Tournament:
    tour = await Tournament.get(tournament_id)
    if tour is None:
        raise NotFoundError("tournament not found")
    return tour


async def _runner_slots(runner_id: UUID) -> int:
    conn = connections.find_online(runner_id)
    if conn is not None:
        return conn.max_games
    doc = await Runner.get(runner_id)
    return doc.max_games if doc is not None else 0


async def tournament_detail(tournament_id: UUID) -> TournamentDetailOut:
    """Everything the tournament page shows except the paged pairings list."""
    tour = await get_tournament(tournament_id)
    counts = await outcome_counts(tour.id)
    progress = compute_progress(counts)
    category = ratings.category(tour.tc)
    versions = await EngineVersion.find(
        {"_id": {"$in": [p.version_id for p in tour.participants]}}
    ).to_list()
    current = {v.id: v.ratings[category] for v in versions if category in v.ratings}
    book = await Book.find_one(Book.slug == tour.book) if tour.book else None
    live = (
        await Game.find(
            ref_field(Game.tournament) == tour.id, Game.status == GameStatus.PLAYING
        )
        .sort("+tournament_seq", "+created_at")
        .project(GameSummary)
        .to_list()
    )
    eta = (
        estimate_remaining_seconds(
            tour.tc,
            progress.pending + progress.playing,
            await _runner_slots(ref_id(tour.runner)),
        )
        if tour.status == TournamentStatus.RUNNING
        else None
    )
    return TournamentDetailOut(
        id=tour.id,
        name=tour.name,
        format=tour.format,
        status=tour.status,
        rated=tour.rated,
        rating_category=category,
        runner_id=ref_id(tour.runner),
        created_by=tour.created_by,
        tc=tour.tc,
        games_per_pairing=tour.games_per_pairing,
        gauntlet_head_version_id=(
            ref_id(tour.gauntlet_head) if tour.gauntlet_head is not None else None
        ),
        book=tour.book,
        book_name=book.name if book is not None else None,
        participants=[
            TournamentParticipantOut.model_validate(p) for p in tour.participants
        ],
        standings=compute_standings(tour, counts, current),
        progress=progress,
        live_games=await game_queries.to_out(live),
        eta_seconds=eta,
        created_at=tour.created_at,
        ended_at=tour.ended_at,
    )


async def tournament_games(
    tournament_id: UUID,
    status: GameStatus | None,
    limit: int,
    offset: int,
) -> TournamentGamesOut:
    await get_tournament(tournament_id)
    query = [
        ref_field(Game.tournament) == tournament_id,
        ref_field(Game.retried_as) == None,
    ]
    if status is not None:
        query.append(Game.status == status)
    total = await Game.find(*query).count()
    # Results read newest first; everything else in schedule order.
    finished = status in (GameStatus.ENDED, GameStatus.ABORTED)
    order = ("-ended_at", "+tournament_seq") if finished else ("+tournament_seq",)
    docs = (
        await Game.find(*query)
        .sort(*order, "+created_at")
        .skip(offset)
        .limit(limit)
        .project(GameSummary)
        .to_list()
    )
    return TournamentGamesOut(
        games=[TournamentGameRow.model_validate(g) for g in docs],
        total=total,
    )


async def list_tournaments(limit: int) -> list[TournamentOut]:
    docs = await Tournament.find_all().sort("-created_at").limit(limit).to_list()
    counts = await _game_counts([t.id for t in docs])
    return [
        TournamentOut(
            id=t.id,
            name=t.name,
            format=t.format,
            status=t.status,
            rated=t.rated,
            rating_category=ratings.category(t.tc),
            tc=t.tc,
            runner_id=ref_id(t.runner),
            created_by=t.created_by,
            participant_count=len(t.participants),
            games_total=counts.get(t.id, (0, 0))[0],
            games_completed=counts.get(t.id, (0, 0))[1],
            created_at=t.created_at,
            ended_at=t.ended_at,
        )
        for t in docs
    ]


async def _game_counts(tournament_ids: list[UUID]) -> dict[UUID, tuple[int, int]]:
    if not tournament_ids:
        return {}
    rows = (
        await Game.find(
            In(ref_field(Game.tournament), tournament_ids),
            ref_field(Game.retried_as) == None,
        )
        .aggregate(
            [
                {
                    "$group": {
                        "_id": "$tournament.$id",
                        "total": {"$sum": 1},
                        "completed": {
                            "$sum": {"$cond": [{"$eq": ["$status", "ended"]}, 1, 0]}
                        },
                    }
                },
            ]
        )
        .to_list()
    )
    return {row["_id"]: (row["total"], row["completed"]) for row in rows}
