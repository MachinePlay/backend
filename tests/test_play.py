import json
from base64 import b64encode
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient, Response
from itsdangerous import TimestampSigner
from machineplay import play_protocol as protocol
from machineplay.schemas import SearchInfo

from app.config import settings
from app.games.models import GameStatus
from app.main import app
from app.play import service as play, tables
from app.play.models import HumanGame, Side
from app.play.schemas import PlayStateEvent
from app.play.tables import Host
from app.users.models import User


async def _user(login: str = "alice", github_id: int = 1) -> User:
    return await User(github_id=github_id, login=login).insert()


async def _post(
    user: User, game_id: UUID, action: str, body: dict[str, object] | None = None
) -> Response:
    payload = b64encode(json.dumps({"user_id": str(user.id)}).encode())
    cookie = TimestampSigner(settings.secret_key).sign(payload).decode()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        client.cookies.set("session", cookie)
        return await client.post(f"/play/{game_id}/{action}", json=body)


async def _move(user: User, game_id: UUID, uci: str, ply: int) -> int:
    return (await _post(user, game_id, "move", {"uci": uci, "ply": ply})).status_code


@asynccontextmanager
async def _host(user: User, name: str = "engine") -> AsyncIterator[Host]:
    host = await play.connect_host(user, name)
    try:
        yield host
    finally:
        await play.disconnect_host(host)


def _sent(host: Host) -> list[protocol.BackendMessage | str]:
    return [host.outbox.get_nowait() for _ in range(host.outbox.qsize())]


def _search(host: Host) -> protocol.Search:
    last = _sent(host)[-1]
    assert isinstance(last, protocol.Search)
    return last


async def _answer(host: Host, search: protocol.Search, uci: str) -> None:
    await play.on_message(
        host,
        protocol.BestMove(
            search_id=search.search_id, move=uci, info=SearchInfo(depth=3, score_cp=20)
        ),
    )


async def _black_game(user: User, host: Host) -> UUID:
    resp = await _post(user, host.table.game_id, "new", {"human_side": "black"})
    return UUID(resp.json()["id"])


async def test_a_move_is_searched_and_answered() -> None:
    user = await _user()
    async with _host(user) as host:
        game_id = host.table.game_id
        [welcome] = _sent(host)
        assert welcome == protocol.Welcome(game_id=game_id, open_page=True)

        assert await _move(user, game_id, "e2e4", 0) == 204
        search = _search(host)
        assert (search.moves, search.restart) == (["e2e4"], False)
        assert (await play.game_out(game_id)).thinking

        await _answer(host, search, "e7e5")
        out = await play.game_out(game_id)
        assert out.moves == ["e4", "e5"]
        assert [e.score_cp if e else None for e in out.evals] == [None, 20]
        assert (out.online, out.thinking) == (True, False)
    assert not (await play.game_out(game_id)).online


async def test_moves_are_checked() -> None:
    user = await _user()
    stranger = await _user("bob", 2)
    async with _host(user) as host:
        game_id = host.table.game_id
        assert await _move(stranger, game_id, "e2e4", 0) == 403
        assert await _move(user, game_id, "e2e5", 0) == 422
        assert await _move(user, game_id, "0000", 0) == 422
        assert await _move(user, game_id, "e2e4", 2) == 409
        assert await _move(user, game_id, "e2e4", 0) == 204
        assert await _move(user, game_id, "e7e5", 1) == 409
        assert await _move(user, uuid4(), "e2e4", 0) == 404


async def test_a_failed_search_waits_for_a_retry() -> None:
    user = await _user()
    async with _host(user) as host:
        game_id = host.table.game_id
        await _move(user, game_id, "e2e4", 0)
        failed = protocol.Failed(search_id=_search(host).search_id, reason="crashed")
        await play.on_message(host, failed)
        out = await play.game_out(game_id)
        assert (out.error, out.thinking, out.status) == ("crashed", False, "playing")

        assert (await _post(user, game_id, "retry")).status_code == 204
        search = _search(host)
        assert (search.moves, search.restart) == (["e2e4"], True)
        assert (await play.game_out(game_id)).error is None

        await _answer(host, search, "e2e4")
        assert (await play.game_out(game_id)).error == "illegal move 'e2e4'"


async def test_retry_replaces_the_engines_last_move() -> None:
    user = await _user()
    async with _host(user) as host:
        game_id = host.table.game_id
        assert (await _post(user, game_id, "retry")).status_code == 409
        await _move(user, game_id, "e2e4", 0)
        await _answer(host, _search(host), "e7e5")
        await _post(user, game_id, "retry")
        search = _search(host)
        assert search.moves == ["e2e4"]
        await _answer(host, search, "c7c5")
        assert (await play.game_out(game_id)).moves == ["e4", "c5"]


