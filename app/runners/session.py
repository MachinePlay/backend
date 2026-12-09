"""The runner WebSocket session: one connected runner's whole lifecycle."""

import logging
from uuid import UUID

from fastapi import WebSocket
from machineplay import schemas

from app import signals, ws as app_ws
from app.documents import ref_field
from app.exceptions import NotFoundError
from app.games import live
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
    doc = await runners.upsert_on_connect(user, hello)
    if doc is None:
        await ws.close(schemas.REFUSED, "this runner id belongs to another account")
        return

    runner = await connections.take_over(
        hello.runner_id,
        hello.max_games,
        hello.protocol,
        hello.draining,
        hello.engine_memory_mb,
    )
    try:
        logger.info(
            "runner connected id=%s name=%s owner=%s max_games=%d "
            "engine_memory_mb=%s games=%d machineplay=%s draining=%s",
            hello.runner_id,
            doc.name,
            user.login,
            hello.max_games,
            hello.engine_memory_mb,
            len(hello.games),
            hello.version,
            hello.draining,
        )
        await _serve(ws, runner, hello)
    finally:
        try:
            await runners.touch_last_seen(hello.runner_id)
        finally:
            runner.ended.set()


async def _serve(ws: WebSocket, runner: RunnerConnection, hello: schemas.Hello) -> None:
    """Reconcile, then play until the socket goes. The games stay: the runner
    plays on and resumes them when it is back."""

    async def receive(text: str) -> bool:
        message = schemas.parse_runner(text)
        if message is None:
            return False
        if isinstance(message, schemas.Telemetry):
            runner.update_telemetry(
                RunnerTelemetry.model_validate(message, from_attributes=True)
            )
            connections.runner_stream.broadcast(connections.live_event(runner))
        elif isinstance(message, schemas.Draining):
            if not runner.draining:
                logger.info("runner draining id=%s", hello.runner_id)
                connections.mark_draining(runner)
        elif isinstance(message, schemas.Hello):
            logger.warning("unexpected duplicate hello from runner")
        else:
            await on_game_message(runner, message)
            if runner.acks_endings and isinstance(
                message, schemas.GameEnd | schemas.GameAbort
            ):
                runner.outbox.send(schemas.GameEndAck(game_id=message.game_id))
        return True

    dispatcher: signals.Worker | None = None
    try:
        # Before the dispatch worker, so it sees the slots the games hold.
        await reconcile(runner, hello.games)
        dispatcher = dispatch.start_worker(runner)
        await app_ws.serve(ws, runner.outbox, receive)
        logger.info("runner disconnected id=%s", hello.runner_id)
    finally:
        # Offline first, so the worker's last pass schedules nothing onto it.
        connections.mark_offline(runner)
        if dispatcher is not None:
            await dispatcher.stop()


async def reconcile(runner: RunnerConnection, listed: list[UUID]) -> None:
    """Converge on the games the runner says it has: adopt those it plays for
    us, stop the rest, and abort ours it doesn't list (STREAMING.md, P2)."""
    playing = {
        doc.id: doc
        for doc in await Game.find(
            ref_field(Game.runner) == runner.runner_id,
            Game.status == GameStatus.PLAYING,
        ).to_list()
    }
    for game_id in listed:
        if (doc := playing.get(game_id)) is not None:
            live.adopt(doc, runner)
        else:
            # Its containers hold a slot until the runner reports them gone;
            # their memory is unknown, and they go soon.
            runner.track_game(game_id, 0)
            runner.stop_game(game_id)
    for game_id in playing.keys() - set(listed):
        await abort_game(game_id, AbortReason.RUNNER_RESTARTED)


async def on_game_message(
    runner: RunnerConnection, message: schemas.GameMessage
) -> None:
    game_id = message.game_id
    if runner.is_stopping(game_id):
        if isinstance(
            message, schemas.RefuseGame | schemas.GameEnd | schemas.GameAbort
        ):
            runner.untrack_game(game_id)
            signals.runner_due(runner.runner_id)
        return
    if not runner.is_playing(game_id):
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
            if not await persist_event(message.game_id, message):
                return
            event = MoveEvent.model_validate(message, from_attributes=True)
        case schemas.EngineInfo():
            event = EngineInfoEvent.model_validate(message, from_attributes=True)
        case schemas.UciLog():
            event = UciLogEvent(lines=message.lines)
    game.broadcast(event)
    live_stream.broadcast(message.game_id, event)
