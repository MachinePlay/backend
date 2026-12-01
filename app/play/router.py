from collections.abc import AsyncIterable
from uuid import UUID

from fastapi import APIRouter, WebSocket
from fastapi.sse import EventSourceResponse

from app.auth.dependencies import CurrentUser
from app.play import service as play, session
from app.play.schemas import (
    HumanGameOut,
    MoveRequest,
    NewGameRequest,
    NewGameResponse,
    PlayEvent,
)

router = APIRouter(tags=["Play"])


@router.websocket("/play/ws")
async def play_ws(ws: WebSocket) -> None:
    await session.host_session(ws)


@router.get("/play/{game_id}")
async def get_human_game(game_id: UUID) -> HumanGameOut:
    """Anyone with the link watches; only the owner moves."""
    return await play.game_out(game_id)


@router.post("/play/{game_id}/move", status_code=204)
async def play_move(game_id: UUID, payload: MoveRequest, user: CurrentUser) -> None:
    await play.play_move(user, game_id, payload.uci, payload.ply)


@router.post("/play/{game_id}/takeback", status_code=204)
async def take_back(game_id: UUID, user: CurrentUser) -> None:
    """Undo the human's last move, and the engine's answer if there is one."""
    await play.take_back(user, game_id)


@router.post("/play/{game_id}/retry", status_code=204)
async def retry_move(game_id: UUID, user: CurrentUser) -> None:
    """Restart the engine and have it search its last position again."""
    await play.retry(user, game_id)


@router.post("/play/{game_id}/resign", status_code=204)
async def resign(game_id: UUID, user: CurrentUser) -> None:
    await play.resign(user, game_id)


@router.post("/play/{game_id}/new")
async def new_human_game(
    game_id: UUID, payload: NewGameRequest, user: CurrentUser
) -> NewGameResponse:
    """Start over against the same engine, abandoning this game if unfinished."""
    return NewGameResponse(id=await play.new_game(user, game_id, payload.human_side))


@router.get(
    "/stream/play/{game_id}",
    response_class=EventSourceResponse,
    responses={200: {"model": PlayEvent}},
)
async def sse_play_stream(game_id: UUID) -> AsyncIterable[PlayEvent]:
    async for event in play.event_stream(game_id):
        yield event
