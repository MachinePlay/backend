from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from machineplay import schemas as ws_schemas
from machineplay.schemas import SearchInfo

from app.auth.tokens import mint_token
from app.books import service as books
from app.documents import utcnow
from app.engines.models import Engine, EngineVersion
from app.fields import TimeControl
from app.games import service as games
from app.games.models import Game, Score
from app.main import app
from app.runners import connections
from app.runners.models import Runner
from app.streaming import streams
from app.tournaments.models import Tournament, TournamentFormat
from app.users.models import User
from tests import factories


async def _setup() -> tuple[dict[str, str], User, Engine, EngineVersion]:
    user = await User(github_id=20, login="player").insert()
    token = await mint_token(user)
    engine = await Engine(name="bot", owner=user, owner_login=user.login).insert()
    version = await EngineVersion(
        engine=engine,
        version="v1",
        image_repository="player/bot",
        image_digest="sha256:abc",
    ).insert()
    return {"Authorization": f"Bearer {token}"}, user, engine, version


async def test_start_game_rejects_foreign_version() -> None:
    headers, user, engine, _ = await _setup()
    other = await Engine(name="other", owner=user, owner_login="player").insert()
    other_version = await EngineVersion(
        engine=other,
        version="v1",
        image_repository="player/other",
        image_digest="sha256:def",
    ).insert()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/game",
            headers=headers,
            json={
                "white_engine_id": str(engine.id),
                "black_engine_id": str(engine.id),
                "runner_id": str(uuid4()),
                # A real version, but of a different engine.
                "white_version_id": str(other_version.id),
            },
        )
    assert resp.status_code == 422
    assert "no such version" in resp.json()["error"]["message"]


async def test_start_game_resolves_versions_before_runner() -> None:
    headers, _, engine, version = await _setup()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/game",
            headers=headers,
            json={
                "white_engine_id": str(engine.id),
                "black_engine_id": str(engine.id),
                "runner_id": str(uuid4()),
                "white_version_id": str(version.id),
            },
        )
    # Versions resolved fine; the request dies on the (nonexistent) runner.
    assert resp.status_code == 503
    assert "runner" in resp.json()["error"]["message"]


async def _online_runner(user: User, max_games: int) -> connections.RunnerConnection:
    doc = await Runner(
        id=uuid4(),
        owner=user,
        owner_login=user.login,
        name="box",
        max_games=max_games,
    ).insert()
    return connections.mark_online(doc.id, max_games=max_games)


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_start_game_schedules_and_persists() -> None:
    headers, user, engine, version = await _setup()
    conn = await _online_runner(user, max_games=2)
    doc = None
    try:
        async with _client() as client:
            resp = await client.post(
                "/game",
                headers=headers,
                json={
                    "white_engine_id": str(engine.id),
                    "black_engine_id": str(engine.id),
                    "runner_id": str(conn.runner_id),
                    "tc": "10+0.1",
                },
            )
        assert resp.status_code == 200
        game_id = resp.json()["id"]

        doc = await Game.get(game_id)
        assert doc is not None
        assert doc.tc == "10+0.1"
        assert doc.runner_id == conn.runner_id
        assert doc.white_version_id == version.id
        assert doc.black_version_id == version.id
        # Scheduling flipped the game from PENDING to PLAYING.
        assert doc.status == ws_schemas.GameStatus.PLAYING

        # The slot is reserved and the start command is queued with the tc.
        assert conn.active_games == 1
        cmd = conn.scheduled_commands.get_nowait()
        assert isinstance(cmd, ws_schemas.StartGame)
        assert cmd.tc == "10+0.1"
    finally:
        if doc is not None:
            streams.game_registry.unregister(doc.id)
            conn.untrack_game(doc.id)
        connections.mark_offline(conn)