async def test_takeback_returns_the_turn_and_drops_the_search() -> None:
    user = await _user()
    async with _host(user) as host:
        game_id = host.table.game_id
        assert (await _post(user, game_id, "takeback")).status_code == 409
        await _move(user, game_id, "e2e4", 0)
        search = _search(host)
        assert (await _post(user, game_id, "takeback")).status_code == 204
        assert _sent(host) == [protocol.Stop()]
        await _answer(host, search, "e7e5")
        assert (await play.game_out(game_id)).moves == []

        await _move(user, game_id, "d2d4", 0)
        await _answer(host, _search(host), "d7d5")
        await _post(user, game_id, "takeback")
        assert (await play.game_out(game_id)).moves == []


async def test_as_black_the_engine_opens_and_its_move_stays() -> None:
    user = await _user()
    async with _host(user) as host:
        first = host.table.game_id
        game_id = await _black_game(user, host)
        search = _search(host)
        assert (search.game_id, search.moves) == (game_id, [])
        await _answer(host, search, "e2e4")
        assert (await _post(user, game_id, "takeback")).status_code == 409
        old = await play.get_game(first)
        assert (old.status, old.reason) == (GameStatus.ABORTED, "abandoned")


async def test_rerunning_the_command_resumes_the_game() -> None:
    user = await _user()
    async with _host(user) as host:
        game_id = host.table.game_id
        await _move(user, game_id, "e2e4", 0)
    async with _host(user, "another") as other:
        assert other.table.game_id != game_id
    async with _host(user) as host:
        assert host.table.game_id == game_id
        assert _search(host).moves == ["e2e4"]


async def test_moving_while_paused_is_searched_on_resume() -> None:
    user = await _user()
    async with _host(user) as host:
        game_id = host.table.game_id
    assert await _move(user, game_id, "e2e4", 0) == 204
    assert (await _post(user, game_id, "retry")).status_code == 409
    async with _host(user) as host:
        assert _search(host).moves == ["e2e4"]


async def test_a_second_terminal_replaces_the_first() -> None:
    user = await _user()
    async with _host(user) as first, _host(user) as second:
        assert isinstance(_sent(first)[-1], str)
        await play.disconnect_host(first)
        assert (await play.game_out(second.table.game_id)).online


async def test_checkmate_ends_the_game() -> None:
    user = await _user()
    async with _host(user) as host:
        game_id = host.table.game_id
        ply = 0
        for human, engine in (("f2f3", "e7e5"), ("g2g4", "d8h4")):
            await _move(user, game_id, human, ply)
            await _answer(host, _search(host), engine)
            ply += 2
        out = await play.game_out(game_id)
        assert (out.status, out.result, out.reason) == ("ended", "0-1", "checkmate")
        assert await _move(user, game_id, "a2a3", ply) == 409


async def test_threefold_repetition_is_a_draw() -> None:
    user = await _user()
    async with _host(user) as host:
        game_id = host.table.game_id
        ply = 0
        for human, engine in [("g1f3", "g8f6"), ("f3g1", "f6g8")] * 2:
            await _move(user, game_id, human, ply)
            await _answer(host, _search(host), engine)
            ply += 2
        out = await play.game_out(game_id)
        assert (out.result, out.reason) == ("1/2-1/2", "threefold repetition")


async def test_resigning() -> None:
    user = await _user()
    async with _host(user) as host:
        game_id = host.table.game_id
        assert (await _post(user, game_id, "resign")).status_code == 204
        out = await play.game_out(game_id)
        assert (out.result, out.reason) == ("0-1", "resignation")

        side: Side = "white"
        new_id = await play.new_game(user, game_id, side)
        assert host.table.game_id == new_id
        # From the old page, once a newer game is going.
        resp = await _post(user, game_id, "new", {"human_side": "white"})
        assert resp.status_code == 409


async def test_stream_starts_with_a_snapshot_and_closes_with_the_game() -> None:
    user = await _user()
    async with _host(user) as host:
        game_id = host.table.game_id
        async with aclosing(play.event_stream(game_id)) as events:
            first = await anext(events)
            assert isinstance(first, PlayStateEvent)
            assert first.game.status == GameStatus.PLAYING
            await play.resign(user, game_id)
            [last] = [event async for event in events]
            assert isinstance(last, PlayStateEvent)
            assert last.game.status == GameStatus.ENDED


async def test_deleting_the_account_removes_its_human_games() -> None:
    user = await _user()
    host = await play.connect_host(user, "engine")
    await play.delete_owned(user)
    assert await HumanGame.find().count() == 0
    assert tables.hosts_of(user.id) == []
    assert isinstance(_sent(host)[-1], str)


def test_unknown_messages_are_skipped() -> None:
    assert protocol.parse_host('{"type": "from_the_future"}') is None
    assert protocol.parse_backend('{"type": "from_the_future"}') is None
    assert protocol.parse_backend('{"type": "stop", "extra": 1}') == protocol.Stop()
