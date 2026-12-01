from datetime import datetime
from typing import Annotated

from beanie import Indexed
from pydantic import Field

from app.documents import UUIDDocument, utcnow


class User(UUIDDocument):
    github_id: Annotated[int, Indexed(unique=True)]
    login: Annotated[str, Indexed(unique=True)]
    name: str | None = None
    avatar_url: str = ""
    is_admin: bool = False
    created_at: datetime = Field(default_factory=utcnow)
