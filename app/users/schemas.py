from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.engines.schemas import EngineOut
from app.games.schemas import GameOut
from app.runners.schemas import RunnerOut


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    github_id: int
    login: str
    name: str | None
    avatar_url: str
    is_admin: bool
    created_at: datetime


class UserProfileOut(BaseModel):
    """Public profile: the user plus their engines and those engines' games."""

    login: str
    name: str | None
    avatar_url: str
    created_at: datetime
    engines: list[EngineOut]
    games: list[GameOut]
    runners: list[RunnerOut]
    tournament_count: int
