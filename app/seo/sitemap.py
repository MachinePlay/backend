"""machineplay.org's sitemap, straight from Mongo: the list endpoints cap at 200."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from xml.sax.saxutils import escape

from machineplay.schemas import GameStatus

from app.engines.models import Engine, EngineVersion
from app.exceptions import NotFoundError
from app.games.models import Game
from app.runners.models import Runner
from app.tournaments.models import Tournament
from app.users.models import User

SITE_URL = "https://machineplay.org"
# The protocol's cap on URLs per file; past it, /sitemap.xml becomes an index
# of /sitemap-1.xml, /sitemap-2.xml, ….
LIMIT = 50_000

# The frontend's static routes and its DOCS (src/docs/index.ts).
STATIC_PATHS = [
    "/",
    "/engine",
    "/engine/upload",
    "/tournament",
    "/runners",
    "/docs",
    "/docs/engine-tutorial",
    "/docs/add-runner",
]

ENDED = {"status": GameStatus.ENDED.value}


@dataclass(frozen=True)
class Entry:
    path: str
    lastmod: datetime | None = None


def _w3c(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


async def _docs(model: Any, projection: dict[str, int]) -> list[dict[str, Any]]:
    cursor = model.get_pymongo_collection().find({}, projection)
    return [d async for d in cursor]


async def _pages() -> list[Entry]:
    """Every URL but the games, which are most of them."""
    newest: dict[Any, datetime] = {
        d["_id"]: d["at"]
        async for d in await EngineVersion.get_pymongo_collection().aggregate(
            [{"$group": {"_id": "$engine.$id", "at": {"$max": "$created_at"}}}]
        )
    }
    entries = [Entry(p) for p in STATIC_PATHS]
    entries += [Entry(f"/{u['login']}") for u in await _docs(User, {"login": 1})]
    entries += [
        Entry(f"/{e['owner_login']}/{e['name']}".lower(), newest.get(e["_id"]))
        for e in await _docs(Engine, {"owner_login": 1, "name": 1})
    ]
    entries += [
        Entry(f"/tournament/{t['_id']}", t.get("ended_at") or t["created_at"])
        for t in await _docs(Tournament, {"created_at": 1, "ended_at": 1})
    ]
    entries += [
        Entry(f"/runners/{r['_id']}", r.get("last_seen_at"))
        for r in await _docs(Runner, {"last_seen_at": 1})
    ]
    return entries


async def _games(skip: int, limit: int) -> list[Entry]:
    if limit <= 0:
        return []
    cursor = (
        Game.get_pymongo_collection()
        .find(ENDED, {"ended_at": 1})
        .sort([("ended_at", 1), ("_id", 1)])
        .skip(skip)
        .limit(limit)
    )
    return [Entry(f"/game/{g['_id']}", g.get("ended_at")) async for g in cursor]


def _urlset(entries: list[Entry]) -> str:
    urls = "".join(
        f"<url><loc>{escape(SITE_URL + e.path)}</loc>"
        + (f"<lastmod>{_w3c(e.lastmod)}</lastmod>" if e.lastmod else "")
        + "</url>\n"
        for e in entries
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{urls}</urlset>\n"
    )


def _index(files: int) -> str:
    maps = "".join(
        f"<sitemap><loc>{SITE_URL}/sitemap-{n}.xml</loc></sitemap>\n"
        for n in range(1, files + 1)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{maps}</sitemapindex>\n"
    )


async def sitemap(part: int | None = None) -> str:
    """The whole urlset, or an index once it outgrows LIMIT; `part` is one
    file of that index, from 1."""
    pages = await _pages()
    total = len(pages) + await Game.get_pymongo_collection().count_documents(ENDED)
    files = -(-total // LIMIT)
    if part is None:
        if files > 1:
            return _index(files)
        part = 1
    if not 1 <= part <= max(files, 1):
        raise NotFoundError("no such sitemap")
    start = (part - 1) * LIMIT
    head = pages[start : start + LIMIT]
    skip = max(0, start - len(pages))
    return _urlset(head + await _games(skip, LIMIT - len(head)))
