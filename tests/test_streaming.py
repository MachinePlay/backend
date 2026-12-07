from uuid import uuid4

from machineplay.schemas import UciLine

from app.engines.models import Engine
from app.games.models import AbortReason, Game, GameStatus
from app.streaming import sse
from app.streaming.schemas import (
    GameEndEvent,
    GameStreamEvent,
    SnapshotEvent,
    UciLogEvent,
)
from app.streaming.streams import Broadcast, game_registry
from app.users.models import User
from tests import factories


async def _game(**fields: object) -> Game:
    owner = await User(github_id=1, login="alice").insert()
    engine = await Engine(name="e", owner=owner, owner_login="alice").insert()
    return await factories.game(engine, **fields).insert()


async def _stream(game: Game) -> list[GameStreamEvent]:
    return [event async for event in sse.game_event_stream(game.id)]


async def test_a_finished_game_streams_its_snapshot_and_its_real_end() -> None:
    tail = [UciLine(side="white", sent=True, text="go", ply=1)]
    game = await _game(
        status=GameStatus.ABORTED,
        moves=["e4"],
        result="*",
        reason="cancelled",
        abort_reason=AbortReason.CANCELLED,
        uci_tail=tail,
    )

    snapshot, log, end = await _stream(game)

    assert isinstance(snapshot, SnapshotEvent) and snapshot.moves == ["e4"]
    assert log == UciLogEvent(lines=tail)
    assert end == GameEndEvent(
        result="*", status=GameStatus.ABORTED, reason="cancelled"
    )


async def test_a_pending_game_streams_only_its_snapshot() -> None:
    game = await _game()

    [snapshot] = await _stream(game)

    assert isinstance(snapshot, SnapshotEvent)
    assert snapshot.status == GameStatus.PENDING


async def test_a_live_game_streams_from_its_snapshot_until_its_end() -> None:
    game = await _game(status=GameStatus.PLAYING)
    live = game_registry.register_game(game.id, uuid4())
    try:
        stream = sse.game_event_stream(game.id)
        snapshot = await anext(stream)
        assert isinstance(snapshot, SnapshotEvent)
        end = GameEndEvent(result="1-0", reason="checkmate")
        live.broadcast(end)
        assert [event async for event in stream] == [end]
    finally:
        game_registry.unregister(game.id)


async def test_a_slow_subscriber_is_closed_not_skipped() -> None:
    bus = Broadcast[int](label="test", maxsize=2)
    slow = bus.subscribe()
    for item in range(3):
        bus._publish(item)

    assert slow not in bus.subscribers
    assert [item async for item in bus.events(slow)] == []

    fast = bus.subscribe()
    bus._publish(4)
    assert fast.get_nowait() == 4
