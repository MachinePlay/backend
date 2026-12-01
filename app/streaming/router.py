from collections.abc import AsyncIterable
from uuid import UUID

from fastapi import APIRouter, WebSocket
from fastapi.sse import EventSourceResponse
from machineplay import schemas

from app.runners.schemas import RunnerLiveEvent
from app.streaming import session, sse
from app.streaming.schemas import LiveStreamEvent

router = APIRouter(tags=["Live streaming"])


@router.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await session.runner_session(ws)


@router.get(
    "/stream/game/{game_id}",
    response_class=EventSourceResponse,
    # Puts the event type in OpenAPI for the generated TS client.
    responses={200: {"model": schemas.GameStreamEvent}},
)
async def sse_stream(game_id: UUID) -> AsyncIterable[schemas.GameStreamEvent]:
    async for event in sse.game_event_stream(game_id):
        yield event


@router.get(
    "/stream/live",
    response_class=EventSourceResponse,
    responses={200: {"model": LiveStreamEvent}},
)
async def sse_live_stream() -> AsyncIterable[LiveStreamEvent]:
    async for event in sse.live_event_stream():
        yield event


@router.get(
    "/stream/runners",
    response_class=EventSourceResponse,
    responses={200: {"model": RunnerLiveEvent}},
)
async def sse_runner_stream() -> AsyncIterable[RunnerLiveEvent]:
    async for event in sse.runner_event_stream():
        yield event
