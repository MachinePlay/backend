from datetime import datetime
from uuid import UUID

from machineplay.schemas import GameStatus, SearchInfo, UciLine
from pydantic import BaseModel, ConfigDict, Field

from app.books import service as books
from app.config import settings
from app.ratings.models import Rating, RatingChange


class StartGameRequest(BaseModel):
    white_engine_id: UUID
    black_engine_id: UUID
    runner_id: UUID
    # Specific uploaded versions to play; defaults to each engine's latest.
    white_version_id: UUID | None = None
    black_version_id: UUID | None = None
    # "base+inc" in seconds (e.g. "30+0.3").
    tc: str = Field(default_factory=lambda: settings.tc)
    # Book slug; "none" plays from the initial position.
    book: str = books.DEFAULT_SLUG


class StartGameResponse(BaseModel):
    id: UUID
    white: UUID
    black: UUID


class Score(BaseModel):
    """An eval in White's frame: exactly one of `cp` and `mate` is set."""

    cp: int | None = None
    mate: int | None = None


class GameOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    white_id: UUID
    black_id: UUID
    white_name: str
    black_name: str
    white_version_name: str
    black_version_name: str
    white_version_id: UUID
    black_version_id: UUID
    status: GameStatus
    result: str | None
    reason: str | None = None
    moves: list[str]
    fen: str
    pgn: str | None
    white_clock: float
    black_clock: float
    tc: str
    creator_id: UUID
    runner_id: UUID | None = None
    tournament_id: UUID | None = None
    tournament_name: str | None = None
    tournament_seq: int | None = None
    rated: bool = False
    white_rating: RatingChange | None = None
    black_rating: RatingChange | None = None
    # `book_plies`: how many leading `moves` came from the book.
    book: str | None = None
    book_plies: int = 0
    # The latest scored search, for list views without `evals`.
    score: Score | None = None
    created_at: datetime
    ended_at: datetime | None


class GameDetailOut(GameOut):
    """GameOut plus the per-ply analysis, too big for list responses."""

    # Parallel to `moves`.
    evals: list[SearchInfo | None] = []
    # Empty while the game is live; the SSE stream carries the transcript.
    uci_tail: list[UciLine] = []
    runner_name: str | None = None
    runner_owner_id: UUID | None = None
    # Each version's rating now, in the game's category.
    white_current: Rating | None = None
    black_current: Rating | None = None
