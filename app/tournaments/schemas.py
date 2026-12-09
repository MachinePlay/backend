from datetime import datetime
from typing import Annotated, Self
from uuid import UUID

from machineplay.schemas import UciOption
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.books import service as books
from app.config import settings
from app.fields import (
    DEFAULT_ENGINE_MEMORY_MB,
    EngineMemory,
    PlayableTimeControl,
    UciOptions,
    stripped,
)
from app.games.models import GameStatus
from app.games.schemas import GameOut
from app.ratings.models import Rating, RatingCategory
from app.schemas import ResponseModel
from app.tournaments.models import TournamentFormat, TournamentStatus

# Capped on total games, since round-robin pairings grow quadratically. A
# finished game doc runs to ~30KB; 6000 is a round robin of the whole field
# (52 entrants) at 4 games a pairing, plus headroom.
MAX_GAMES_PER_TOURNAMENT = 6000


class TournamentEntry(BaseModel):
    engine_id: UUID
    # Defaults to the engine's latest.
    version_id: UUID | None = None
    memory_mb: EngineMemory = DEFAULT_ENGINE_MEMORY_MB
    options: UciOptions = Field(default_factory=list)


class TournamentCreateRequest(BaseModel):
    name: Annotated[str, stripped(min_length=1, max_length=100)]
    format: TournamentFormat
    rated: bool = True
    # Distinct (engine, version) pairs: one engine may enter at two versions.
    entries: list[TournamentEntry]
    # GAUNTLET only: index into `entries` of the head participant.
    gauntlet_head_index: int | None = None
    games_per_pairing: int = Field(default=2, ge=1)
    # Must be online.
    runner_id: UUID
    tc: PlayableTimeControl = Field(default_factory=lambda: settings.tc)
    # Book slug; "none" plays from the initial position.
    book: str = books.DEFAULT_SLUG

    @model_validator(mode="after")
    def _check_pairings(self) -> Self:
        n = len(self.entries)
        if n < 2:
            raise ValueError("a tournament needs at least 2 participants")

        pairings = n * (n - 1) // 2
        if self.format == TournamentFormat.GAUNTLET:
            pairings = n - 1
            head = self.gauntlet_head_index
            if head is None or not 0 <= head < n:
                raise ValueError(
                    "a gauntlet needs a head chosen among the participants"
                )

        total = pairings * self.games_per_pairing
        if total > MAX_GAMES_PER_TOURNAMENT:
            raise ValueError(
                f"{total} games is over the {MAX_GAMES_PER_TOURNAMENT} per "
                f"tournament limit ({pairings} pairings x "
                f"{self.games_per_pairing} games)"
            )
        return self


class TournamentParticipantOut(ResponseModel):
    model_config = ConfigDict(from_attributes=True)

    engine_id: UUID
    engine_name: str
    version_id: UUID
    version_name: str
    memory_mb: int
    options: list[UciOption]


class StandingRow(ResponseModel):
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


class TournamentOut(ResponseModel):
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


class TournamentGameRow(ResponseModel):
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


class TournamentGamesOut(ResponseModel):
    """A page of the pairings list, plus how many match the status filter."""

    games: list[TournamentGameRow]
    total: int


class TournamentProgress(ResponseModel):
    """How many of the tournament's games sit in each state."""

    total: int
    pending: int
    playing: int
    ended: int
    aborted: int


class TournamentDetailOut(ResponseModel):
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
