"""The runner WebSocket session: one connected runner's whole lifecycle."""

import logging

from fastapi import WebSocket
from machineplay import schemas
from machineplay.play_protocol import REFUSED

from app import ws as app_ws
from app.exceptions import NotFoundError
from app.games.lifecycle import abort_game, finish_game, persist_event
from app.games.models import AbortReason
from app.runners import connections, service as runners
from app.streaming.streams import game_registry, live_stream
from app.tournaments import dispatch

logger = logging.getLogger(__name__)


async def runner_session(ws: WebSocket) -> None:
    opened = await app_ws.accept(ws, schemas.Introduction)
    if opened is None:
        return
    user, intro = opened
    doc = await runners.upsert_on_connect(
        user, intro.runner_id, intro.name, intro.max_games, intro.hardware
    )
    if doc is None:
        await ws.close(REFUSED, "this runner id belongs to another account")
        return

    runner = connections.mark_online(intro.runner_id, intro.max_games)
    logger.info(
        "runner connected id=%s name=%s owner=%s max_games=%d",
        intro.runner_id,
        doc.name,
        user.login,
        intro.max_games,
    )

    async def handle(cmd: schemas.ClientCommandType) -> None:
        match cmd:
            case schemas.GameEvent(game_id=game_id, event=event):
                if not runner.is_playing(game_id):
                    logger.warning(
                        "runner=%s sent event for game=%s it doesn't play",
                        runner.runner_id,
                        game_id,
                    )
                    return
                if isinstance(event, schemas.GameEndEvent):
                    await finish_game(game_id, event)
                    return
                try:
                    game = game_registry.get_game(game_id)
                except NotFoundError:
                    logger.warning("event for unregistered game_id=%s", game_id)
                    return
                await persist_event(game_id, event)
                game.broadcast(event)
                live_stream.broadcast(game_id, event)
            case schemas.Telemetry() as telemetry:
                runner.update_telemetry(telemetry)
                connections.runner_stream.broadcast(connections.live_event(runner))
            case schemas.Introduction():
                logger.warning("unexpected duplicate intro from runner")

    dispatcher = dispatch.start_worker(runner)
    try:
        await app_ws.serve(
            ws, runner.outbox, schemas.client_adapter.validate_json, handle
        )
        logger.info("runner disconnected id=%s", intro.runner_id)
    finally:
        # Offline first, so nothing new is scheduled onto it. A runner that
        # already reconnected stays online.
        connections.mark_offline(runner)
        await dispatcher.stop()
        for game_id in runner.game_ids():
            await abort_game(game_id, AbortReason.RUNNER_DISCONNECTED)
        await runners.touch_last_seen(intro.runner_id)
