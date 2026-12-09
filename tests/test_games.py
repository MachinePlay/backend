from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient, Response
from machineplay import schemas as ws_schemas
from machineplay.schemas import SearchInfo

from app import signals
from app.auth.tokens import mint_token
from app.books import service as books
from app.documents import utcnow
from app.engines.models import Engine, EngineVersion
from app.fields import TimeControl
from app.games import service as games
from app.games.models import AbortReason, Game, GameStatus, Score
from app.main import app
from app.runners import connections, dispatch, session
from app.runners.models import Runner
from app.streaming import streams
from app.streaming.schemas import GameEndEvent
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
        options=[],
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
        options=[],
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


async def _online_runner(
    user: User,
    max_games: int,
    engine_memory_mb: int | None = None,
    protocol: str = ws_schemas.PROTOCOL,
) -> connections.RunnerConnection:
    doc = await Runner(
        id=uuid4(),
        owner=user,
        owner_login=user.login,
        name="box",
        max_games=max_games,
        engine_memory_mb=engine_memory_mb,
    ).insert()
    conn = connections.mark_online(
        doc.id,
        max_games=max_games,
        protocol=protocol,
        engine_memory_mb=engine_memory_mb,
    )
    dispatch.start_worker(conn)
    return conn


def _cleanup(conn: connections.RunnerConnection) -> None:
    for game_id in conn.game_ids():
        streams.game_registry.unregister(game_id)
    connections.mark_offline(conn)


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _start(
    client: AsyncClient,
    headers: dict[str, str],
    engine: Engine,
    runner_id: UUID,
    **extra: object,
) -> Response:
    """POST /game, then let the runner's worker dispatch it."""
    resp = await client.post(
        "/game",
        headers=headers,
        json={
            "white_engine_id": str(engine.id),
            "black_engine_id": str(engine.id),
            "runner_id": str(runner_id),
            **extra,
        },
    )
    await signals.drain()
    return resp


async def _status(game_id: object) -> GameStatus:
    doc = await Game.get(game_id)
    assert doc is not None
    return doc.status


async def test_start_game_queues_and_the_runner_starts_it() -> None:
    headers, user, engine, version = await _setup()
    conn = await _online_runner(user, max_games=2)
    try:
        async with _client() as client:
            resp = await _start(client, headers, engine, conn.runner_id, tc="10+0.1")
        assert resp.status_code == 200

        doc = await Game.get(resp.json()["id"])
        assert doc is not None
        assert doc.tc == "10+0.1"
        assert doc.runner_id == conn.runner_id
        assert doc.white_version_id == version.id
        assert doc.black_version_id == version.id
        assert doc.status == GameStatus.PLAYING

        assert conn.active_games == 1
        cmd = conn.outbox.get_nowait()
        assert isinstance(cmd, ws_schemas.StartGame)
        assert (cmd.base, cmd.increment) == (10, 0.1)
    finally:
        _cleanup(conn)


async def test_a_game_is_pending_until_scheduled() -> None:
    _, user, engine, version = await _setup()
    doc = await games.build_game(
        engine,
        engine,
        version,
        version,
        tc=TimeControl("10+0.1"),
        creator=user,
        white_memory_mb=64,
        black_memory_mb=64,
    ).insert()
    assert doc.status == GameStatus.PENDING
    assert await _status(doc.id) == GameStatus.PENDING

    conn = connections.mark_online(uuid4(), max_games=1)
    try:
        await dispatch.schedule_game(doc, conn, version, version)
        assert conn.active_games == 1
        assert await _status(doc.id) == GameStatus.PLAYING
    finally:
        _cleanup(conn)


async def test_a_game_on_a_full_runner_waits_for_a_slot() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=1)
    try:
        async with _client() as client:
            first = (await _start(client, headers, engine, conn.runner_id)).json()
            resp = await _start(client, headers, engine, conn.runner_id)
        assert resp.status_code == 200
        waiting = resp.json()["id"]
        assert await _status(waiting) == GameStatus.PENDING

        await factories.finish_game(
            UUID(first["id"]),
            GameEndEvent(result="1-0", status=GameStatus.ENDED),
        )
        assert await _status(waiting) == GameStatus.PLAYING
    finally:
        _cleanup(conn)


