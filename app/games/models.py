from datetime import datetime
from enum import StrEnum, auto
from typing import ClassVar
from uuid import UUID

from beanie import Link
from machineplay.schemas import SearchInfo, UciLine, UciOption
from pydantic import BaseModel, Field
from pymongo import ASCENDING, DESCENDING, IndexModel

from app.documents import UUIDDocument, ref_id, utcnow
from app.engines.models import Engine, EngineVersion
from app.fields import TimeControl
from app.ratings.models import RatingChange
from app.runners.models import Runner
from app.schemas import ResponseModel
from app.tournaments.models import Tournament
from app.users.models import User


class GameStatus(StrEnum):
    PENDING = "pending"
    PLAYING = "playing"
    ENDED = "ended"
    ABORTED = "aborted"


class Score(ResponseModel):
    """An eval in White's frame: exactly one of `cp` and `mate` is set."""

    cp: int | None = None
    mate: int | None = None


class AbortReason(StrEnum):
    """Why a game was aborted. The runner's are its `AbortCode`s."""

    CANCELLED = auto()
    TOURNAMENT_CANCELLED = auto()
    OWNER_ACCOUNT_DELETED = auto()
    ENGINE_VERSION_MISSING = auto()
    # Away longer than the reaper's grace.
    RUNNER_DISCONNECTED = auto()
    # Came back without the game.
    RUNNER_RESTARTED = auto()
    STOPPED = auto()
    INVALID_OPENING = auto()
    IMAGE_PULL_FAILED = auto()
    WALLCLOCK_TIMEOUT = auto()
    ENGINE_FAILED = auto()
    RUNNER_ERROR = auto()
    # The engine doesn't have a chosen option, or refused its value.
    INVALID_OPTION = auto()
    # The runner's machineplay predates UCI options.
    OPTIONS_UNSUPPORTED = auto()
    # The engines' limits add up to more than the runner lets engines hold.
    OVER_MEMORY_BUDGET = auto()

    @property
    def retryable(self) -> bool:
        """Infrastructure faults. Engine faults aren't: retrying them could loop."""
        return self in (AbortReason.RUNNER_DISCONNECTED, AbortReason.RUNNER_RESTARTED)

    @property
    def text(self) -> str:
        return self.replace("_", " ")


def score_at(info: SearchInfo | None, ply: int) -> Score | None:
    if info is None:
        return None
    # Even plies are White's moves; UCI scores from the mover's side.
    sign = 1 if ply % 2 == 0 else -1
    if info.score_mate is not None:
        return Score(mate=sign * info.score_mate)
    if info.score_cp is not None:
        return Score(cp=sign * info.score_cp)
    return None


def latest_score(evals: list[SearchInfo | None]) -> Score | None:
    scores = (score_at(evals[ply], ply) for ply in reversed(range(len(evals))))
    return next((score for score in scores if score is not None), None)


