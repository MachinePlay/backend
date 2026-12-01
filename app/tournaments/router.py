from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from machineplay import schemas

from app.auth.dependencies import CurrentUser
from app.tournaments import queries as tournament_queries, service as tournaments
from app.tournaments.schemas import (
    MAX_GAMES_PER_TOURNAMENT,
    TournamentCreateRequest,
    TournamentDetailOut,
    TournamentGamesOut,
    TournamentOut,
)

router = APIRouter(tags=["Tournaments"])


@router.post("/tournament", response_model=TournamentDetailOut)
async def create_tournament(
    payload: TournamentCreateRequest, user: CurrentUser
) -> TournamentDetailOut:
    """Create a tournament and start dispatching its pairings onto the runner."""
    tour = await tournaments.create_tournament(user, payload)
    return await tournament_queries.tournament_detail(tour.id)


@router.get("/tournament", response_model=list[TournamentOut])
async def list_tournaments(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[TournamentOut]:
    return await tournament_queries.list_tournaments(limit)


@router.get("/tournament/{tournament_id}", response_model=TournamentDetailOut)
async def get_tournament(tournament_id: UUID) -> TournamentDetailOut:
    """Tournament detail: participants, computed standings, and its games."""
    return await tournament_queries.tournament_detail(tournament_id)


@router.get("/tournament/{tournament_id}/games", response_model=TournamentGamesOut)
async def get_tournament_games(
    tournament_id: UUID,
    status: schemas.GameStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=MAX_GAMES_PER_TOURNAMENT)] = 0,
) -> TournamentGamesOut:
    """A page of the tournament's pairings, in schedule order."""
    return await tournament_queries.tournament_games(
        tournament_id, status, limit, offset
    )


@router.post("/tournament/{tournament_id}/cancel", status_code=204)
async def cancel_tournament(tournament_id: UUID, user: CurrentUser) -> None:
    """Stop a running tournament (creator or admin only)."""
    await tournaments.cancel_tournament(user, tournament_id)
