from uuid import UUID, uuid4

from machineplay import schemas

from app.engines.models import Engine
from app.games.lifecycle import persist_event
from app.games.models import Game, Score
from app.users.models import User
from tests import factories


async def _make_game() -> Game:
    user = await User(github_id=1, login="p").insert()
    engine = await Engine(name="e", owner=user, owner_login="p").insert()
    return await factories.game(engine).insert()


def _move(
    game_id: UUID,
    ply: int,
    san: str = "e4",
    analysis: schemas.SearchInfo | None = None,
    **fields: float,
) -> schemas.Move:
    return schemas.Move(
        game_id=game_id,
        ply=ply,
        uci="e2e4",
        san=san,
        fen=f"fen-after-{san}",
        white_clock=fields.get("white_clock", 30.0),
        black_clock=fields.get("black_clock", 30.0),
        analysis=analysis,
    )


async def test_move_pushes_san_atomically() -> None:
    g = await _make_game()

    await persist_event(g.id, _move(g.id, 0, "e4", white_clock=29.5))
    await persist_event(g.id, _move(g.id, 1, "e5", white_clock=29.5, black_clock=29.4))

    refreshed = await Game.get(g.id)
    assert refreshed is not None
    assert refreshed.moves == ["e4", "e5"]
    assert refreshed.fen == "fen-after-e5"
    assert refreshed.white_clock == 29.5
    assert refreshed.black_clock == 29.4


async def test_move_keeps_evals_aligned_with_moves() -> None:
    """`evals[i]` describes `moves[i]`, including when an engine reported
    nothing scoreable for its move."""
    g = await _make_game()

    await persist_event(
        g.id,
        _move(
            g.id,
            0,
            "e4",
            schemas.SearchInfo(depth=8, score_cp=31, pv=["e2e4", "e7e5"]),
        ),
    )
    await persist_event(g.id, _move(g.id, 1, "e5"))

    refreshed = await Game.get(g.id)
    assert refreshed is not None
    assert refreshed.moves == ["e4", "e5"]
    assert len(refreshed.evals) == 2
    assert refreshed.evals[0] is not None
    assert refreshed.evals[0].depth == 8
    assert refreshed.evals[0].score_cp == 31
    assert refreshed.evals[1] is None


async def _score(game: Game) -> Score | None:
    refreshed = await Game.get(game.id)
    assert refreshed is not None
    return refreshed.score


async def test_move_stores_the_score_in_whites_frame() -> None:
    g = await _make_game()

    async def move(ply: int, analysis: schemas.SearchInfo | None) -> None:
        await persist_event(g.id, _move(g.id, ply, analysis=analysis))

    await move(0, schemas.SearchInfo(score_cp=30))
    assert await _score(g) == Score(cp=30)
    await move(1, schemas.SearchInfo(score_cp=50))
    assert await _score(g) == Score(cp=-50)
    # Neither a missing search nor an unscored one replaces it.
    await move(2, None)
    await move(3, schemas.SearchInfo(depth=3))
    assert await _score(g) == Score(cp=-50)
    await move(4, schemas.SearchInfo(score_mate=-2))
    assert await _score(g) == Score(mate=-2)


async def test_snapshot_recomputes_the_score() -> None:
    g = await _make_game()

    def snapshot(*evals: schemas.SearchInfo | None) -> schemas.Snapshot:
        return schemas.Snapshot(
            game_id=g.id,
            fen="fen",
            san=["e4"] * len(evals),
            evals=list(evals),
            white_clock=30.0,
            black_clock=30.0,
        )

    await persist_event(
        g.id,
        snapshot(
            schemas.SearchInfo(score_cp=30), schemas.SearchInfo(score_mate=3), None
        ),
    )
    assert await _score(g) == Score(mate=-3)
    # A snapshot replaces everything.
    await persist_event(g.id, snapshot(None, None))
    assert await _score(g) is None


async def test_a_move_applies_only_on_top_of_the_ply_before_it() -> None:
    g = await _make_game()

    assert await persist_event(g.id, _move(g.id, 0, "e4"))
    # A gap: plies 1–3 were played while the backend was away.
    assert not await persist_event(g.id, _move(g.id, 4, "Nf3"))
    # A repeat.
    assert not await persist_event(g.id, _move(g.id, 0, "e4"))
    assert not await persist_event(uuid4(), _move(g.id, 0))

    refreshed = await Game.get(g.id)
    assert refreshed is not None and refreshed.moves == ["e4"]
