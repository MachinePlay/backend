from datetime import datetime
from uuid import UUID

from machineplay.schemas import SearchInfo, UciLine, UciOption
from pydantic import BaseModel, ConfigDict, Field, computed_field

from app.books import service as books
from app.config import settings
from app.fields import (
    DEFAULT_ENGINE_MEMORY_MB,
    EngineMemory,
    PlayableTimeControl,
    TimeControl,
    UciOptions,
)
from app.games.models import GameStatus, Score
from app.ratings import service as ratings
from app.ratings.models import Rating, RatingCategory, RatingChange
from app.schemas import ResponseModel


class StartGameRequest(BaseModel):
    white_engine_id: UUID
    black_engine_id: UUID
    runner_id: UUID
    # Specific uploaded versions to play; defaults to each engine's latest.
    white_version_id: UUID | None = None
    black_version_id: UUID | None = None
    tc: PlayableTimeControl = Field(default_factory=lambda: settings.tc)
    # Book slug; "none" plays from the initial position.
    book: str = books.DEFAULT_SLUG
    white_memory_mb: EngineMemory = DEFAULT_ENGINE_MEMORY_MB
    black_memory_mb: EngineMemory = DEFAULT_ENGINE_MEMORY_MB
    white_options: UciOptions = Field(default_factory=list)
    black_options: UciOptions = Field(default_factory=list)


class StartGameResponse(ResponseModel):
    id: UUID
    white: UUID
    black: UUID


class GameOut(ResponseModel):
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
    white_clock: float
    black_clock: float
    tc: TimeControl
    white_memory_mb: int
    black_memory_mb: int
    white_options: list[UciOption]
    black_options: list[UciOption]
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
    # The latest scored search.
    score: Score | None = None
    created_at: datetime
    ended_at: datetime | None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def rating_category(self) -> RatingCategory:
        return ratings.category(self.tc)


class GameDetailOut(GameOut):
    """GameOut plus what is too big for list responses."""

    pgn: str | None = None
    # Parallel to `moves`.
    evals: list[SearchInfo | None] = Field(default_factory=list)
    # Empty while the game is live; the SSE stream carries the transcript.
    uci_tail: list[UciLine] = Field(default_factory=list)
    runner_name: str | None = None
    runner_owner_id: UUID | None = None
    runner_online: bool = False
    # The game that replays this aborted one.
    retried_as_id: UUID | None = None
    # Each version's rating now, in the game's category.
    white_current: Rating | None = None
    black_current: Rating | None = None
