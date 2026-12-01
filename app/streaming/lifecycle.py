"""Persisting stream events, and ending games."""

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from uuid import UUID

from machineplay import schemas
from machineplay.schemas import GameStatus

from app.documents import utcnow
from app.games.models import Game, latest_score, score_at
from app.runners import connections
from app.streaming.streams import game_registry, live_stream

logger = logging.getLogger(__name__)

# Lets tournaments advance when a game ends.
GameFinishedHook = Callable[[UUID, schemas.GameEndEvent], Awaitable[None]]
_game_finished_hooks: list[GameFinishedHook] = []


def on_game_finished(hook: GameFinishedHook) -> None:
    _game_finished_hooks.append(hook)


async def finish_game(game_id: UUID, event: schemas.GameEndEvent) -> None:
    """Single terminal path, runner-reported or server-side, for a playing game."""
    connections.untrack_game(game_id)
    game = game_registry.unregister(game_id)
    await persist_event(game_id, event)
    if game is not None:
        if game.uci_lines:
            await Game.find_one(Game.id == game_id).update(
                {"$set": {"uci_tail": [line.model_dump() for line in game.uci_lines]}}
            )
        game.broadcast(event)
    await live_stream.broadcast(game_id, event)
    for hook in _game_finished_hooks:
        try:
            await hook(game_id, event)
        except Exception:
            logger.exception("game-finished hook failed for game=%s", game_id)


async def abort_game(game_id: UUID, reason: str = "aborted") -> None:
    """Abort a playing game and have its runner, if online, kill the containers;
    a game that already ended keeps its result."""
    doc = await Game.get(game_id)
    # Before `finish_game` dispatches the next game, and with no await until it
    # untracks this one, so the runner's answer can't end the game first.
    conn = connections.find_by_game(game_id)
    if conn is not None:
        conn.scheduled_commands.put_nowait(schemas.StopGame(game_id=game_id))
    if doc is None or doc.status != GameStatus.PLAYING:
        game_registry.unregister(game_id)
        connections.untrack_game(game_id)
        return
    logger.info("aborting game=%s (%s)", game_id, reason)
    await finish_game(
        game_id,
        schemas.GameEndEvent(
            result="*", pgn=None, status=GameStatus.ABORTED, reason=reason
        ),
    )


async def abort_pending(*games_filter: Mapping[str, Any] | bool, reason: str) -> None:
    """Conditional on PENDING, so a game that has just been dispatched is left
    for `abort_game`."""
    await Game.find(*games_filter, Game.status == GameStatus.PENDING).update(
        {
            "$set": {
                "status": GameStatus.ABORTED,
                "result": "*",
                "reason": reason,
                "ended_at": utcnow(),
            }
        }
    )


async def abort_orphan_games() -> None:
    """Abort games left PLAYING by a backend restart. PENDING ones are left for
    their tournament to dispatch."""
    orphans = await Game.find(Game.status == GameStatus.PLAYING).to_list()
    for doc in orphans:
        doc.status = GameStatus.ABORTED
        doc.result = "*"
        doc.reason = "backend restarted"
        doc.ended_at = utcnow()
        await doc.save()
    if orphans:
        logger.info("aborted %d orphan game(s) on startup", len(orphans))


async def persist_event(game_id: UUID, event: schemas.GameStreamEvent) -> None:
    update: dict[str, dict[str, object]] = {}
    match event:
        case schemas.EngineInfoEvent() | schemas.UciLogEvent():
            # Live-only; the transcript tail is saved when the game ends.
            return
        case schemas.GameStartEvent():
            update["$set"] = {"status": GameStatus.PLAYING}
        case schemas.FenEvent(
            fen=fen, moves=moves, evals=evals, white_clock=wc, black_clock=bc
        ):
            score = latest_score(evals)
            update["$set"] = {
                "fen": fen,
                "moves": list(moves),
                "score": score.model_dump() if score else None,
                "evals": [e.model_dump() if e else None for e in evals],
                "white_clock": wc,
                "black_clock": bc,
            }
        case schemas.MoveEvent(
            san=san,
            fen=fen,
            ply=ply,
            analysis=analysis,
            white_clock=wc,
            black_clock=bc,
        ):
            update["$push"] = {
                "moves": san,
                "evals": analysis.model_dump() if analysis else None,
            }
            update["$set"] = {"fen": fen, "white_clock": wc, "black_clock": bc}
            # The event's ply counts the move itself.
            if score := score_at(analysis, ply - 1):
                update["$set"]["score"] = score.model_dump()
        case schemas.GameEndEvent(result=result, pgn=pgn, status=status, reason=reason):
            set_fields: dict[str, object] = {
                "status": status,
                "result": result,
                "reason": reason,
                "ended_at": utcnow(),
            }
            if pgn is not None:
                set_fields["pgn"] = pgn
            update["$set"] = set_fields

    result = await Game.find_one(Game.id == game_id).update(update)
    if result.matched_count == 0:
        logger.warning("event for unknown game_id=%s", game_id)
