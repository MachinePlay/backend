from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.games.schemas import GameOut
from app.ratings.models import Rating, RatingCategory


class EngineOut(BaseModel):
    id: UUID
    name: str
    description: str
    tags: list[str]
    owner_login: str
    created_at: datetime
    version_count: int = 0
    # The latest version's, and how far each moved in the last 7 days.
    ratings: dict[RatingCategory, Rating] = {}
    week_delta: dict[RatingCategory, float] = {}
    # Finished games, across all versions.
    games_played: int = 0
    wins: int = 0
    draws: int = 0
    losses: int = 0
    # Started, so a game in progress counts.
    last_game_at: datetime | None = None


class EngineVersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    version: str
    size_bytes: int
    image_repository: str
    image_digest: str
    ratings: dict[RatingCategory, Rating]
    created_at: datetime


class EngineDetailOut(EngineOut):
    versions: list[EngineVersionOut]
    games: list[GameOut]


class EngineUpdateRequest(BaseModel):
    # Omitted fields are left unchanged; `tags` replaces the whole list.
    name: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, max_length=500)
    tags: list[str] | None = None


class EngineVersionUpdateRequest(BaseModel):
    # Renaming only moves the label: games and tournaments keep the string they
    # recorded.
    version: str | None = Field(default=None, max_length=64)


class EngineRegisterRequest(BaseModel):
    name: str
    version: str
    # e.g. "alice/myengine", no host or tag.
    repository: str
    digest: str
    size_bytes: int = 0


class EngineRegisterResponse(BaseModel):
    engine_id: UUID
    name: str
    owner_login: str
    version: str
    url: str
