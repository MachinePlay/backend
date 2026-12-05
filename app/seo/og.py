"""Link-preview images: Twitter and Discord reject SVG, so boards are PNGs."""

from uuid import UUID

import chess
import chess.svg
import resvg_py
from machineplay.schemas import GameStatus

from app.exceptions import NotFoundError
from app.games.models import Game

SIZE = 600
# The site's board (frontend README).
COLORS = {
    "square light": "#e4ceac",
    "square dark": "#ac845f",
    "square light lastmove": "#d6cb83",
    "square dark lastmove": "#ab9a52",
}


def board_png(moves: list[str]) -> bytes:
    board = chess.Board()
    for san in moves:
        try:
            board.push_san(san)
        except ValueError:
            break
    svg = chess.svg.board(
        board,
        lastmove=board.peek() if board.move_stack else None,
        size=SIZE,
        coordinates=False,
        colors=COLORS,
    )
    return resvg_py.svg_to_bytes(svg_string=svg, skip_system_fonts=True)


async def game_board(game_id: UUID, ply: int | None) -> tuple[list[str], bool]:
    """The moves to draw, and whether that position can never change."""
    game = await Game.get(game_id)
    if game is None:
        raise NotFoundError("game not found")
    over = game.status in (GameStatus.ENDED, GameStatus.ABORTED)
    if ply is None or ply > len(game.moves):
        return game.moves, over
    return game.moves[:ply], True
