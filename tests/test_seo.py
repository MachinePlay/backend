import re
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.documents import utcnow
from app.engines.models import Engine, EngineVersion
from app.games.models import GameStatus
from app.main import app
from app.seo import sitemap
from app.users.models import User
from tests import factories


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _locs(xml: str) -> list[str]:
    return re.findall(r"<loc>https://machineplay.org([^<]*)</loc>", xml)


async def _engine() -> Engine:
    user = await User(github_id=1, login="ada").insert()
    engine = await Engine(name="bot", owner=user, owner_login="ada").insert()
    await EngineVersion(
        engine=engine,
        version="v1",
        image_repository="ada/bot",
        image_digest="sha256:a",
        options=[],
    ).insert()
    return engine


async def test_sitemap_lists_pages_and_finished_games_only() -> None:
    engine = await _engine()
    ended = await factories.game(
        engine, status=GameStatus.ENDED, ended_at=utcnow()
    ).insert()
    await factories.game(engine, status=GameStatus.ABORTED, ended_at=utcnow()).insert()
    await factories.game(engine, status=GameStatus.PLAYING).insert()

    async with _client() as client:
        resp = await client.get("/sitemap.xml")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/xml")
    locs = _locs(resp.text)
    assert {"/", "/docs/engine-tutorial", "/ada", "/ada/bot"} <= set(locs)
    assert [loc for loc in locs if loc.startswith("/game/")] == [f"/game/{ended.id}"]
    assert "<lastmod>" in resp.text


async def test_sitemap_splits_into_an_index(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = await _engine()
    for _ in range(5):
        await factories.game(
            engine, status=GameStatus.ENDED, ended_at=utcnow()
        ).insert()
    pages = len(sitemap.STATIC_PATHS) + 2
    monkeypatch.setattr(sitemap, "LIMIT", 4)

    async with _client() as client:
        index = (await client.get("/sitemap.xml")).text
        files = -(-(pages + 5) // 4)
        assert _locs(index) == [f"/sitemap-{n}.xml" for n in range(1, files + 1)]
        parts = [
            _locs((await client.get(f"/sitemap-{n}.xml")).text)
            for n in range(1, files + 1)
        ]
        assert (await client.get(f"/sitemap-{files + 1}.xml")).status_code == 404

    every = [loc for part in parts for loc in part]
    assert all(len(part) <= 4 for part in parts)
    assert len(every) == len(set(every)) == pages + 5


async def test_game_image() -> None:
    engine = await _engine()
    game = await factories.game(
        engine, status=GameStatus.PLAYING, moves=["e4", "e5", "Nf3"]
    ).insert()

    async with _client() as client:
        latest = await client.get(f"/og/game/{game.id}.png")
        pinned = await client.get(f"/og/game/{game.id}.png?ply=2")
        missing = await client.get(f"/og/game/{uuid4()}.png")
    assert latest.headers["content-type"] == "image/png"
    assert latest.content.startswith(b"\x89PNG")
    assert latest.headers["cache-control"] == "public, max-age=30"
    assert "immutable" in pinned.headers["cache-control"]
    assert pinned.content != latest.content
    assert missing.status_code == 404