async def test_a_game_queued_before_its_runner_connected_starts_on_connect() -> None:
    """Also what a backend restart between insert and dispatch leaves."""
    _, user, engine, version = await _setup()
    runner_id = uuid4()
    doc = await games.build_game(
        engine,
        engine,
        version,
        version,
        tc=TimeControl("10+0.1"),
        creator=user,
        white_memory_mb=64,
        black_memory_mb=64,
        runner_id=runner_id,
    ).insert()

    conn = connections.mark_online(runner_id, max_games=1)
    dispatch.start_worker(conn)
    try:
        await signals.drain()
        assert await _status(doc.id) == GameStatus.PLAYING
    finally:
        _cleanup(conn)


async def test_each_engine_runs_under_the_memory_limit_its_game_chose() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=1, engine_memory_mb=400)
    try:
        async with _client() as client:
            resp = await _start(
                client,
                headers,
                engine,
                conn.runner_id,
                white_memory_mb=300,
                black_memory_mb=100,
            )
        assert resp.status_code == 200
        cmd = conn.outbox.get_nowait()
        assert isinstance(cmd, ws_schemas.StartGame)
        assert (cmd.white.memory_mb, cmd.black.memory_mb) == (300, 100)
        doc = await Game.get(resp.json()["id"])
        assert doc is not None
        assert (doc.white_memory_mb, doc.black_memory_mb) == (300, 100)
    finally:
        _cleanup(conn)


async def test_a_game_over_the_runners_engine_memory_is_refused() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=1, engine_memory_mb=400)
    try:
        async with _client() as client:
            resp = await _start(
                client,
                headers,
                engine,
                conn.runner_id,
                white_memory_mb=300,
                black_memory_mb=101,
            )
        assert resp.status_code == 422
        assert "400 MB" in resp.json()["error"]["message"]
        assert await Game.find_all().count() == 0
    finally:
        _cleanup(conn)


async def test_a_game_waits_for_engine_memory_held_by_another() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=2, engine_memory_mb=400)
    try:
        async with _client() as client:
            mem = {"white_memory_mb": 150, "black_memory_mb": 150}
            first = (
                await _start(client, headers, engine, conn.runner_id, **mem)
            ).json()
            resp = await _start(client, headers, engine, conn.runner_id, **mem)
        waiting = resp.json()["id"]
        # Two slots, but two games of 300 MiB are over 400.
        assert conn.active_games == 1
        assert await _status(waiting) == GameStatus.PENDING

        await factories.finish_game(
            UUID(first["id"]), GameEndEvent(result="1-0", status=GameStatus.ENDED)
        )
        assert await _status(waiting) == GameStatus.PLAYING
    finally:
        _cleanup(conn)


async def test_a_queued_game_the_runner_could_never_hold_is_aborted() -> None:
    """Its runner came back with a smaller budget than the game was made for."""
    _, user, engine, version = await _setup()
    runner_id = uuid4()
    doc = await games.build_game(
        engine,
        engine,
        version,
        version,
        tc=TimeControl("10+0.1"),
        creator=user,
        white_memory_mb=256,
        black_memory_mb=256,
        runner_id=runner_id,
    ).insert()

    conn = connections.mark_online(runner_id, max_games=1, engine_memory_mb=256)
    dispatch.start_worker(conn)
    try:
        await signals.drain()
        aborted = await Game.get(doc.id)
        assert aborted is not None
        assert aborted.status == GameStatus.ABORTED
        assert aborted.abort_reason == AbortReason.OVER_MEMORY_BUDGET
    finally:
        _cleanup(conn)


