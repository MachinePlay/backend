from datetime import datetime
from uuid import UUID

from machineplay.schemas import GameStatus
from pydantic import BaseModel, ConfigDict, Field

from app.books import service as books
from app.config import settings
from app.games.schemas import GameOut
from app.ratings.models import Rating, RatingCategory
from app.tournaments.models import TournamentFormat, TournamentStatus


class TournamentEntry(BaseModel):
    engine_id: UUID
    # Defaults to the engine's latest.
    version_id: UUID | None = None


class TournamentCreateRequest(BaseModel):
    name: str
    format: TournamentFormat
    rated: bool = True
    # Distinct (engine, version) pairs: one engine may enter at two versions.
    entries: list[TournamentEntry]
    # GAUNTLET only: index into `entries` of the head participant.
    gauntlet_head_index: int | None = None
    games_per_pairing: int = 2
    # Must be online.
    runner_id: UUID
    tc: str = Field(default_factory=lambda: settings.tc)
    # Book slug; "none" plays from the initial position.
    book: str = books.DEFAULT_SLUG


class TournamentParticipantOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    engine_id: UUID
    engine_name: str
    version_id: UUID
    version_name: str


class StandingRow(BaseModel):
    """One participant's tally over the finished games, keyed by version_id."""

    engine_id: UUID
    engine_name: str
    version_id: UUID
    version_name: str
    played: int
    wins: int
    draws: int
    losses: int
    score: float
    # Current, in the tournament's category; None in unrated tournaments.
    rating: Rating | None = None
    rating_delta: float | None = None


class TournamentOut(BaseModel):
    """List-view summary: metadata plus game-progress counts."""

    id: UUID
    name: str
    format: TournamentFormat
    status: TournamentStatus
    rated: bool
    rating_category: RatingCategory
    tc: str
    runner_id: UUID
    created_by: str
    participant_count: int
    games_total: int
    games_completed: int
    created_at: datetime
    ended_at: datetime | None = None


class TournamentGameRow(BaseModel):
    """One row of the pairings list: no moves, pgn or fen, since a tournament
    runs to thousands of games and the page polls."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    white_name: str
    black_name: str
    white_version_name: str
    black_version_name: str
    white_version_id: UUID
    black_version_id: UUID
    status: GameStatus
    result: str | None
    reason: str | None = None
    created_at: datetime
    ended_at: datetime | None


class TournamentGamesOut(BaseModel):
    """A page of the pairings list, plus how many match the status filter."""

    games: list[TournamentGameRow]
    total: int


class TournamentProgress(BaseModel):
    """How many of the tournament's games sit in each state."""

    total: int
    pending: int
    playing: int
    ended: int
    aborted: int


class TournamentDetailOut(BaseModel):
    id: UUID
    name: str
    format: TournamentFormat
    status: TournamentStatus
    rated: bool
    rating_category: RatingCategory
    runner_id: UUID
    created_by: str
    tc: str
    games_per_pairing: int
    gauntlet_head_version_id: UUID | None
    # Both None when playing from the initial position.
    book: str | None = None
    book_name: str | None = None
    participants: list[TournamentParticipantOut]
    standings: list[StandingRow]
    progress: TournamentProgress
    # Bounded by the runner's `max_games`.
    live_games: list[GameOut]
    # Rough wallclock left; None once nothing is left to play.
    eta_seconds: float | None = None
    created_at: datetime
    ended_at: datetime | None = None