class GameFields(BaseModel):
    """What lists show of a game."""

    white: Link[Engine]
    black: Link[Engine]
    white_name: str
    black_name: str
    # The version pins the exact image; its name is kept for display.
    white_version: Link[EngineVersion]
    black_version: Link[EngineVersion]
    white_version_name: str
    black_version_name: str
    # A tournament game's creator is the tournament's.
    creator: Link[User]
    runner: Link[Runner] | None = None
    tc: TimeControl
    # Each engine's memory limit in MiB, chosen by the game's creator.
    white_memory_mb: int
    black_memory_mb: int
    # UCI options the creator chose, set before the game.
    white_options: list[UciOption] = Field(default_factory=list)
    black_options: list[UciOption] = Field(default_factory=list)
    # `tournament_seq` is the game's index in the pairing order (interleaved by
    # round). Pairings are inserted in one batch, so `created_at` can't order them.
    tournament: Link[Tournament] | None = None
    tournament_seq: int | None = None
    # Copied from the tournament, so the unrated-games query needs no join.
    rated: bool = False
    white_rating: RatingChange | None = None
    black_rating: RatingChange | None = None
    # The dealt line itself, not a (book, index) reference, so the game still
    # says what it played after the book changes.
    book: str | None = None
    opening_moves: list[str] = Field(default_factory=list)
    # PENDING until schedule_game reserves a runner slot and flips it to PLAYING.
    status: GameStatus = GameStatus.PENDING
    result: str | None = None
    # "time forfeit", "cancelled", "runner disconnected", …; None for a plain finish.
    reason: str | None = None
    # Set with `reason` for an abort; None for a runner's unknown code.
    abort_reason: AbortReason | None = None
    moves: list[str] = Field(default_factory=list)
    # The latest scored entry of `evals`, stored so lists needn't load them.
    score: Score | None = None
    fen: str = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
    white_clock: float = 0.0
    black_clock: float = 0.0
    created_at: datetime = Field(default_factory=utcnow)
    ended_at: datetime | None = None

    # Read by GameOut's from_attributes.
    @property
    def white_id(self) -> UUID:
        return ref_id(self.white)

    @property
    def black_id(self) -> UUID:
        return ref_id(self.black)

    @property
    def white_version_id(self) -> UUID:
        return ref_id(self.white_version)

    @property
    def black_version_id(self) -> UUID:
        return ref_id(self.black_version)

    @property
    def creator_id(self) -> UUID:
        return ref_id(self.creator)

    @property
    def runner_id(self) -> UUID | None:
        return ref_id(self.runner) if self.runner is not None else None

    @property
    def tournament_id(self) -> UUID | None:
        return ref_id(self.tournament) if self.tournament is not None else None

    @property
    def memory_mb(self) -> int:
        """What the game holds of its runner's engine memory."""
        return self.white_memory_mb + self.black_memory_mb

    @property
    def book_plies(self) -> int:
        """How many leading `moves` came from the book."""
        return len(self.opening_moves)


class GameSummary(GameFields):
    """A projection of Game without its bulk, for list queries."""

    id: UUID = Field(alias="_id")


class Game(UUIDDocument, GameFields):
    rated_at: datetime | None = None
    # A retry is a new game: a tournament counts only the last of the chain.
    retried_as: Link["Game"] | None = None
    attempt: int = 1
    # Parallel to `moves`; None where the engine said nothing scoreable.
    evals: list[SearchInfo | None] = Field(default_factory=list)
    # The live stream carries the full UCI transcript; only this tail is kept.
    uci_tail: list[UciLine] = Field(default_factory=list)
    pgn: str | None = None

    class Settings:
        # Side indexes cover the engine game stats, the runner one its game
        # lists, the status one the home page; tournament ones back the pairings,
        # status filters and results.
        indexes: ClassVar[list[str | IndexModel]] = [
            "created_at",
            IndexModel([("status", ASCENDING), ("ended_at", DESCENDING)]),
            *(
                IndexModel(
                    [
                        (f"{side}.$id", ASCENDING),
                        ("status", ASCENDING),
                        ("result", ASCENDING),
                        ("created_at", ASCENDING),
                    ]
                )
                for side in ("white", "black")
            ),
            IndexModel(
                [
                    ("runner.$id", ASCENDING),
                    ("status", ASCENDING),
                    ("ended_at", ASCENDING),
                ]
            ),
            IndexModel(
                [
                    ("tournament.$id", ASCENDING),
                    ("status", ASCENDING),
                    ("ended_at", ASCENDING),
                ]
            ),
            IndexModel(
                [
                    ("tournament.$id", ASCENDING),
                    ("tournament_seq", ASCENDING),
                    ("created_at", ASCENDING),
                ]
            ),
            IndexModel(
                [
                    ("tournament.$id", ASCENDING),
                    ("status", ASCENDING),
                    ("tournament_seq", ASCENDING),
                    ("created_at", ASCENDING),
                ]
            ),
            # The dispatch worker's single-game queue, and the per-user cap.
            IndexModel(
                [
                    ("status", ASCENDING),
                    ("tournament.$id", ASCENDING),
                    ("runner.$id", ASCENDING),
                    ("created_at", ASCENDING),
                ]
            ),
            IndexModel(
                [
                    ("rated", ASCENDING),
                    ("rated_at", ASCENDING),
                    ("status", ASCENDING),
                    ("ended_at", ASCENDING),
                ]
            ),
        ]
