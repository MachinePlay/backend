from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, NamedTuple
from uuid import UUID

from beanie.operators import In, Or

from app.documents import ref_field, utcnow
from app.engines.models import NEWEST_FIRST, Engine, EngineVersion
from app.engines.schemas import EngineDetailOut, EngineOut, EngineVersionOut
from app.fields import TimeControl
from app.games import queries as game_queries
from app.games.models import Game, GameStatus
from app.ratings import service as ratings
from app.ratings.models import Rating, RatingCategory


class _VersionSummary(NamedTuple):
    version_count: int
    latest_id: UUID
    latest_ratings: dict[RatingCategory, Rating]


async def _version_summaries(engine_ids: list[UUID]) -> dict[UUID, _VersionSummary]:
    if not engine_ids:
        return {}
    rows = (
        await EngineVersion.find(In(ref_field(EngineVersion.engine), engine_ids))
        .aggregate(
            [
                {"$sort": dict(NEWEST_FIRST)},
                {
                    "$group": {
                        "_id": "$engine.$id",
                        "count": {"$sum": 1},
                        "latest": {"$first": "$_id"},
                        "ratings": {"$first": "$ratings"},
                    }
                },
            ]
        )
        .to_list()
    )
    return {
        row["_id"]: _VersionSummary(
            row["count"],
            row["latest"],
            {
                RatingCategory(cat): Rating.model_validate(r)
                for cat, r in (row.get("ratings") or {}).items()
            },
        )
        for row in rows
    }


class _GameStats(NamedTuple):
    played: int = 0
    wins: int = 0
    draws: int = 0
    losses: int = 0
    last_game_at: datetime | None = None


def _outcome(win: str, loss: str) -> dict[str, Any]:
    return {
        "$switch": {
            "branches": [
                {"case": {"$eq": ["$result", win]}, "then": 1},
                {"case": {"$eq": ["$result", loss]}, "then": -1},
                {"case": {"$eq": ["$result", "1/2-1/2"]}, "then": 0},
            ],
            "default": None,
        }
    }


async def _game_stats(engine_ids: list[UUID]) -> dict[UUID, _GameStats]:
    """One pass per colour, each covered by its (side, status, result,
    created_at) index."""
    if not engine_ids:
        return {}
    totals: dict[UUID, dict[str, Any]] = defaultdict(
        lambda: {"games": 0, "wins": 0, "draws": 0, "losses": 0, "last": None}
    )
    for side, link, win, loss in (
        ("white", Game.white, "1-0", "0-1"),
        ("black", Game.black, "0-1", "1-0"),
    ):
        rows = (
            await Game.find(
                In(ref_field(link), engine_ids),
                In(Game.status, [GameStatus.ENDED, GameStatus.PLAYING]),
            )
            .aggregate(
                [
                    {
                        "$group": {
                            "_id": {"e": f"${side}.$id", "o": _outcome(win, loss)},
                            "ended": {
                                "$sum": {
                                    "$cond": [
                                        {"$eq": ["$status", GameStatus.ENDED]},
                                        1,
                                        0,
                                    ]
                                }
                            },
                            "last": {"$max": "$created_at"},
                        }
                    },
                ]
            )
            .to_list()
        )
        for row in rows:
            t = totals[row["_id"]["e"]]
            outcome = row["_id"].get("o")
            t["games"] += row["ended"]
            if outcome == 1:
                t["wins"] += row["ended"]
            elif outcome == -1:
                t["losses"] += row["ended"]
            elif outcome == 0:
                t["draws"] += row["ended"]
            if t["last"] is None or row["last"] > t["last"]:
                t["last"] = row["last"]
    return {
        eid: _GameStats(t["games"], t["wins"], t["draws"], t["losses"], t["last"])
        for eid, t in totals.items()
    }


WEEK = timedelta(days=7)


async def _week_deltas(
    version_ids: list[UUID],
) -> dict[UUID, dict[RatingCategory, float]]:
    """Each version's rating movement over the last week: the sum of its rated
    games' changes, so no rating history needs keeping."""
    if not version_ids:
        return {}
    rows = (
        await Game.find(
            {
                "rated": True,
                "rated_at": {"$ne": None},
                "status": GameStatus.ENDED,
                "ended_at": {"$gte": utcnow() - WEEK},
            },
            Or(
                In(ref_field(Game.white_version), version_ids),
                In(ref_field(Game.black_version), version_ids),
            ),
        )
        .aggregate(
            [
                {
                    "$project": {
                        "tc": 1,
                        "sides": [
                            {
                                "version": f"${side}_version.$id",
                                "rating": f"${side}_rating",
                            }
                            for side in ("white", "black")
                        ],
                    }
                },
                {"$unwind": "$sides"},
                {
                    "$match": {
                        "sides.version": {"$in": version_ids},
                        "sides.rating": {"$ne": None},
                    }
                },
                {
                    "$group": {
                        "_id": {"version": "$sides.version", "tc": "$tc"},
                        "delta": {
                            "$sum": {
                                "$subtract": [
                                    "$sides.rating.after",
                                    "$sides.rating.before",
                                ]
                            }
                        },
                    }
                },
            ]
        )
        .to_list()
    )
    out: dict[UUID, dict[RatingCategory, float]] = defaultdict(dict)
    for row in rows:
        deltas = out[row["_id"]["version"]]
        cat = ratings.category(TimeControl(row["_id"]["tc"]))
        deltas[cat] = deltas.get(cat, 0.0) + row["delta"]
    return out


async def to_out(engines: list[Engine]) -> list[EngineOut]:
    ids = [e.id for e in engines]
    summaries = await _version_summaries(ids)
    stats = await _game_stats(ids)
    deltas = await _week_deltas([s.latest_id for s in summaries.values()])
    out = []
    for e in engines:
        summary = summaries.get(e.id)
        st = stats.get(e.id, _GameStats())
        out.append(
            EngineOut(
                id=e.id,
                name=e.name,
                description=e.description,
                tags=e.tags,
                owner_login=e.owner_login,
                created_at=e.created_at,
                version_count=summary.version_count if summary else 0,
                ratings=summary.latest_ratings if summary else {},
                week_delta=deltas.get(summary.latest_id, {}) if summary else {},
                games_played=st.played,
                wins=st.wins,
                draws=st.draws,
                losses=st.losses,
                last_game_at=st.last_game_at,
            )
        )
    return out


async def list_engines() -> list[EngineOut]:
    return await to_out(await Engine.find_all().to_list())


async def detail(engine: Engine) -> EngineDetailOut:
    versions = (
        await EngineVersion.find(ref_field(EngineVersion.engine) == engine.id)
        .sort("created_at")
        .to_list()
    )
    [summary] = await to_out([engine])
    out = {v.id: EngineVersionOut.model_validate(v) for v in versions}
    # New bytes count against earlier uploads, whatever the release dates say.
    seen: dict[str, int] = {}
    for v in versions:
        if v.blobs:
            o = out[v.id]
            o.download_bytes = sum(v.blobs.values())
            o.new_bytes = sum(n for d, n in v.blobs.items() if d not in seen)
            seen |= v.blobs
    versions.sort(key=lambda v: (v.released_on, v.created_at), reverse=True)
    return EngineDetailOut(
        **summary.model_dump(),
        author=engine.author,
        source_url=engine.source_url,
        license=engine.license,
        versions=[out[v.id] for v in versions],
        stored_bytes=sum(seen.values()),
        games=await game_queries.to_out(await game_queries.recent_games([engine.id])),
    )