async def test_each_engine_gets_the_uci_options_its_game_chose() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=1)
    skill = {"name": "Skill Level", "value": "3"}
    try:
        async with _client() as client:
            resp = await _start(
                client, headers, engine, conn.runner_id, white_options=[skill]
            )
            game = (await client.get(f"/game/{resp.json()['id']}")).json()
        cmd = conn.outbox.get_nowait()
        assert isinstance(cmd, ws_schemas.StartGame)
        assert cmd.white.options == [ws_schemas.UciOption(**skill)]
        assert cmd.black.options == []
        assert (game["white_options"], game["black_options"]) == ([skill], [])
    finally:
        _cleanup(conn)


async def test_an_option_with_a_line_break_is_refused() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=1)
    try:
        async with _client() as client:
            resp = await _start(
                client,
                headers,
                engine,
                conn.runner_id,
                black_options=[{"name": "Hash", "value": "1\nquit"}],
            )
        assert resp.status_code == 422
        assert await Game.find_all().count() == 0
    finally:
        _cleanup(conn)


async def test_options_need_a_runner_that_knows_them() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=1, protocol="1.3")
    try:
        async with _client() as client:
            resp = await _start(
                client,
                headers,
                engine,
                conn.runner_id,
                white_options=[{"name": "Hash", "value": "32"}],
            )
            plain = await _start(client, headers, engine, conn.runner_id)
        assert resp.status_code == 422
        assert "upgrade" in resp.json()["error"]["message"]
        assert plain.status_code == 200
    finally:
        _cleanup(conn)


async def test_a_queued_game_with_options_on_an_older_runner_is_aborted() -> None:
    """Its runner came back on a machineplay from before UCI options."""
    _, user, engine, version = await _setup()
    runner_id = uuid4()
    doc = await games.build_game(
        engine,
        engine,
        version,
        version,
        tc=TimeControl("10+0.1"),
        creator=user,
        white_memory_mb=64,
        black_memory_mb=64,
        runner_id=runner_id,
        black_options=[ws_schemas.UciOption(name="Hash", value="32")],
    ).insert()

    conn = connections.mark_online(runner_id, max_games=1, protocol="1.3")
    dispatch.start_worker(conn)
    try:
        await signals.drain()
        aborted = await Game.get(doc.id)
        assert aborted is not None
        assert aborted.status == GameStatus.ABORTED
        assert aborted.abort_reason == AbortReason.OPTIONS_UNSUPPORTED
    finally:
        _cleanup(conn)


async def test_a_user_can_queue_only_a_few_games() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=0)
    try:
        async with _client() as client:
            for _ in range(games.MAX_QUEUED):
                resp = await _start(client, headers, engine, conn.runner_id)
                assert resp.status_code == 200
            resp = await _start(client, headers, engine, conn.runner_id)
        assert resp.status_code == 409
        assert await Game.find_all().count() == games.MAX_QUEUED
    finally:
        _cleanup(conn)


async def test_start_game_rejects_bad_tc() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=2)
    try:
        async with _client() as client:
            resp = await _start(client, headers, engine, conn.runner_id, tc="banana")
        assert resp.status_code == 422
        assert await Game.find_all().count() == 0
    finally:
        _cleanup(conn)


async def test_cancel_game_aborts_and_tells_runner() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=2)
    try:
        async with _client() as client:
            resp = await _start(client, headers, engine, conn.runner_id)
            assert resp.status_code == 200
            game_id = resp.json()["id"]
            conn.outbox.get_nowait()  # drop the StartGame

            resp = await client.post(f"/game/{game_id}/cancel", headers=headers)
            assert resp.status_code == 204

            doc = await Game.get(game_id)
            assert doc is not None
            assert doc.status == GameStatus.ABORTED
            assert doc.reason == "cancelled"
            # The runner was told to kill the game, whose slot it holds until
            # the containers are gone.
            stop = conn.outbox.get_nowait()
            assert isinstance(stop, ws_schemas.StopGame)
            assert str(stop.game_id) == game_id
            assert conn.active_games == 1
            await session.on_game_message(
                conn,
                ws_schemas.GameAbort(
                    game_id=stop.game_id, code=ws_schemas.AbortCode.STOPPED
                ),
            )
            assert conn.active_games == 0

            # Cancelling a game that already ended is a conflict.
            resp = await client.post(f"/game/{game_id}/cancel", headers=headers)
            assert resp.status_code == 409
    finally:
        _cleanup(conn)


