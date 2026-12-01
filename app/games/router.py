from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from app.auth.dependencies import CurrentUser
from app.games import queries as game_queries, service as games
from app.games.schemas import (
    GameDetailOut,
    GameOut,
    StartGameRequest,
    StartGameResponse,
)

router = APIRouter(tags=["Games"])


@router.post("/game")
async def start_game(payload: StartGameRequest, user: CurrentUser) -> StartGameResponse:
    return await games.start_game(user, payload)


@router.post("/game/{game_id}/cancel", status_code=204)
async def cancel_game(game_id: UUID, user: CurrentUser) -> None:
    """Stop a running game: aborts it and kills its engine containers."""
    await games.cancel_game(user, game_id)


@router.get("/game", response_model=list[GameOut])
async def list_games(limit: Annotated[int, Query(ge=1, le=200)] = 50) -> list[GameOut]:
    return await game_queries.to_out(await game_queries.list_games(limit))


@router.get("/game/{game_id}", response_model=GameDetailOut)
async def get_game(game_id: UUID) -> GameDetailOut:
    return await game_queries.game_detail(game_id)