async def test_create_game_pending_until_scheduled() -> None:
    _, user, engine, version = await _setup()
    # create_game pins the pairing but leaves it PENDING — not on any runner yet.
    doc = await games.create_game(
        engine, engine, version, version, tc=TimeControl("10+0.1"), creator=user
    )
    try:
        assert doc.status == ws_schemas.GameStatus.PENDING
        fetched = await Game.get(doc.id)
        assert fetched is not None
        assert fetched.status == ws_schemas.GameStatus.PENDING

        conn = await _online_runner(user, max_games=1)
        try:
            await games.schedule_game(doc, conn, version, version)
            # The slot is reserved and the doc is flipped to PLAYING.
            assert conn.active_games == 1
            scheduled = await Game.get(doc.id)
            assert scheduled is not None
            assert scheduled.status == ws_schemas.GameStatus.PLAYING
        finally:
            streams.game_registry.unregister(doc.id)
            conn.untrack_game(doc.id)
            connections.mark_offline(conn)
    finally:
        await doc.delete()


async def test_start_game_full_runner_rejected_without_orphan_doc() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=0)
    try:
        async with _client() as client:
            resp = await client.post(
                "/game",
                headers=headers,
                json={
                    "white_engine_id": str(engine.id),
                    "black_engine_id": str(engine.id),
                    "runner_id": str(conn.runner_id),
                },
            )
        assert resp.status_code == 503
        # The rejected game must not linger as a forever-'playing' doc.
        assert await Game.find_all().count() == 0
    finally:
        connections.mark_offline(conn)


async def test_start_game_rejects_bad_tc() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=2)
    try:
        async with _client() as client:
            resp = await client.post(
                "/game",
                headers=headers,
                json={
                    "white_engine_id": str(engine.id),
                    "black_engine_id": str(engine.id),
                    "runner_id": str(conn.runner_id),
                    "tc": "banana",
                },
            )
        assert resp.status_code == 422
        assert await Game.find_all().count() == 0
    finally:
        connections.mark_offline(conn)


async def test_cancel_game_aborts_and_tells_runner() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=2)
    try:
        async with _client() as client:
            resp = await client.post(
                "/game",
                headers=headers,
                json={
                    "white_engine_id": str(engine.id),
                    "black_engine_id": str(engine.id),
                    "runner_id": str(conn.runner_id),
                },
            )
            assert resp.status_code == 200
            game_id = resp.json()["id"]
            conn.scheduled_commands.get_nowait()  # drop the StartGame

            resp = await client.post(f"/game/{game_id}/cancel", headers=headers)
            assert resp.status_code == 204

            doc = await Game.get(game_id)
            assert doc is not None
            assert doc.status == ws_schemas.GameStatus.ABORTED
            assert doc.reason == "cancelled"
            # Slot freed and the runner was told to kill the game.
            assert conn.active_games == 0
            stop = conn.scheduled_commands.get_nowait()
            assert isinstance(stop, ws_schemas.StopGame)
            assert str(stop.game_id) == game_id

            # Cancelling a game that isn't playing is a conflict.
            resp = await client.post(f"/game/{game_id}/cancel", headers=headers)
            assert resp.status_code == 409
    finally:
        connections.mark_offline(conn)


