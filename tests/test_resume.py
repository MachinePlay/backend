"""STREAMING.md, P1, P2 and draining: a game outlives its socket, a runner and the
backend reconcile on every connect, and a draining runner gets no new games."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from machineplay import schemas
from machineplay.schemas import PROTOCOL, REFUSED, HardwareInfo

from app import signals
from app.auth.tokens import mint_token
from app.documents import utcnow
from app.engines.models import Engine, EngineVersion
from app.exceptions import RunnerUnavailableError
from app.games import live, service as games
from app.games.models import AbortReason, Game, GameStatus
from app.runners import connections, reaper, service as runners, session
from app.runners.models import Runner
from app.streaming import sse, streams
from app.streaming.schemas import GameEndEvent, MoveEvent, SnapshotEvent
from app.users.models import User
from tests import factories
from tests.fakes import FakeWS

_HW = HardwareInfo(
    cpu_model="cpu", cpu_physical_cores=1, cpu_logical_cores=1, ram_total_bytes=1
)


async def _until(check: Callable[[], Awaitable[bool] | bool]) -> None:
    async with asyncio.timeout(5):
        while True:
            result = check()
            if await result if isinstance(result, Awaitable) else result:
                return
            await asyncio.sleep(0.01)


class FakeRunner:
    """Drives `runner_session`s for one runner id, as a runner process would."""

    def __init__(self, user: User, token: str) -> None:
        self.id = uuid4()
        self.user = user
        self.token = token
        self.ws: FakeWS | None = None
        self.task: asyncio.Task[None] | None = None

    async def connect(
        self,
        games: list[UUID],
        protocol: str = PROTOCOL,
        max_games: int = 1,
        draining: bool = False,
        engine_memory_mb: int | None = None,
    ) -> FakeWS:
        """Once its session has reconciled and started its dispatch worker."""
        previous = connections.find_online(self.id)
        hello = schemas.Hello(
            protocol=protocol,
            version="0.5.0",
            runner_id=self.id,
            name="box",
            max_games=max_games,
            hardware=_HW,
            games=games,
            draining=draining,
            engine_memory_mb=engine_memory_mb,
        )
        self.ws = ws = FakeWS(
            [hello.model_dump_json()], f"Bearer {self.token}", hold=True
        )
        self.task = asyncio.create_task(session.runner_session(ws))  # type: ignore[arg-type]

        def reconciled() -> bool:
            conn = connections.find_online(self.id)
            return (
                conn is not None
                and conn is not previous
                and self.id in signals._workers
            )

        await _until(reconciled)
        await signals.drain()
        return ws

    def send(self, message: schemas.RunnerMessage) -> None:
        assert self.ws is not None
        self.ws.push(message.model_dump_json())

    async def drop(self) -> None:
        assert self.ws is not None and self.task is not None
        self.ws.drop()
        await self.task

    def received(self) -> list[schemas.BackendMessage]:
        assert self.ws is not None
        return [m for text in self.ws.sent if (m := schemas.parse_backend(text))]

    @property
    def conn(self) -> connections.RunnerConnection:
        conn = connections.find_online(self.id)
        assert conn is not None
        return conn


@pytest.fixture
async def runner() -> AsyncIterator[FakeRunner]:
    user = await User(github_id=1, login="ada").insert()
    fake = FakeRunner(user, await mint_token(user))
    try:
        yield fake
    finally:
        if fake.task is not None and not fake.task.done():
            await fake.drop()
        streams.game_registry.registry.clear()


async def _playing(fake: FakeRunner, moves: list[str] | None = None) -> Game:
    """A game the runner was playing when the backend last saw it."""
    engine = await Engine(name="e", owner=fake.user, owner_login="ada").insert()
    return await factories.game(
        engine,
        runner=Runner.link_from_id(fake.id),
        status=GameStatus.PLAYING,
        moves=moves or [],
    ).insert()


def _move(game_id: UUID, ply: int, san: str) -> schemas.Move:
    return schemas.Move(
        game_id=game_id,
        ply=ply,
        uci="a2a3",
        san=san,
        fen=f"after {san}",
        white_clock=10.0,
        black_clock=10.0,
    )


def _snapshot(game_id: UUID, san: list[str]) -> schemas.Snapshot:
    return schemas.Snapshot(
        game_id=game_id,
        fen="fen",
        san=san,
        evals=[None] * len(san),
        white_clock=10.0,
        black_clock=10.0,
    )


def _end(game_id: UUID) -> schemas.GameEnd:
    return schemas.GameEnd(game_id=game_id, result="1-0", pgn="1. e4 1-0")


async def _status(game_id: UUID) -> GameStatus:
    doc = await Game.get(game_id)
    assert doc is not None
    return doc.status


async def test_a_backend_restart_loses_nothing(runner: FakeRunner) -> None:
    game = await _playing(runner, ["e4"])
    # What startup does: the game goes back on a bus, nothing is aborted.
    await live.restore()
    viewer = sse.game_event_stream(game.id)
    first = await anext(viewer)
    assert isinstance(first, SnapshotEvent) and first.ply == 1

    # The runner played on meanwhile, and resumes.
    await runner.connect([game.id])
    assert runner.conn.is_playing(game.id)
    runner.send(_snapshot(game.id, ["e4", "e5", "Nf3"]))
    runner.send(_move(game.id, 3, "Nc6"))
    runner.send(_end(game.id))
    await _until(lambda: _is(game.id, GameStatus.ENDED))

    doc = await Game.get(game.id)
    assert doc is not None and doc.moves == ["e4", "e5", "Nf3", "Nc6"]
    resumed = await anext(viewer)
    assert isinstance(resumed, SnapshotEvent) and resumed.ply == 3
    move = await anext(viewer)
    assert isinstance(move, MoveEvent) and move.ply == 3
    assert isinstance(await anext(viewer), GameEndEvent)
    assert schemas.GameEndAck(game_id=game.id) in runner.received()


async def _is(game_id: UUID, status: GameStatus) -> bool:
    return await _status(game_id) == status


async def test_a_result_reported_while_away_is_kept_and_acked_once_stored(
    runner: FakeRunner,
) -> None:
    game = await _playing(runner)
    await runner.connect([game.id])
    await runner.drop()
    assert await _status(game.id) == GameStatus.PLAYING

    # It finished during the drop: the runner lists it, then reports it.
    await runner.connect([game.id])
    runner.send(_end(game.id))
    await _until(lambda: _is(game.id, GameStatus.ENDED))
    await _until(lambda: schemas.GameEndAck(game_id=game.id) in runner.received())
    assert runner.conn.active_games == 0

    # The ack was lost: the runner sends it again, which changes nothing.
    await runner.drop()
    await runner.connect([game.id])
    assert runner.received() == [schemas.StopGame(game_id=game.id)]
    assert runner.conn.is_full()
    runner.send(_end(game.id))
    await _until(lambda: schemas.GameEndAck(game_id=game.id) in runner.received())
    assert runner.conn.active_games == 0
    doc = await Game.get(game.id)
    assert doc is not None and (doc.status, doc.result) == (GameStatus.ENDED, "1-0")


async def test_a_game_cancelled_while_its_runner_is_away_is_stopped_on_return(
    runner: FakeRunner,
) -> None:
    game = await _playing(runner)
    await live.restore()
    await games.cancel_game(runner.user, game.id)
    doc = await Game.get(game.id)
    assert doc is not None and doc.abort_reason == AbortReason.CANCELLED

    await runner.connect([game.id])
    assert runner.received() == [schemas.StopGame(game_id=game.id)]
    # Its containers hold the slot until the runner reports them gone.
    assert runner.conn.is_full()
    runner.send(schemas.GameAbort(game_id=game.id, code=schemas.AbortCode.STOPPED))
    await _until(lambda: runner.conn.active_games == 0)
    doc = await Game.get(game.id)
    assert doc is not None and doc.abort_reason == AbortReason.CANCELLED


async def test_a_new_connection_replaces_one_not_yet_noticed_dead(
    runner: FakeRunner,
) -> None:
    game = await _playing(runner)
    await runner.connect([game.id])
    stale, stale_task = runner.ws, runner.task
    assert stale is not None and stale_task is not None

    await runner.connect([game.id])

    assert stale_task.done()
    assert stale.closed == (REFUSED, connections.REPLACED)
    assert runner.conn.is_playing(game.id)
    assert await _status(game.id) == GameStatus.PLAYING


async def test_a_runner_back_without_its_game_aborts_it(runner: FakeRunner) -> None:
    """Both restarted at once: the game is gone with the runner's process."""
    game = await _playing(runner, ["e4"])
    await live.restore()

    await runner.connect([])

    doc = await Game.get(game.id)
    assert doc is not None
    assert (doc.status, doc.abort_reason) == (
        GameStatus.ABORTED,
        AbortReason.RUNNER_RESTARTED,
    )
    assert game.id not in streams.game_registry.registry
    assert runner.received() == []


