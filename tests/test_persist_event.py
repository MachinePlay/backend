from uuid import uuid4

import pytest
from machineplay import schemas
from machineplay.schemas import GameStatus

from app.engines.models import Engine
from app.games.models import Game, Score
from app.streaming.lifecycle import persist_event
from app.users.models import User
from tests import factories


async def _make_game() -> Game:
    user = await User(github_id=1, login="p").insert()
    engine = await Engine(name="e", owner=user, owner_login="p").insert()
    return await factories.game(engine).insert()


async def test_move_event_pushes_san_atomically() -> None:
    g = await _make_game()

    await persist_event(
        g.id,
        schemas.MoveEvent(
            uci="e2e4",
            san="e4",
            from_square="e2",
            to_square="e4",
            fen="fen-after-e4",
            ply=1,
            white_clock=29.5,
            black_clock=30.0,
        ),
    )
    await persist_event(
        g.id,
        schemas.MoveEvent(
            uci="e7e5",
            san="e5",
            from_square="e7",
            to_square="e5",
            fen="fen-after-e5",
            ply=2,
            white_clock=29.5,
            black_clock=29.4,
        ),
    )

    refreshed = await Game.get(g.id)
    assert refreshed is not None
    assert refreshed.moves == ["e4", "e5"]
    assert refreshed.fen == "fen-after-e5"
    assert refreshed.white_clock == 29.5
    assert refreshed.black_clock == 29.4


async def test_move_event_keeps_evals_aligned_with_moves() -> None:
    """`evals[i]` describes `moves[i]`, including when an engine reported
    nothing scoreable for its move."""
    g = await _make_game()

    await persist_event(
        g.id,
        schemas.MoveEvent(
            uci="e2e4",
            san="e4",
            from_square="e2",
            to_square="e4",
            fen="fen-after-e4",
            ply=1,
            white_clock=30.0,
            black_clock=30.0,
            analysis=schemas.SearchInfo(depth=8, score_cp=31, pv=["e2e4", "e7e5"]),
        ),
    )
    await persist_event(
        g.id,
        schemas.MoveEvent(
            uci="e7e5",
            san="e5",
            from_square="e7",
            to_square="e5",
            fen="fen-after-e5",
            ply=2,
            white_clock=30.0,
            black_clock=30.0,
        ),
    )

    refreshed = await Game.get(g.id)
    assert refreshed is not None
    assert refreshed.moves == ["e4", "e5"]
    assert len(refreshed.evals) == 2
    assert refreshed.evals[0] is not None
    assert refreshed.evals[0].depth == 8
    assert refreshed.evals[0].score_cp == 31
    assert refreshed.evals[1] is None


async def _move(game: Game, ply: int, analysis: schemas.SearchInfo | None) -> None:
    await persist_event(
        game.id,
        schemas.MoveEvent(
            uci="e2e4",
            san="e4",
            from_square="e2",
            to_square="e4",
            fen="fen",
            ply=ply,
            white_clock=30.0,
            black_clock=30.0,
            analysis=analysis,
        ),
    )


async def _score(game: Game) -> Score | None:
    refreshed = await Game.get(game.id)
    assert refreshed is not None
    return refreshed.score


async def test_move_event_stores_the_score_in_whites_frame() -> None:
    g = await _make_game()

    await _move(g, 1, schemas.SearchInfo(score_cp=30))
    assert await _score(g) == Score(cp=30)
    await _move(g, 2, schemas.SearchInfo(score_cp=50))
    assert await _score(g) == Score(cp=-50)
    # Neither a missing search nor an unscored one replaces it.
    await _move(g, 3, None)
    await _move(g, 4, schemas.SearchInfo(depth=3))
    assert await _score(g) == Score(cp=-50)
    await _move(g, 5, schemas.SearchInfo(score_mate=-2))
    assert await _score(g) == Score(mate=-2)


async def test_fen_event_recomputes_the_score() -> None:
    g = await _make_game()

    def fen(*evals: schemas.SearchInfo | None) -> schemas.FenEvent:
        return schemas.FenEvent(
            fen="fen",
            ply=len(evals),
            white_name=None,
            black_name=None,
            moves=["e4"] * len(evals),
            evals=list(evals),
            white_clock=30.0,
            black_clock=30.0,
            result=None,
            status=GameStatus.PLAYING,
            game_id=g.id,
        )

    await persist_event(
        g.id,
        fen(schemas.SearchInfo(score_cp=30), schemas.SearchInfo(score_mate=3), None),
    )
    assert await _score(g) == Score(mate=-3)
    # A retried game starts over from its opening.
    await persist_event(g.id, fen(None, None))
    assert await _score(g) is None


async def test_live_only_events_are_not_persisted() -> None:
    """Search chatter never touches the doc — only the move that follows it."""
    g = await _make_game()

    await persist_event(
        g.id,
        schemas.EngineInfoEvent(
            side="white", ply=0, info=schemas.SearchInfo(depth=3, score_cp=10)
        ),
    )
    await persist_event(
        g.id,
        schemas.UciLogEvent(
            lines=[schemas.UciLine(side="white", sent=True, text="go", ply=0)]
        ),
    )

    refreshed = await Game.get(g.id)
    assert refreshed is not None
    assert refreshed.moves == []
    assert refreshed.evals == []
    assert refreshed.uci_tail == []


async def test_game_end_event_sets_status_and_pgn() -> None:
    g = await _make_game()

    await persist_event(
        g.id,
        schemas.GameEndEvent(result="1-0", pgn="1. e4 e5 1-0"),
    )

    refreshed = await Game.get(g.id)
    assert refreshed is not None
    assert refreshed.status == GameStatus.ENDED
    assert refreshed.result == "1-0"
    assert refreshed.pgn == "1. e4 e5 1-0"
    assert refreshed.ended_at is not None


async def test_aborted_game_end_event_sets_status_and_reason() -> None:
    g = await _make_game()

    await persist_event(
        g.id,
        schemas.GameEndEvent(
            result="*", status=GameStatus.ABORTED, reason="wallclock timeout"
        ),
    )

    refreshed = await Game.get(g.id)
    assert refreshed is not None
    assert refreshed.status == GameStatus.ABORTED
    assert refreshed.result == "*"
    assert refreshed.reason == "wallclock timeout"


async def test_unknown_game_id_is_a_noop(caplog: pytest.LogCaptureFixture) -> None:
    missing_id = uuid4()
    with caplog.at_level("WARNING"):
        await persist_event(
            missing_id,
            schemas.MoveEvent(
                uci="e2e4",
                san="e4",
                from_square="e2",
                to_square="e4",
                fen="x",
                ply=1,
                white_clock=0.0,
                black_clock=0.0,
            ),
        )
    assert any("unknown game_id" in r.message for r in caplog.records)