async def test_cancel_game_is_creator_runner_owner_or_admin_only() -> None:
    headers, user, engine, _ = await _setup()
    other = await User(github_id=21, login="other").insert()
    admin = await User(github_id=22, login="admin", is_admin=True).insert()
    host = await User(github_id=23, login="host").insert()
    conn = await _online_runner(host, max_games=2)
    try:
        async with _client() as client:
            resp = await client.post(
                "/game",
                headers=headers,
                json={
                    "white_engine_id": str(engine.id),
                    "black_engine_id": str(engine.id),
                    "runner_id": str(conn.runner_id),
                },
            )
            game_id = resp.json()["id"]
            doc = await Game.get(game_id)
            assert doc is not None and doc.creator_id == user.id

            other_headers = {"Authorization": f"Bearer {await mint_token(other)}"}
            resp = await client.post(f"/game/{game_id}/cancel", headers=other_headers)
            assert resp.status_code == 403

            for canceller in (admin, host):
                resp = await client.post(
                    "/game",
                    headers=headers,
                    json={
                        "white_engine_id": str(engine.id),
                        "black_engine_id": str(engine.id),
                        "runner_id": str(conn.runner_id),
                    },
                )
                game_id = resp.json()["id"]
                token = await mint_token(canceller)
                resp = await client.post(
                    f"/game/{game_id}/cancel",
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert resp.status_code == 204
    finally:
        connections.mark_offline(conn)


async def test_start_game_deals_an_opening_and_sends_it_to_the_runner() -> None:
    """A one-off game gets a book line too: two deterministic engines from the
    initial position play the same game every time."""
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=1)
    doc = None
    try:
        async with _client() as client:
            resp = await client.post(
                "/game",
                headers=headers,
                json={
                    "white_engine_id": str(engine.id),
                    "black_engine_id": str(engine.id),
                    "runner_id": str(conn.runner_id),
                },
            )
        assert resp.status_code == 200
        doc = await Game.get(resp.json()["id"])
        assert doc is not None
        assert doc.book == books.DEFAULT_SLUG
        assert len(doc.opening_moves) == books.PLIES
        assert doc.book_plies == books.PLIES

        # The runner is handed the line itself — no book file ever reaches it.
        cmd = conn.scheduled_commands.get_nowait()
        assert isinstance(cmd, ws_schemas.StartGame)
        assert cmd.opening == doc.opening_moves
    finally:
        if doc is not None:
            streams.game_registry.unregister(doc.id)
            conn.untrack_game(doc.id)
        connections.mark_offline(conn)


async def test_start_game_without_a_book() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=1)
    doc = None
    try:
        async with _client() as client:
            resp = await client.post(
                "/game",
                headers=headers,
                json={
                    "white_engine_id": str(engine.id),
                    "black_engine_id": str(engine.id),
                    "runner_id": str(conn.runner_id),
                    "book": books.NO_BOOK,
                },
            )
        assert resp.status_code == 200
        doc = await Game.get(resp.json()["id"])
        assert doc is not None
        assert doc.book is None and doc.opening_moves == []
    finally:
        if doc is not None:
            streams.game_registry.unregister(doc.id)
            conn.untrack_game(doc.id)
        connections.mark_offline(conn)


async def test_list_books_endpoint() -> None:
    async with _client() as client:
        resp = await client.get("/book")
    assert resp.status_code == 200
    rows = resp.json()
    assert [r["slug"] for r in rows] == [books.DEFAULT_SLUG]
    # A count, not the lines themselves.
    assert rows[0]["lines"] > 100
    assert rows[0]["plies"] == books.PLIES


async def test_game_list_names_the_tournament_and_carries_the_latest_score() -> None:
    _, user, engine, _ = await _setup()
    tour = await Tournament(
        name="Winter Open",
        creator=user,
        created_by=user.login,
        runner=Runner.link_from_id(uuid4()),
        tc="10+0.1",
        format=TournamentFormat.ROUND_ROBIN,
        games_per_pairing=1,
    ).insert()
    await factories.game(
        engine,
        tournament=tour,
        status=ws_schemas.GameStatus.PLAYING,
        moves=["e4", "e5", "Nf3"],
        score=Score(cp=-50),
        evals=[SearchInfo(score_cp=30), SearchInfo(score_cp=50), None],
        pgn="1. e4 e5 2. Nf3 *",
    ).insert()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        [row] = (await client.get("/game")).json()

    assert row["tournament_name"] == "Winter Open"
    assert row["score"] == {"cp": -50, "mate": None}
    assert not {"evals", "uci_tail", "pgn"} & row.keys()


async def test_game_list_keeps_playing_games_behind_a_pending_backlog() -> None:
    _, _, engine, _ = await _setup()

    def game(status: ws_schemas.GameStatus, **kw: object) -> Game:
        return factories.game(engine, status=status, **kw)

    playing = await game(ws_schemas.GameStatus.PLAYING).insert()
    await game(ws_schemas.GameStatus.ENDED, ended_at=utcnow()).insert()
    new = await game(ws_schemas.GameStatus.ABORTED, ended_at=utcnow()).insert()
    for _ in range(5):
        await game(ws_schemas.GameStatus.PENDING).insert()

    async with _client() as client:
        rows = (await client.get("/game", params={"limit": 1})).json()

    assert [r["id"] for r in rows] == [str(playing.id), str(new.id)]
