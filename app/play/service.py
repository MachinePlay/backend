import logging
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import chess
from machineplay import play_protocol as protocol
from machineplay.schemas import SearchInfo

from app.documents import ref_field, unique_or_conflict, utcnow
from app.exceptions import (
    ConflictError,
    ForbiddenError,
    InvalidError,
    NotFoundError,
)
from app.games.models import GameStatus
from app.play import tables
from app.play.models import HumanGame, Side
from app.play.schemas import HumanGameOut, PlayEvent, PlayStateEvent
from app.play.tables import Host, Table
from app.streaming.schemas import EngineInfoEvent, UciLogEvent
from app.users.models import User

logger = logging.getLogger(__name__)

# The engine gets the same clock every move, as the human has none. Divisors
# vary, but about a twentieth of the clock plus most of the increment comes to
# THINK_SECONDS.
THINK_SECONDS = 2.0
CLOCK = 12 * THINK_SECONDS
INCREMENT = 0.5 * THINK_SECONDS

ERROR_LIMIT = 4000


async def get_game(game_id: UUID) -> HumanGame:
    game = await HumanGame.get(game_id)
    if game is None:
        raise NotFoundError("game not found")
    return game


def _out(game: HumanGame, table: Table) -> HumanGameOut:
    out = HumanGameOut.model_validate(game)
    out.online = table.host is not None
    out.thinking = table.search is not None
    out.error = table.error
    return out


async def game_out(game_id: UUID) -> HumanGameOut:
    return _out(await get_game(game_id), tables.get_table(game_id))


def _publish(game: HumanGame, table: Table) -> None:
    table.broadcast(PlayStateEvent(game=_out(game, table)))


async def event_stream(game_id: UUID) -> AsyncGenerator[PlayEvent]:
    """Snapshot, then live events until the game ends."""
    table = tables.get_table(game_id)
    q = table.subscribe()
    try:
        yield PlayStateEvent(game=await game_out(game_id))
        if table.uci_lines:
            yield UciLogEvent(lines=list(table.uci_lines))
        if table.info is not None:
            yield table.info
        while True:
            event = await q.get()
            yield event
            if isinstance(event, PlayStateEvent) and event.game.status != "playing":
                return
    finally:
        table.unsubscribe(q)


def _ending(board: chess.Board) -> tuple[str, str] | None:
    """Result and reason, with the claimable draws taken automatically."""
    if (outcome := board.outcome()) is not None:
        reason = outcome.termination.name.lower().replace("_", " ")
        return outcome.result(), reason
    if board.is_repetition(3):
        return "1/2-1/2", "threefold repetition"
    if board.is_fifty_moves():
        return "1/2-1/2", "fifty-move rule"
    return None


def _end(game: HumanGame, result: str, reason: str) -> None:
    game.status = GameStatus.ENDED
    game.result = result
    game.reason = reason
    game.ended_at = utcnow()


def _push(
    game: HumanGame, board: chess.Board, move: chess.Move, info: SearchInfo | None
) -> None:
    game.moves.append(board.san(move))
    game.evals.append(info)
    board.push(move)
    if (ending := _ending(board)) is not None:
        _end(game, *ending)


def _request_search(game: HumanGame, table: Table, restart: bool = False) -> None:
    """Ask the host for a move, if one is online and the engine is to move."""
    if (
        table.host is None
        or game.status != GameStatus.PLAYING
        or game.to_move != game.engine_side
    ):
        return
    table.start_search(
        protocol.Search(
            search_id=uuid4(),
            game_id=game.id,
            moves=[move.uci() for move in game.board().move_stack],
            clock=CLOCK,
            increment=INCREMENT,
            restart=restart,
        )
    )


def _require_owner(user: User, game: HumanGame) -> None:
    if game.owner_id != user.id:
        raise ForbiddenError("only the owner of this game can do that")


@asynccontextmanager
async def _turn(user: User, game_id: UUID) -> AsyncIterator[tuple[HumanGame, Table]]:
    """Around one change by the owner to a game in progress."""
    table = tables.get_table(game_id)
    async with table.lock:
        game = await get_game(game_id)
        _require_owner(user, game)
        if game.status != GameStatus.PLAYING:
            raise ConflictError("the game is over")
        yield game, table
        await game.save()
        _publish(game, table)


async def play_move(user: User, game_id: UUID, uci: str, ply: int) -> None:
    async with _turn(user, game_id) as (game, table):
        if ply != len(game.moves):
            raise ConflictError("the game has moved on")
        if game.to_move != game.human_side:
            raise ConflictError("it is the engine's turn")
        board = game.board()
        try:
            move = board.parse_uci(uci)
        except ValueError as exc:
            raise InvalidError(f"illegal move {uci!r}") from exc
        if not move:
            raise InvalidError("a null move is not a move")
        _push(game, board, move, None)
        _request_search(game, table)