async def test_a_runner_before_1_1_gets_no_acks(runner: FakeRunner) -> None:
    await runner.connect([], protocol="1.0", max_games=0)
    unknown = uuid4()
    runner.send(_end(unknown))
    runner.send(schemas.Telemetry(cpu_percent=1, ram_used_bytes=1, ram_percent=1))
    await _until(lambda: runner.conn.latest_telemetry is not None)
    assert runner.received() == []


async def test_a_resumed_game_joins_the_home_feed(runner: FakeRunner) -> None:
    game = await _playing(runner)
    await live.restore()
    feed = streams.live_stream
    feed.tracked.clear()
    events = feed.subscribe()
    try:
        await runner.connect([game.id])
        runner.send(_snapshot(game.id, ["e4"]))
        game_id, event = await asyncio.wait_for(events.get(), 5)
        assert game_id == game.id and isinstance(event, SnapshotEvent)
        assert feed.tracked == {game.id}
    finally:
        feed.unsubscribe(events)
        feed.tracked.clear()


async def test_the_reaper_aborts_the_games_of_a_runner_gone_too_long(
    runner: FakeRunner,
) -> None:
    gone = await _playing(runner)
    await Runner(
        id=runner.id,
        owner=runner.user,
        owner_login="ada",
        name="box",
        last_seen_at=utcnow() - reaper.RUNNER_GRACE - timedelta(minutes=1),
    ).insert()
    await live.restore()

    # Not while the backend itself has been up for less than the grace.
    await reaper.reap(started_at=utcnow())
    assert await _status(gone.id) == GameStatus.PLAYING

    await reaper.reap(started_at=utcnow() - 2 * reaper.RUNNER_GRACE)
    doc = await Game.get(gone.id)
    assert doc is not None
    assert (doc.status, doc.abort_reason) == (
        GameStatus.ABORTED,
        AbortReason.RUNNER_DISCONNECTED,
    )
    assert gone.id not in streams.game_registry.registry


