"""Game status changes, and persisting stream events."""

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from uuid import UUID

from beanie.operators import In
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


async def transition(
    *games_filter: Mapping[str, Any] | bool,
    from_: GameStatus | tuple[GameStatus, ...],
    to: GameStatus,
    **fields: object,
) -> int:
    """The only writer of `Game.status`: moves the matching games that are in
    `from_` to `to`, setting `fields` too, and returns how many moved."""
    status = (
        In(Game.status, from_) if isinstance(from_, tuple) else Game.status == from_
    )
    result = await Game.find(*games_filter, status).update(
        {"$set": {"status": to, **fields}}
    )
    return int(result.modified_count)


async def finish_game(game_id: UUID, event: schemas.GameEndEvent) -> None:
    """Single terminal path, runner-reported or server-side, for a playing game.
    Only the first ending applies, and only it runs the hooks."""
    connections.untrack_game(game_id)
    game = game_registry.unregister(game_id)
    fields: dict[str, object] = {
        "result": event.result,
        "reason": event.reason,
        "ended_at": utcnow(),
    }
    if event.pgn is not None:
        fields["pgn"] = event.pgn
    if game is not None and game.uci_lines:
        fields["uci_tail"] = [line.model_dump() for line in game.uci_lines]
    # PENDING too: a runner can report an instant failure before
    # `schedule_game`'s own transition lands.
    ended = await transition(
        Game.id == game_id,
        from_=(GameStatus.PENDING, GameStatus.PLAYING),
        to=event.status,
        **fields,
    )
    if not ended:
        logger.info("game=%s already ended, dropping its %s", game_id, event.status)
        return
    if game is not None:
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
        conn.outbox.send(schemas.StopGame(game_id=game_id))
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
    await transition(
        *games_filter,
        from_=GameStatus.PENDING,
        to=GameStatus.ABORTED,
        result="*",
        reason=reason,
        ended_at=utcnow(),
    )


async def abort_games(*games_filter: Mapping[str, Any] | bool, reason: str) -> None:
    """Abort pending and playing games. Pending first, or ending a playing game
    could dispatch one of them."""
    await abort_pending(*games_filter, reason=reason)
    playing = await Game.find(
        *games_filter, Game.status == GameStatus.PLAYING
    ).to_list()
    for doc in playing:
        await abort_game(doc.id, reason=reason)


async def abort_orphan_games() -> None:
    """Abort games left PLAYING by a backend restart. PENDING ones are left for
    their tournament to dispatch."""
    count = await transition(
        from_=GameStatus.PLAYING,
        to=GameStatus.ABORTED,
        result="*",
        reason="backend restarted",
        ended_at=utcnow(),
    )
    if count:
        logger.info("aborted %d orphan game(s) on startup", count)


async def persist_event(
    game_id: UUID,
    event: schemas.FenEvent
    | schemas.MoveEvent
    | schemas.GameStartEvent
    | schemas.EngineInfoEvent
    | schemas.UciLogEvent,
) -> None:
    update: dict[str, dict[str, object]] = {}
    match event:
        case (
            schemas.GameStartEvent() | schemas.EngineInfoEvent() | schemas.UciLogEvent()
        ):
            # Live-only; the UCI tail is saved when the game ends.
            return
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

    result = await Game.find_one(Game.id == game_id).update(update)
    if result.matched_count == 0:
        logger.warning("event for unknown game_id=%s", game_id)