async def take_back(user: User, game_id: UUID) -> None:
    """Undo the human's last move, and the engine's answer if there is one."""
    async with _turn(user, game_id) as (game, table):
        undone = 2 if game.to_move == game.human_side else 1
        if len(game.moves) < undone:
            raise ConflictError("there is no move to take back")
        table.cancel_search()
        del game.moves[-undone:], game.evals[-undone:]


async def retry(user: User, game_id: UUID) -> None:
    """Restart the engine and have it search its last position again."""
    async with _turn(user, game_id) as (game, table):
        if table.host is None:
            raise ConflictError("the engine is not connected")
        if game.to_move == game.human_side:
            if not game.moves:
                raise ConflictError("the engine has not moved yet")
            del game.moves[-1:], game.evals[-1:]
        _request_search(game, table, restart=True)


async def resign(user: User, game_id: UUID) -> None:
    async with _turn(user, game_id) as (game, table):
        table.cancel_search()
        _end(game, "0-1" if game.human_side == "white" else "1-0", "resignation")


async def _insert(user: User, engine_name: str, human_side: Side) -> HumanGame:
    game = HumanGame(
        owner=user,
        owner_login=user.login,
        engine_name=engine_name,
        human_side=human_side,
    )
    with unique_or_conflict("a newer game against this engine is in progress"):
        await game.insert()
    return game


async def new_game(user: User, game_id: UUID, human_side: Side) -> UUID:
    """Start over against the same engine, abandoning this game if unfinished."""
    old_table = tables.get_table(game_id)
    async with old_table.lock:
        old = await get_game(game_id)
        _require_owner(user, old)
        if old.status == GameStatus.PLAYING:
            old.status = GameStatus.ABORTED
            old.result = "*"
            old.reason = "abandoned"
            old.ended_at = utcnow()
            old_table.cancel_search()
            await old.save()
        game = await _insert(user, old.engine_name, human_side)
        table = tables.get_table(game.id)
        host = tables.find_host((user.id, old.engine_name))
        if host is not None:
            host.move_to(table)
        _publish(old, old_table)
    async with table.lock:
        _request_search(game, table)
    return game.id


async def connect_host(user: User, engine_name: str) -> Host:
    """Seat a host at the owner's unfinished game, or at a new one."""
    game = await HumanGame.find_one(
        ref_field(HumanGame.owner) == user.id,
        HumanGame.engine_name == engine_name,
        HumanGame.status == GameStatus.PLAYING,
    )
    if game is None:
        game = await _insert(user, engine_name, "white")
    table = tables.get_table(game.id)
    async with table.lock:
        game = await get_game(game.id)
        host = tables.seat((user.id, engine_name), table)
        host.outbox.send(
            protocol.Welcome(game_id=game.id, open_page=not table.subscribers)
        )
        _request_search(game, table)
        _publish(game, table)
    return host


async def disconnect_host(host: Host) -> None:
    if not tables.remove(host, "disconnected"):
        return
    game = await HumanGame.get(host.table.game_id)
    if game is not None:
        _publish(game, host.table)


async def on_message(host: Host, message: protocol.HostMessage) -> None:
    table = host.table
    match message:
        case protocol.UciLog(lines=lines):
            table.broadcast(UciLogEvent(lines=lines))
        case protocol.Info(search_id=search_id, info=info):
            if table.search is not None and table.search.search_id == search_id:
                ply = len(table.search.moves)
                table.broadcast(
                    EngineInfoEvent(
                        side="white" if ply % 2 == 0 else "black", ply=ply, info=info
                    )
                )
        case protocol.BestMove(search_id=search_id, move=uci, info=info):
            await _on_answer(table, search_id, uci, info, None)
        case protocol.Failed(search_id=search_id, reason=reason):
            await _on_answer(table, search_id, None, None, reason[:ERROR_LIMIT])
        case protocol.Hello():
            logger.warning("unexpected duplicate hello from play host %s", host.key)


async def _on_answer(
    table: Table,
    search_id: UUID,
    uci: str | None,
    info: SearchInfo | None,
    error: str | None,
) -> None:
    async with table.lock:
        # A search taken back, retried or abandoned meanwhile.
        if table.search is None or table.search.search_id != search_id:
            return
        game = await get_game(table.game_id)
        table.end_search(error)
        if uci is not None:
            board = game.board()
            try:
                move = board.parse_uci(uci)
            except ValueError:
                table.end_search(f"illegal move {uci!r}")
            else:
                _push(game, board, move, info)
                await game.save()
        _publish(game, table)


async def delete_owned(user: User) -> None:
    for host in tables.hosts_of(user.id):
        tables.remove(host, "the account was deleted")
    await HumanGame.find(ref_field(HumanGame.owner) == user.id).delete()