async def test_the_reaper_spares_an_online_runner(runner: FakeRunner) -> None:
    game = await _playing(runner)
    await runner.connect([game.id])
    await Runner.find_one(Runner.id == runner.id).update(
        {"$set": {"last_seen_at": utcnow() - 2 * reaper.RUNNER_GRACE}}
    )
    await reaper.reap(started_at=utcnow() - 2 * reaper.RUNNER_GRACE)
    assert await _status(game.id) == GameStatus.PLAYING


async def _queued(fake: FakeRunner) -> Game:
    engine = await Engine(name="q", owner=fake.user, owner_login="ada").insert()
    version = await EngineVersion(
        engine=engine,
        version="v1",
        image_repository="ada/q",
        image_digest="sha256:a",
        options=[],
    ).insert()
    return await factories.game(
        engine,
        runner=Runner.link_from_id(fake.id),
        white_version=version,
        black_version=version,
    ).insert()


async def test_a_draining_runner_plays_out_its_games_and_gets_no_new_ones(
    runner: FakeRunner,
) -> None:
    game = await _playing(runner)
    await runner.connect([game.id], max_games=2)
    runner.send(schemas.Draining())
    await _until(lambda: runner.conn.draining)
    [listed] = await runners.list_runners()
    assert listed.draining and connections.live_snapshot()[0].draining
    with pytest.raises(RunnerUnavailableError):
        connections.get_available(runner.id)

    queued = await _queued(runner)
    signals.runner_due(runner.id)
    await signals.drain()
    assert await _status(queued.id) == GameStatus.PENDING

    runner.send(_end(game.id))
    await _until(lambda: _is(game.id, GameStatus.ENDED))
    await signals.drain()
    assert await _status(queued.id) == GameStatus.PENDING
    assert not any(isinstance(m, schemas.StartGame) for m in runner.received())


async def test_a_runner_draining_when_it_connects_gets_no_games(
    runner: FakeRunner,
) -> None:
    queued = await _queued(runner)
    await runner.connect([], draining=True)
    assert runner.conn.draining
    assert await _status(queued.id) == GameStatus.PENDING
    assert runner.received() == []

    # Its next process takes them.
    await runner.drop()
    await runner.connect([])
    await _until(lambda: _is(queued.id, GameStatus.PLAYING))


async def test_a_resumed_game_holds_its_engine_memory(runner: FakeRunner) -> None:
    game = await _playing(runner)
    queued = await _queued(runner)
    # A free slot, but the resumed game's 128 MiB leaves too little beside it.
    await runner.connect([game.id], max_games=2, engine_memory_mb=200)
    assert await _status(queued.id) == GameStatus.PENDING

    runner.send(_end(game.id))
    await _until(lambda: _is(queued.id, GameStatus.PLAYING))