async def test_cancel_a_waiting_game() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=0)
    try:
        async with _client() as client:
            game_id = (await _start(client, headers, engine, conn.runner_id)).json()[
                "id"
            ]
            resp = await client.post(f"/game/{game_id}/cancel", headers=headers)
        assert resp.status_code == 204
        doc = await Game.get(game_id)
        assert doc is not None
        assert (doc.status, doc.reason) == (GameStatus.ABORTED, "cancelled")
        assert conn.outbox.empty()
    finally:
        _cleanup(conn)


async def test_cancel_game_is_creator_runner_owner_or_admin_only() -> None:
    headers, user, engine, _ = await _setup()
    other = await User(github_id=21, login="other").insert()
    admin = await User(github_id=22, login="admin", is_admin=True).insert()
    host = await User(github_id=23, login="host").insert()
    conn = await _online_runner(host, max_games=2)
    try:
        async with _client() as client:
            game_id = (await _start(client, headers, engine, conn.runner_id)).json()[
                "id"
            ]
            doc = await Game.get(game_id)
            assert doc is not None and doc.creator_id == user.id

            other_headers = {"Authorization": f"Bearer {await mint_token(other)}"}
            resp = await client.post(f"/game/{game_id}/cancel", headers=other_headers)
            assert resp.status_code == 403

            for canceller in (admin, host):
                resp = await _start(client, headers, engine, conn.runner_id)
                game_id = resp.json()["id"]
                token = await mint_token(canceller)
                resp = await client.post(
                    f"/game/{game_id}/cancel",
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert resp.status_code == 204
    finally:
        _cleanup(conn)


async def test_start_game_deals_an_opening_and_sends_it_to_the_runner() -> None:
    """A one-off game gets a book line too: two deterministic engines from the
    initial position play the same game every time."""
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=1)
    try:
        async with _client() as client:
            resp = await _start(client, headers, engine, conn.runner_id)
        assert resp.status_code == 200
        doc = await Game.get(resp.json()["id"])
        assert doc is not None
        assert doc.book == books.DEFAULT_SLUG
        assert len(doc.opening_moves) == books.PLIES
        assert doc.book_plies == books.PLIES

        # The runner is handed the line itself — no book file ever reaches it.
        cmd = conn.outbox.get_nowait()
        assert isinstance(cmd, ws_schemas.StartGame)
        assert cmd.opening == doc.opening_moves
    finally:
        _cleanup(conn)


async def test_start_game_without_a_book() -> None:
    headers, user, engine, _ = await _setup()
    conn = await _online_runner(user, max_games=1)
    try:
        async with _client() as client:
            resp = await _start(
                client, headers, engine, conn.runner_id, book=books.NO_BOOK
            )
        assert resp.status_code == 200
        doc = await Game.get(resp.json()["id"])
        assert doc is not None
        assert doc.book is None and doc.opening_moves == []
    finally:
        _cleanup(conn)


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
        status=GameStatus.PLAYING,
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
    assert row["rating_category"] == "bullet"
    assert not {"evals", "uci_tail", "pgn"} & row.keys()


async def test_game_list_keeps_playing_games_behind_a_pending_backlog() -> None:
    _, _, engine, _ = await _setup()

    def game(status: GameStatus, **kw: object) -> Game:
        return factories.game(engine, status=status, **kw)

    playing = await game(GameStatus.PLAYING).insert()
    await game(GameStatus.ENDED, ended_at=utcnow()).insert()
    new = await game(GameStatus.ABORTED, ended_at=utcnow()).insert()
    for _ in range(5):
        await game(GameStatus.PENDING).insert()

    async with _client() as client:
        rows = (await client.get("/game", params={"limit": 1})).json()

    assert [r["id"] for r in rows] == [str(playing.id), str(new.id)]
