"""The runner WebSocket session: one connected runner's whole lifecycle."""

import logging

from fastapi import WebSocket
from machineplay import schemas
from machineplay.play_protocol import REFUSED

from app import signals, ws as app_ws
from app.exceptions import NotFoundError
from app.games.lifecycle import abort_game, finish_game, persist_event, unschedule
from app.games.models import AbortReason, Game, GameStatus
from app.runners import connections, dispatch, service as runners
from app.runners.connections import RunnerConnection
from app.runners.schemas import RunnerTelemetry
from app.streaming.schemas import (
    EngineInfoEvent,
    GameEndEvent,
    GameStreamEvent,
    MoveEvent,
    UciLogEvent,
    snapshot_event,
)
from app.streaming.streams import game_registry, live_stream

logger = logging.getLogger(__name__)


async def runner_session(ws: WebSocket) -> None:
    opened = await app_ws.accept(ws, schemas.Hello)
    if opened is None:
        return
    user, hello = opened
    doc = await runners.upsert_on_connect(
        user, hello.runner_id, hello.name, hello.max_games, hello.hardware
    )
    if doc is None:
        await ws.close(REFUSED, "this runner id belongs to another account")
        return

    runner = connections.mark_online(hello.runner_id, hello.max_games)
    logger.info(
        "runner connected id=%s name=%s owner=%s max_games=%d",
        hello.runner_id,
        doc.name,
        user.login,
        hello.max_games,
    )

    async def receive(text: str) -> bool:
        message = schemas.parse_runner(text)
        if message is None:
            return False
        if isinstance(message, schemas.Telemetry):
            runner.update_telemetry(
                RunnerTelemetry.model_validate(message, from_attributes=True)
            )
            connections.runner_stream.broadcast(connections.live_event(runner))
        elif isinstance(message, schemas.Hello):
            logger.warning("unexpected duplicate hello from runner")
        else:
            await on_game_message(runner, message)
        return True

    dispatcher = dispatch.start_worker(runner)
    try:
        await app_ws.serve(ws, runner.outbox, receive)
        logger.info("runner disconnected id=%s", hello.runner_id)
    finally:
        # Offline first, so nothing new is scheduled onto it. A runner that
        # already reconnected stays online.
        connections.mark_offline(runner)
        await dispatcher.stop()
        for game_id in runner.game_ids():
            await abort_game(game_id, AbortReason.RUNNER_DISCONNECTED)
        await runners.touch_last_seen(hello.runner_id)


async def on_game_message(
    runner: RunnerConnection, message: schemas.GameMessage
) -> None:
    game_id = message.game_id
    if not runner.is_playing(game_id):
        if isinstance(message, schemas.GameEnd | schemas.GameAbort):
            # Usually the answer to a StopGame: the runner has a slot free now.
            signals.runner_due(runner.runner_id)
        else:
            logger.warning(
                "runner=%s sent %s for game=%s it doesn't play",
                runner.runner_id,
                message.type,
                game_id,
            )
        return

    match message:
        case schemas.RefuseGame(reason=reason):
            logger.warning(
                "runner=%s refused game=%s: %s", runner.runner_id, game_id, reason
            )
            await unschedule(game_id)
        case schemas.GameEnd():
            await finish_game(
                game_id,
                GameEndEvent(
                    result=message.result,
                    pgn=message.pgn,
                    status=GameStatus.ENDED,
                    reason=message.termination,
                ),
            )
        case schemas.GameAbort(code=code, detail=detail):
            known = AbortReason(code) if code in AbortReason else None
            await finish_game(
                game_id,
                GameEndEvent(
                    result="*",
                    status=GameStatus.ABORTED,
                    reason=detail or code.replace("_", " "),
                ),
                abort_reason=known,
            )
        case _:
            await publish(message)


async def publish(
    message: schemas.Snapshot | schemas.Move | schemas.EngineInfo | schemas.UciLog,
) -> None:
    """Persist what the runner reported, then fan it out to browsers."""
    try:
        game = game_registry.get_game(message.game_id)
    except NotFoundError:
        logger.warning("event for unregistered game_id=%s", message.game_id)
        return
    event: GameStreamEvent
    match message:
        case schemas.Snapshot():
            await persist_event(message.game_id, message)
            doc = await Game.get(message.game_id)
            if doc is None:
                return
            event = snapshot_event(doc)
        case schemas.Move():
            await persist_event(message.game_id, message)
            event = MoveEvent.model_validate(message, from_attributes=True)
        case schemas.EngineInfo():
            event = EngineInfoEvent.model_validate(message, from_attributes=True)
        case schemas.UciLog():
            event = UciLogEvent(lines=message.lines)
    game.broadcast(event)
    live_stream.broadcast(message.game_id, event)
