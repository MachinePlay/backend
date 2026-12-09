from datetime import datetime
from uuid import UUID

from pydantic import ConfigDict

from app.engines.schemas import EngineOut
from app.games.schemas import GameOut
from app.runners.schemas import RunnerOut
from app.schemas import ResponseModel


class UserOut(ResponseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    github_id: int | None
    login: str
    name: str | None
    avatar_url: str
    is_admin: bool
    created_at: datetime


class UserProfileOut(ResponseModel):
    """Public profile: the user plus their engines and those engines' games."""

    login: str
    name: str | None
    avatar_url: str
    created_at: datetime
    engines: list[EngineOut]
    games: list[GameOut]
    runners: list[RunnerOut]
    tournament_count: int
