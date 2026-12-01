from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class PendingSignupOut(BaseModel):
    """The in-progress GitHub signup waiting for the user to pick a handle."""

    suggested_login: str
    name: str | None
    avatar_url: str


class RegisterRequest(BaseModel):
    login: str


class HandleCheckOut(BaseModel):
    available: bool
    # Why not, when it isn't.
    reason: str | None = None


class ApiTokenOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    prefix: str
    created_at: datetime
    last_used_at: datetime | None


class TokenOut(BaseModel):
    token: str
