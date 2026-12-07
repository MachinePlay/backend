"""Aborts the games of a runner that has been away longer than RUNNER_GRACE.
Derived from state alone: a runner's absence counts from the later of its last
disconnect and this process's start."""

import asyncio
import logging
from datetime import datetime, timedelta
from uuid import UUID

from app.documents import ref_field, utcnow
from app.games import lifecycle
from app.games.models import AbortReason, Game, GameStatus
from app.runners import connections
from app.runners.models import Runner

logger = logging.getLogger(__name__)

# A tournament is pinned to its runner and can't move on without it anyway,
# and a runner that comes back without its games is caught by reconciling.
RUNNER_GRACE = timedelta(hours=1)
INTERVAL = 30.0


async def reap(started_at: datetime) -> None:
    rows = (
        await Game.find(Game.status == GameStatus.PLAYING)
        .aggregate([{"$group": {"_id": "$runner.$id"}}])
        .to_list()
    )
    runner_ids: list[UUID] = [row["_id"] for row in rows if row["_id"] is not None]
    for runner_id in runner_ids:
        if connections.find_online(runner_id) is not None:
            continue
        doc = await Runner.get(runner_id)
        last_seen = doc.last_seen_at if doc is not None else None
        away_since = max(last_seen or started_at, started_at)
        if utcnow() - away_since < RUNNER_GRACE:
            continue
        games = await Game.find(
            ref_field(Game.runner) == runner_id, Game.status == GameStatus.PLAYING
        ).to_list()
        logger.info("runner=%s gone: aborting %d game(s)", runner_id, len(games))
        for game in games:
            await lifecycle.abort_game(game.id, AbortReason.RUNNER_DISCONNECTED)


def start() -> asyncio.Task[None]:
    started_at = utcnow()

    async def run() -> None:
        while True:
            await asyncio.sleep(INTERVAL)
            try:
                await reap(started_at)
            except Exception:
                logger.exception("reaper failed")

    return asyncio.create_task(run())
