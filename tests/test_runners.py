import asyncio
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
from machineplay import schemas as ws_schemas
from machineplay.schemas import PROTOCOL, REFUSED, HardwareInfo

from app import signals
from app.auth.tokens import mint_token
from app.engines.models import Engine
from app.games import lifecycle, live
from app.games.models import AbortReason, Game, GameStatus
from app.main import app
from app.runners import connections, service as runners, session
from app.runners.models import Runner
from app.runners.schemas import RunnerTelemetry, RunnerUpdateRequest
from app.streaming import streams
from app.streaming.schemas import (
    GameEndEvent,
    GameStartEvent,
    MoveEvent,
    SnapshotEvent,
)
from app.users.models import User
from tests import factories
from tests.fakes import FakeWS

_HW = HardwareInfo(
    cpu_model="Test CPU",
    cpu_physical_cores=8,
    cpu_logical_cores=16,
    ram_total_bytes=32 * 1024**3,
)


def _hello(
    runner_id: UUID, name: str = "box", max_games: int = 4, hardware: HardwareInfo = _HW
) -> ws_schemas.Hello:
    return ws_schemas.Hello(
        protocol=PROTOCOL,
        version="0.4.0",
        runner_id=runner_id,
        name=name,
        max_games=max_games,
        hardware=hardware,
    )


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_list_runners_online_status() -> None:
    owner = await User(github_id=1, login="alice").insert()
    doc = await Runner(
        id=uuid4(), owner=owner, owner_login="alice", name="box", max_games=4
    ).insert()

    async with _client() as client:
        resp = await client.get("/runners")
    assert resp.status_code == 200
    [row] = resp.json()
    assert row["runner_id"] == str(doc.id)
    assert row["online"] is False
    assert row["active_games"] == 0

    # A live connection flips it online.
    conn = connections.mark_online(doc.id, max_games=4)
    try:
        async with _client() as client:
            resp = await client.get("/runners")
        [row] = resp.json()
        assert row["online"] is True
        assert row["max_games"] == 4
    finally:
        connections.mark_offline(conn)


async def test_stale_connection_cleanup_keeps_reconnected_runner_online() -> None:
    """A runner that reconnects before its old session's cleanup runs must stay
    online: the stale session's mark_offline must not pop the new connection."""
    runner_id = uuid4()
    old = connections.mark_online(runner_id, max_games=4)
    new = connections.mark_online(runner_id, max_games=4)  # reconnect supersedes

    events = connections.runner_stream.subscribe()
    connections.mark_offline(old)  # stale cleanup is a no-op
    assert events.empty()
    assert connections.find_online(runner_id) is new
    assert connections.is_current(new)
    assert not connections.is_current(old)

    connections.mark_offline(new)
    assert not connections.is_current(new)
    event = events.get_nowait()
    assert event.runner_id == runner_id
    assert event.online is False
    connections.runner_stream.unsubscribe(events)


