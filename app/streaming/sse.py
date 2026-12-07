"""SSE event sources: one per game, and the home-page aggregate."""

import asyncio
import logging
from collections.abc import AsyncIterator
from uuid import UUID

from app.exceptions import NotFoundError
from app.games.models import Game, GameStatus
from app.streaming.schemas import (
    GameEndEvent,
    GameStartEvent,
    GameStreamEvent,
    LiveStreamEvent,
    MoveEvent,
    SnapshotEvent,
    UciLogEvent,
    snapshot_event,
)
from app.streaming.streams import game_registry, live_stream

logger = logging.getLogger(__name__)


async def game_event_stream(game_id: UUID) -> AsyncIterator[GameStreamEvent]:
    """Snapshot, then live events."""
    try:
        game = game_registry.get_game(game_id)
    except NotFoundError:
        # Not on the bus: what Mongo has, and its end if it ended. A game that
        # hasn't started ends the stream too; the client polls it.
        doc = await Game.get(game_id)
        if doc is None:
            raise
        yield snapshot_event(doc)
        if doc.uci_tail:
            yield UciLogEvent(lines=doc.uci_tail)
        if doc.status in (GameStatus.ENDED, GameStatus.ABORTED):
            yield GameEndEvent(
                result=doc.result, pgn=doc.pgn, status=doc.status, reason=doc.reason
            )
        return

    q = game.subscribe()
    try:
        # Subscribe, then snapshot: the receiver writes the DB before
        # broadcasting, so queued events up to the snapshot's ply are dupes.
        doc = await Game.get(game_id)
        snapshot_ply = -1
        if doc is not None:
            snapshot_ply = len(doc.moves)
            yield snapshot_event(doc)
        if game.uci_lines:
            yield UciLogEvent(lines=list(game.uci_lines))

        async for event in game.events(q):
            match event:
                case GameStartEvent() if snapshot_ply >= 0:
                    continue
                case MoveEvent(ply=ply) if ply < snapshot_ply:
                    continue
                case SnapshotEvent(ply=ply) if ply <= snapshot_ply:
                    continue
            yield event
            if isinstance(event, GameEndEvent):
                return
    except asyncio.CancelledError:
        logger.info("SSE cancelled game=%s", game_id)
        raise
    finally:
        game.unsubscribe(q)


async def live_event_stream() -> AsyncIterator[LiveStreamEvent]:
    q = live_stream.subscribe()
    try:
        async for game_id, event in live_stream.events(q):
            yield LiveStreamEvent(game_id=game_id, event=event)
    finally:
        live_stream.unsubscribe(q)
