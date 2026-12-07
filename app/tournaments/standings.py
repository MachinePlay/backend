from collections import Counter
from typing import NamedTuple
from uuid import UUID

from app.documents import ref_field
from app.fields import TimeControl
from app.games.models import Game, GameStatus
from app.ratings.models import Rating
from app.tournaments.models import Tournament
from app.tournaments.schemas import StandingRow, TournamentProgress

ETA_MOVES_PER_SIDE = 40
ETA_STARTUP_SECONDS = 10.0


class OutcomeCount(NamedTuple):
    """How many of a tournament's games share one (status, pairing, result)."""

    status: str
    white_version_id: UUID
    black_version_id: UUID
    result: str | None
    # Not `count`, which NamedTuple inherits from tuple.
    game_count: int
    white_delta: float = 0.0
    black_delta: float = 0.0


async def outcome_counts(tournament_id: UUID) -> list[OutcomeCount]:
    rows = (
        await Game.find(
            ref_field(Game.tournament) == tournament_id,
            ref_field(Game.retried_as) == None,
        )
        .aggregate(
            [
                {
                    "$group": {
                        "_id": {
                            "status": "$status",
                            "white": "$white_version.$id",
                            "black": "$black_version.$id",
                            "result": "$result",
                        },
                        "count": {"$sum": 1},
                        # $subtract of a missing field is null, which $sum skips.
                        "white_delta": {
                            "$sum": {
                                "$subtract": [
                                    "$white_rating.after",
                                    "$white_rating.before",
                                ]
                            }
                        },
                        "black_delta": {
                            "$sum": {
                                "$subtract": [
                                    "$black_rating.after",
                                    "$black_rating.before",
                                ]
                            }
                        },
                    }
                },
            ]
        )
        .to_list()
    )
    return [
        OutcomeCount(
            status=row["_id"]["status"],
            white_version_id=row["_id"]["white"],
            black_version_id=row["_id"]["black"],
            result=row["_id"].get("result"),
            game_count=row["count"],
            white_delta=row["white_delta"],
            black_delta=row["black_delta"],
        )
        for row in rows
    ]


def compute_progress(counts: list[OutcomeCount]) -> TournamentProgress:
    by_status: Counter[str] = Counter()
    for row in counts:
        by_status[row.status] += row.game_count
    return TournamentProgress(
        total=sum(by_status.values()),
        pending=by_status[GameStatus.PENDING],
        playing=by_status[GameStatus.PLAYING],
        ended=by_status[GameStatus.ENDED],
        aborted=by_status[GameStatus.ABORTED],
    )


def compute_standings(
    tour: Tournament,
    counts: list[OutcomeCount],
    current: dict[UUID, Rating] | None = None,
) -> list[StandingRow]:
    """W=1 / D=0.5 / L=0 over ENDED games, keyed by version id. `current` is
    each version's rating in the tournament's category."""
    parts = {p.version_id: p for p in tour.participants}
    wins: dict[UUID, int] = {vid: 0 for vid in parts}
    draws: dict[UUID, int] = {vid: 0 for vid in parts}
    losses: dict[UUID, int] = {vid: 0 for vid in parts}
    deltas: dict[UUID, float] = {vid: 0.0 for vid in parts}

    for row in counts:
        if row.status != GameStatus.ENDED:
            continue
        w, b = row.white_version_id, row.black_version_id
        if w not in parts or b not in parts:
            continue
        deltas[w] += row.white_delta
        deltas[b] += row.black_delta
        if row.result == "1-0":
            wins[w] += row.game_count
            losses[b] += row.game_count
        elif row.result == "0-1":
            wins[b] += row.game_count
            losses[w] += row.game_count
        elif row.result == "1/2-1/2":
            draws[w] += row.game_count
            draws[b] += row.game_count

    rows = [
        StandingRow(
            engine_id=p.engine_id,
            engine_name=p.engine_name,
            version_id=vid,
            version_name=p.version_name,
            played=wins[vid] + draws[vid] + losses[vid],
            wins=wins[vid],
            draws=draws[vid],
            losses=losses[vid],
            score=wins[vid] + 0.5 * draws[vid],
            rating=(current or {}).get(vid) if tour.rated else None,
            rating_delta=deltas[vid] if tour.rated else None,
        )
        for vid, p in parts.items()
    ]
    rows.sort(key=lambda r: (-r.score, -r.wins, r.engine_name, r.version_name))
    return rows


def estimate_game_seconds(tc: TimeControl) -> float:
    """Crude wallclock per game: both sides spend most of their budget.
    Mirrored in the frontend's `src/tc.ts`."""
    return 2 * (tc.base + ETA_MOVES_PER_SIDE * tc.inc) + ETA_STARTUP_SECONDS


def estimate_remaining_seconds(
    tc: TimeControl, unplayed: int, max_games: int
) -> float | None:
    """Wallclock left for `unplayed` games sharing `max_games` runner slots."""
    if unplayed <= 0 or max_games <= 0:
        return None
    return unplayed * estimate_game_seconds(tc) / max_games