async def test_get_runner_detail() -> None:
    owner = await User(github_id=20, login="ada").insert()
    doc = await Runner(
        id=uuid4(), owner=owner, owner_login="ada", name="adabox", description="hi"
    ).insert()

    async with _client() as client:
        resp = await client.get(f"/runner/{doc.id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["runner_id"] == str(doc.id)
    assert body["name"] == "adabox"
    assert body["description"] == "hi"
    assert body["online"] is False


async def test_get_unknown_runner_404() -> None:
    async with _client() as client:
        resp = await client.get(f"/runner/{uuid4()}")
    assert resp.status_code == 404


async def test_owner_can_edit_description() -> None:
    owner = await User(github_id=2, login="bob").insert()
    token = await mint_token(owner)
    doc = await Runner(
        id=uuid4(), owner=owner, owner_login="bob", name="bobbox"
    ).insert()

    async with _client() as client:
        resp = await client.patch(
            f"/runner/{doc.id}",
            headers={"Authorization": f"Bearer {token}"},
            json={"description": "my home server"},
        )
    assert resp.status_code == 200
    assert resp.json()["description"] == "my home server"
    refreshed = await Runner.get(doc.id)
    assert refreshed is not None and refreshed.description == "my home server"


async def test_non_owner_cannot_edit() -> None:
    owner = await User(github_id=3, login="carol").insert()
    other = await User(github_id=4, login="dave").insert()
    other_token = await mint_token(other)
    doc = await Runner(
        id=uuid4(), owner=owner, owner_login="carol", name="carolbox"
    ).insert()

    async with _client() as client:
        resp = await client.patch(
            f"/runner/{doc.id}",
            headers={"Authorization": f"Bearer {other_token}"},
            json={"description": "hijack"},
        )
    assert resp.status_code == 403


async def test_edit_unknown_runner_404() -> None:
    owner = await User(github_id=5, login="erin").insert()
    token = await mint_token(owner)

    async with _client() as client:
        resp = await client.patch(
            f"/runner/{uuid4()}",
            headers={"Authorization": f"Bearer {token}"},
            json={"description": "x"},
        )
    assert resp.status_code == 404


async def test_upsert_on_connect_creates_then_is_idempotent() -> None:
    owner = await User(github_id=6, login="frank").insert()
    runner_id = uuid4()

    created = await runners.upsert_on_connect(
        owner, _hello(runner_id, "franks-host", 8)
    )
    assert created is not None
    assert created.owner_login == "frank"
    assert created.name == "franks-host"
    assert created.description == ""
    assert created.hardware == _HW
    assert (created.protocol, created.version) == (PROTOCOL, "0.4.0")
    first_seen = created.last_seen_at
    assert first_seen is not None

    # Owner customises the metadata.
    await runners.edit_runner(
        owner, runner_id, RunnerUpdateRequest(name="renamed", description="desc")
    )

    # Reconnecting keeps owner-managed fields and only refreshes liveness/capacity
    # and runner-reported hardware.
    new_hw = _HW.model_copy(update={"cpu_model": "Upgraded CPU"})
    again = await runners.upsert_on_connect(
        owner, _hello(runner_id, "franks-host", 16, new_hw)
    )
    assert again is not None
    assert again.name == "renamed"
    assert again.description == "desc"
    assert again.max_games == 16
    assert again.hardware == new_hw
    assert again.last_seen_at is not None
    assert again.last_seen_at >= first_seen


async def test_upsert_rejects_owner_mismatch() -> None:
    owner = await User(github_id=7, login="grace").insert()
    intruder = await User(github_id=8, login="mallory").insert()
    runner_id = uuid4()

    assert await runners.upsert_on_connect(owner, _hello(runner_id)) is not None
    # A different user claiming the same id is refused.
    assert await runners.upsert_on_connect(intruder, _hello(runner_id)) is None
    doc = await Runner.get(runner_id)
    assert doc is not None and doc.owner_login == "grace"


async def test_runner_ws_persists_hardware_and_streams_telemetry() -> None:
    owner = await User(github_id=30, login="heidi").insert()
    token = await mint_token(owner)
    runner_id = uuid4()

    intro = _hello(runner_id, "heidi-box", 4)
    telemetry = ws_schemas.Telemetry(
        cpu_percent=42.5, ram_used_bytes=8 * 1024**3, ram_percent=25.0
    )
    ws = FakeWS(
        [intro.model_dump_json(), telemetry.model_dump_json()],
        f"Bearer {token}",
    )

    feed = connections.runner_stream.subscribe()
    try:
        await session.runner_session(ws)  # type: ignore[arg-type]
    finally:
        connections.runner_stream.unsubscribe(feed)

    # Static hardware is persisted on the durable doc (survives offline).
    doc = await Runner.get(runner_id)
    assert doc is not None and doc.hardware == _HW

    # The live feed saw: connect (online, no telemetry), the telemetry sample,
    # then offline on disconnect.
    events = []
    while not feed.empty():
        events.append(feed.get_nowait())
    assert [(e.online, e.telemetry) for e in events] == [
        (True, None),
        (
            True,
            RunnerTelemetry(
                cpu_percent=42.5, ram_used_bytes=8 * 1024**3, ram_percent=25.0
            ),
        ),
        (False, None),
    ]

    # Runner went offline, so it no longer appears in the live snapshot.
    assert runner_id not in {e.runner_id for e in connections.live_snapshot()}


async def test_runner_ws_refuses_a_malformed_intro() -> None:
    owner = await User(github_id=33, login="kim").insert()
    ws = FakeWS(['{"cmd": "from_the_future"}'], f"Bearer {await mint_token(owner)}")

    await session.runner_session(ws)  # type: ignore[arg-type]

    assert ws.closed is not None and ws.closed[0] == REFUSED
    assert await Runner.find_all().count() == 0


async def test_runner_ws_refuses_an_old_protocol() -> None:
    owner = await User(github_id=36, login="nia").insert()
    old = _hello(uuid4()).model_copy(update={"protocol": "0.9"})
    ws = FakeWS([old.model_dump_json()], f"Bearer {await mint_token(owner)}")

    await session.runner_session(ws)  # type: ignore[arg-type]

    assert ws.closed is not None and ws.closed[0] == REFUSED
    assert await Runner.find_all().count() == 0


async def test_closing_the_outbox_closes_the_runner_socket() -> None:
    owner = await User(github_id=34, login="lee").insert()
    runner_id = uuid4()
    intro = _hello(runner_id, "lee-box", 1)
    ws = FakeWS(
        [intro.model_dump_json()], f"Bearer {await mint_token(owner)}", hold=True
    )

    task = asyncio.create_task(session.runner_session(ws))  # type: ignore[arg-type]
    while (conn := connections.find_online(runner_id)) is None:
        await asyncio.sleep(0)
    conn.outbox.close("go away")
    await task

    assert ws.closed == (REFUSED, "go away")
    assert connections.find_online(runner_id) is None


async def _playing_game(owner: User) -> Game:
    engine = await Engine.find_one(Engine.owner_login == owner.login) or (
        await Engine(name="e", owner=owner, owner_login=owner.login).insert()
    )
    return await factories.game(engine, status=GameStatus.PLAYING).insert()


async def test_runner_ws_ignores_events_for_foreign_games() -> None:
    """A runner must not be able to write games it wasn't scheduled to play."""
    owner = await User(github_id=31, login="ivan").insert()
    token = await mint_token(owner)
    game = await _playing_game(owner)
    # The game is live, but scheduled on some *other* runner.
    streams.game_registry.register_game(game.id, uuid4())

    intro = _hello(uuid4(), "ivan-box", 4)
    foreign_end = ws_schemas.GameEnd(game_id=game.id, result="1-0", pgn="fake")
    ws = FakeWS(
        [intro.model_dump_json(), foreign_end.model_dump_json()], f"Bearer {token}"
    )
    try:
        await session.runner_session(ws)  # type: ignore[arg-type]

        refreshed = await Game.get(game.id)
        assert refreshed is not None
        assert refreshed.status == GameStatus.PLAYING
        assert refreshed.pgn is None
    finally:
        streams.game_registry.unregister(game.id)


async def _passes(runner_id: UUID) -> list[None]:
    """Counts a fake dispatch worker's passes after its first."""
    passes: list[None] = []

    async def work() -> None:
        passes.append(None)

    signals.start(runner_id, work)
    await signals.drain()
    passes.clear()
    return passes


async def test_finish_game_persists_frees_slot_and_wakes_the_runner() -> None:
    owner = await User(github_id=32, login="judy").insert()
    game = await _playing_game(owner)
    conn = connections.mark_online(uuid4(), max_games=2)
    live.go_live(game, conn)
    passes = await _passes(conn.runner_id)
    try:
        await lifecycle.finish_game(
            game.id,
            GameEndEvent(result="0-1", pgn="1. e4 0-1", reason="checkmate"),
        )
        await signals.drain()
    finally:
        connections.mark_offline(conn)

    refreshed = await Game.get(game.id)
    assert refreshed is not None
    assert refreshed.status == GameStatus.ENDED
    assert refreshed.result == "0-1"
    assert refreshed.reason == "checkmate"
    assert refreshed.pgn == "1. e4 0-1"
    assert refreshed.ended_at is not None
    assert conn.active_games == 0  # slot freed
    assert len(passes) == 1


async def test_release_hands_the_home_feed_spot_to_another_live_game() -> None:
    owner = await User(github_id=34, login="lev").insert()
    shown = await _playing_game(owner)
    waiting = await factories.game(
        await Engine(name="f", owner=owner, owner_login=owner.login).insert(),
        status=GameStatus.PLAYING,
    ).insert()
    conn = connections.mark_online(uuid4(), max_games=2)
    live.go_live(shown, conn)
    live.go_live(waiting, conn)
    feed = streams.live_stream
    feed.tracked.clear()
    feed.broadcast(
        shown.id,
        GameStartEvent(white_name="e", black_name="e"),
    )
    events = feed.subscribe()
    try:
        await live.release(shown.id)

        assert live.runner_of(shown.id) is None
        assert conn.active_games == 1
        assert feed.tracked == {waiting.id}
        promoted_id, snapshot = events.get_nowait()
        assert promoted_id == waiting.id
        assert isinstance(snapshot, SnapshotEvent)
    finally:
        feed.unsubscribe(events)
        await live.release(waiting.id)
        connections.mark_offline(conn)


async def test_only_the_first_ending_applies_and_wakes_the_runner() -> None:
    owner = await User(github_id=33, login="kim").insert()
    game = await _playing_game(owner)
    conn = connections.mark_online(uuid4(), max_games=2)
    live.go_live(game, conn)
    passes = await _passes(conn.runner_id)
    try:
        await lifecycle.finish_game(
            game.id, GameEndEvent(result="1-0", reason="checkmate")
        )
        await signals.drain()
        # Live again, so a second ending that applied would wake the runner.
        live.go_live(game, conn)
        await lifecycle.finish_game(
            game.id,
            GameEndEvent(result="*", status=GameStatus.ABORTED, reason="cancelled"),
        )
        await signals.drain()
    finally:
        await live.release(game.id)
        connections.mark_offline(conn)

    refreshed = await Game.get(game.id)
    assert refreshed is not None
    assert refreshed.status == GameStatus.ENDED
    assert (refreshed.result, refreshed.reason) == ("1-0", "checkmate")
    assert len(passes) == 1


async def test_runner_detail_lists_playing_and_finished_games() -> None:
    owner = await User(github_id=30, login="rio").insert()
    doc = await Runner(id=uuid4(), owner=owner, owner_login="rio", name="r").insert()
    engine = await Engine(name="e", owner=owner, owner_login="rio").insert()

    def game(status: GameStatus) -> Game:
        return factories.game(engine, runner=doc, status=status)

    await game(GameStatus.PLAYING).insert()
    await game(GameStatus.ENDED).insert()
    await game(GameStatus.ENDED).insert()
    await game(GameStatus.ABORTED).insert()

    async with _client() as client:
        body = (await client.get(f"/runner/{doc.id}")).json()
        listed = (await client.get("/runners")).json()

    assert body["games_played"] == 2
    assert len(body["playing"]) == 1
    assert len(body["recent"]) == 2
    assert listed[0]["games_played"] == 2


async def test_runner_ws_skips_unknown_messages() -> None:
    owner = await User(github_id=35, login="max").insert()
    runner_id = uuid4()
    hello = _hello(runner_id, "m", 1)
    telemetry = ws_schemas.Telemetry(cpu_percent=1.0, ram_used_bytes=1, ram_percent=1.0)
    ws = FakeWS(
        [
            hello.model_dump_json(),
            '{"type": "from_the_future"}',
            telemetry.model_dump_json(),
        ],
        f"Bearer {await mint_token(owner)}",
    )
    feed = connections.runner_stream.subscribe()
    try:
        await session.runner_session(ws)  # type: ignore[arg-type]
    finally:
        connections.runner_stream.unsubscribe(feed)

    events = []
    while not feed.empty():
        events.append(feed.get_nowait())
    assert [e.telemetry is not None for e in events] == [False, True, False]


async def test_runner_moves_are_persisted_and_streamed() -> None:
    owner = await User(github_id=36, login="nia").insert()
    game = await _playing_game(owner)
    conn = connections.mark_online(uuid4(), max_games=1)
    live.go_live(game, conn)
    events = streams.game_registry.get_game(game.id).subscribe()
    try:
        await session.on_game_message(
            conn,
            ws_schemas.Move(
                game_id=game.id,
                ply=0,
                uci="e2e4",
                san="e4",
                fen="fen",
                white_clock=29.0,
                black_clock=30.0,
            ),
        )
        await session.on_game_message(
            conn,
            ws_schemas.GameEnd(
                game_id=game.id,
                result="1-0",
                termination="time forfeit",
                pgn="1. e4 1-0",
            ),
        )
    finally:
        await live.release(game.id)
        connections.mark_offline(conn)

    move = events.get_nowait()
    assert isinstance(move, MoveEvent) and (move.ply, move.san) == (0, "e4")
    end = events.get_nowait()
    assert isinstance(end, GameEndEvent) and end.reason == "time forfeit"
    refreshed = await Game.get(game.id)
    assert refreshed is not None
    assert (refreshed.status, refreshed.moves) == (GameStatus.ENDED, ["e4"])


async def test_runner_abort_codes() -> None:
    owner = await User(github_id=37, login="oli").insert()
    known = await _playing_game(owner)
    unknown = await _playing_game(owner)
    conn = connections.mark_online(uuid4(), max_games=2)
    live.go_live(known, conn)
    live.go_live(unknown, conn)
    try:
        await session.on_game_message(
            conn,
            ws_schemas.GameAbort(
                game_id=known.id,
                code=ws_schemas.AbortCode.ENGINE_FAILED,
                detail="White is not responsive",
            ),
        )
        await session.on_game_message(
            conn, ws_schemas.GameAbort(game_id=unknown.id, code="cosmic_rays")
        )
    finally:
        connections.mark_offline(conn)

    a = await Game.get(known.id)
    b = await Game.get(unknown.id)
    assert a is not None and b is not None
    assert (a.status, a.abort_reason, a.reason) == (
        GameStatus.ABORTED,
        AbortReason.ENGINE_FAILED,
        "White is not responsive",
    )
    assert (b.status, b.abort_reason, b.reason) == (
        GameStatus.ABORTED,
        None,
        "cosmic rays",
    )


def test_every_abort_code_is_an_abort_reason() -> None:
    assert {c.value for c in ws_schemas.AbortCode} <= {r.value for r in AbortReason}


async def test_a_refused_game_goes_back_to_pending_and_wakes_nothing() -> None:
    owner = await User(github_id=38, login="pat").insert()
    refused = await _playing_game(owner)
    conn = connections.mark_online(uuid4(), max_games=1)
    live.go_live(refused, conn)
    passes = await _passes(conn.runner_id)
    try:
        await session.on_game_message(
            conn, ws_schemas.RefuseGame(game_id=refused.id, reason="runner at capacity")
        )
        await signals.drain()
        assert conn.active_games == 0
        assert passes == []
    finally:
        connections.mark_offline(conn)

    doc = await Game.get(refused.id)
    assert doc is not None and doc.status == GameStatus.PENDING


async def test_a_stopped_game_holds_its_slot_until_the_runner_reports_it() -> None:
    owner = await User(github_id=39, login="quinn").insert()
    game = await _playing_game(owner)
    conn = connections.mark_online(uuid4(), max_games=1)
    live.go_live(game, conn)
    passes = await _passes(conn.runner_id)
    try:
        await lifecycle.abort_game(game.id, AbortReason.CANCELLED)
        await signals.drain()
        assert isinstance(conn.outbox.get_nowait(), ws_schemas.StopGame)
        assert conn.is_full()
        assert conn.game_ids() == []

        # A late move of the stopped game changes nothing.
        await session.on_game_message(
            conn,
            ws_schemas.Move(
                game_id=game.id,
                ply=0,
                uci="e2e4",
                san="e4",
                fen="x",
                white_clock=1.0,
                black_clock=1.0,
            ),
        )
        assert conn.is_full()

        passes.clear()
        await session.on_game_message(
            conn,
            ws_schemas.GameAbort(game_id=game.id, code=ws_schemas.AbortCode.STOPPED),
        )
        await signals.drain()
        assert conn.active_games == 0
        assert len(passes) == 1
    finally:
        connections.mark_offline(conn)

    doc = await Game.get(game.id)
    assert doc is not None
    assert (doc.status, doc.abort_reason) == (GameStatus.ABORTED, AbortReason.CANCELLED)
    assert doc.moves == []
