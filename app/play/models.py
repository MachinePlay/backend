from datetime import datetime
from typing import ClassVar, Literal
from uuid import UUID

import chess
from beanie import Link
from machineplay.schemas import SearchInfo
from pydantic import Field
from pymongo import ASCENDING, IndexModel

from app.documents import UUIDDocument, ref_id, utcnow
from app.games.models import GameStatus
from app.users.models import User

type Side = Literal["white", "black"]


class HumanGame(UUIDDocument):
    """A person against their own engine. Apart from Game, so ratings,
    standings and engine stats never see it."""

    owner: Link[User]
    owner_login: str
    # What the host calls the engine; the owner's game under this name is the
    # one it resumes.
    engine_name: str
    human_side: Side
    status: GameStatus = GameStatus.PLAYING
    result: str | None = None
    reason: str | None = None
    # SAN.
    moves: list[str] = Field(default_factory=list)
    # Parallel to `moves`; None for the human's.
    evals: list[SearchInfo | None] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)
    ended_at: datetime | None = None

    class Settings:
        indexes: ClassVar[list[str | IndexModel]] = [
            IndexModel(
                [("owner.$id", ASCENDING), ("engine_name", ASCENDING)],
                name="one_playing_game",
                unique=True,
                partialFilterExpression={"status": GameStatus.PLAYING.value},
            ),
        ]

    @property
    def owner_id(self) -> UUID:
        return ref_id(self.owner)

    @property
    def engine_side(self) -> Side:
        return "black" if self.human_side == "white" else "white"

    @property
    def to_move(self) -> Side:
        return "white" if len(self.moves) % 2 == 0 else "black"

    def board(self) -> chess.Board:
        board = chess.Board()
        for san in self.moves:
            board.push_san(san)
        return board
