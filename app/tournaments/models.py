from datetime import datetime
from enum import StrEnum
from typing import Any, ClassVar
from uuid import UUID

from beanie import Document, Link
from bson import DBRef
from machineplay.schemas import UciOption
from pydantic import BaseModel, Field, field_validator
from pymongo import ASCENDING, IndexModel

from app.documents import UUIDDocument, ref_id, utcnow
from app.engines.models import Engine, EngineVersion
from app.fields import TimeControl
from app.runners.models import Runner
from app.users.models import User


class TournamentFormat(StrEnum):
    # Every pair plays / one engine plays all the others.
    ROUND_ROBIN = "round_robin"
    GAUNTLET = "gauntlet"


class TournamentStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    ABORTED = "aborted"


class TournamentParticipant(BaseModel):
    # The version is pinned at creation so a mid-tournament upload can't change
    # which binary plays.
    engine: Link[Engine]
    engine_name: str
    version: Link[EngineVersion]
    version_name: str
    # MiB its container may hold in each of its games.
    memory_mb: int
    options: list[UciOption] = Field(default_factory=list)

    # Beanie stores a whole Document assigned to a Link in an embedded model.
    @field_validator("engine", "version", mode="before")
    @classmethod
    def _store_ref(cls, value: Any) -> Any:
        if isinstance(value, Document):
            return DBRef(value.get_collection_name(), value.id)
        return value

    @property
    def engine_id(self) -> UUID:
        return ref_id(self.engine)

    @property
    def version_id(self) -> UUID:
        return ref_id(self.version)


class Tournament(UUIDDocument):
    name: str
    creator: Link[User]
    created_by: str
    # Every game plays on this one runner, so hardware is equal.
    runner: Link[Runner]
    tc: TimeControl
    format: TournamentFormat
    rated: bool = False
    # Colors alternate across a pairing's games; odd counts are allowed.
    games_per_pairing: int
    # GAUNTLET only: the participant that plays everyone else.
    gauntlet_head: Link[EngineVersion] | None = None
    # `book_seed` fixes which lines the tournament uses, in what order. No book
    # means deterministic engines replay one game per colour assignment.
    book: str | None = None
    book_seed: int = 0
    participants: list[TournamentParticipant] = Field(default_factory=list)
    status: TournamentStatus = TournamentStatus.RUNNING
    created_at: datetime = Field(default_factory=utcnow)
    ended_at: datetime | None = None

    class Settings:
        # (runner, status) backs resume-on-reconnect.
        indexes: ClassVar[list[str | IndexModel]] = [
            "created_at",
            IndexModel([("runner.$id", ASCENDING), ("status", ASCENDING)]),
        ]
